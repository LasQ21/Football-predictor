"""Club metadata (incl. official crest URLs) from the football-data.org API v4.

Only what the API returns is stored: names, TLA, colours and the crest *URL*. Crest images are
never downloaded, copied or redrawn here; the Mini App loads them from that URL at runtime and
falls back to its generated badge if the image fails to load.

Output: `config/teams_api.yaml`, keyed by team name exactly as in the football-data.co.uk CSVs:

    teams:
      Man United: {api_id: 66, api_name: Manchester United FC, tla: MUN,
                   crest_url: https://..., club_colors: Red / White}

It is machine-written and deliberately separate from `config/teams.yaml`, which is written by
hand (Ukrainian names, badge colours). The webapp exporter merges the two later, with the
hand-written file winning on anything it sets. Re-running the fetch merges into the existing
file: entries are updated, never deleted, so a club absent from the fetched season keeps its
earlier data.

API key: env var `FOOTBALL_DATA_API_KEY` (or `.env` in the project root), free at
https://www.football-data.org/client/register. Free tier: 10 requests/minute, so requests are
paced and a 429 is retried once after the time the API asks for."""

from __future__ import annotations

import difflib
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from football_predictor.config import ROOT
from football_predictor.data.football_data import parse_csv, raw_path
from football_predictor.log import get_logger

log = get_logger(__name__)

BASE_URL = "https://api.football-data.org/v4"
TEAMS_API_PATH = ROOT / "config" / "teams_api.yaml"

# football-data.co.uk league code -> football-data.org competition code.
LEAGUE_TO_COMPETITION: dict[str, str] = {
    "E0": "PL",
    "SP1": "PD",
    "D1": "BL1",
    "I1": "SA",
    "F1": "FL1",
}

# Free tier allows 10 requests/minute: 6.5 s between requests stays safely below it.
REQUEST_PAUSE = 6.5
_DEFAULT_RETRY_WAIT = 60.0
_MAX_RETRY_WAIT = 120.0

# CSV name -> normalised API club name (see `normalise`), for names fuzzy matching cannot
# reach ("Wolves") or should not have to guess ("Man United" is closer to "Man City" by
# edit distance than to "Manchester United").
ALIASES: dict[str, str] = {
    "Man United": "manchester united",
    "Man City": "manchester city",
    "Nott'm Forest": "nottingham forest",
    "Wolves": "wolverhampton wanderers",
    "Newcastle": "newcastle united",
    "Tottenham": "tottenham hotspur",
    "Brighton": "brighton and hove albion",
    "West Ham": "west ham united",
    "West Brom": "west bromwich albion",
    "Sheffield United": "sheffield united",
    "Luton": "luton town",
    "Leicester": "leicester city",
    "Ipswich": "ipswich town",
    "Leeds": "leeds united",
    "Bournemouth": "bournemouth",
    "Coventry": "coventry city",
    "Hull": "hull city",
    "Stoke": "stoke city",
    "Swansea": "swansea city",
    "Cardiff": "cardiff city",
    "Norwich": "norwich city",
    "Huddersfield": "huddersfield town",
    "QPR": "queens park rangers",
}

MATCH_THRESHOLD = 0.85  # below this the fuzzy match is logged as unmatched, not guessed
MATCH_MARGIN = 0.05  # best candidate must beat the runner-up by this much

_STOPWORDS = {"fc", "afc", "cf", "sc", "ac", "as", "ssc", "club", "the", "de", "cd", "ud", "rcd"}


# --- Secrets -----------------------------------------------------------------------------


class Secrets(BaseSettings):
    """Secrets from the environment or ROOT/.env (never from settings.yaml)."""

    model_config = SettingsConfigDict(
        env_file=ROOT / ".env", env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore"
    )

    football_data_api_key: SecretStr | None = None


class MissingApiKeyError(RuntimeError):
    pass


class TeamsApiError(RuntimeError):
    pass


MISSING_KEY_MESSAGE = (
    "Не знайдено ключ API football-data.org (змінна FOOTBALL_DATA_API_KEY).\n"
    "1. Зареєструйтеся безкоштовно: https://www.football-data.org/client/register — "
    "ключ прийде на e-mail.\n"
    f"2. Додайте рядок FOOTBALL_DATA_API_KEY=<ваш ключ> у файл {ROOT / '.env'} "
    "(шаблон: .env.example)."
)


def get_api_key(secrets: Secrets | None = None) -> str:
    secrets = secrets or Secrets()
    key = secrets.football_data_api_key
    if key is None or not key.get_secret_value().strip():
        raise MissingApiKeyError(MISSING_KEY_MESSAGE)
    return key.get_secret_value().strip()


# --- API ---------------------------------------------------------------------------------


def _retry_wait(resp: httpx.Response) -> float:
    for header in ("Retry-After", "X-RequestCounter-Reset"):
        value = resp.headers.get(header)
        if value is not None:
            try:
                return min(max(float(value), 0.0), _MAX_RETRY_WAIT) + 1.0
            except ValueError:
                continue
    return _DEFAULT_RETRY_WAIT


def _api_error(resp: httpx.Response, competition: str) -> TeamsApiError:
    try:
        detail = resp.json().get("message", "")
    except ValueError:
        detail = resp.text[:200]
    return TeamsApiError(f"{competition}: HTTP {resp.status_code} {detail}".strip())


def fetch_competition_teams(
    competition: str = "PL",
    season: int | None = None,
    client: httpx.Client | None = None,
    *,
    api_key: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Teams of one competition: GET /competitions/{code}/teams[?season=YYYY].

    `season` is the start year (2025 = 2025/26); None = the current season. Returns the API's
    team objects reduced to id, name, shortName, tla, crest, clubColors. Retries once on 429
    (waiting Retry-After / X-RequestCounter-Reset seconds) and once on 5xx/network errors;
    otherwise raises TeamsApiError. `sleep` exists for tests."""
    api_key = api_key or get_api_key()
    own_client = client is None
    if client is None:
        client = httpx.Client(timeout=30.0)
    url = f"{BASE_URL}/competitions/{competition}/teams"
    params = {"season": str(season)} if season is not None else {}
    headers = {"X-Auth-Token": api_key}
    try:
        for attempt in (1, 2):
            try:
                resp = client.get(url, params=params, headers=headers)
            except httpx.HTTPError as exc:
                log.warning(
                    "teams_api_error", competition=competition, attempt=attempt, error=str(exc)
                )
                if attempt == 2:
                    raise TeamsApiError(f"{competition}: {exc}") from exc
                sleep(REQUEST_PAUSE)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                wait = _retry_wait(resp) if resp.status_code == 429 else REQUEST_PAUSE
                log.warning(
                    "teams_api_retry",
                    competition=competition,
                    status=resp.status_code,
                    attempt=attempt,
                    wait_s=wait,
                )
                if attempt == 2:
                    raise _api_error(resp, competition)
                sleep(wait)
                continue
            if resp.status_code >= 400:
                raise _api_error(resp, competition)
            return parse_teams(resp.json())
    finally:
        if own_client:
            client.close()
    raise AssertionError("unreachable")


def parse_teams(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    keys = ("id", "name", "shortName", "tla", "crest", "clubColors")
    teams = []
    for team in payload.get("teams") or []:
        if team.get("id") is None or not team.get("name"):
            continue
        teams.append({k: team.get(k) for k in keys})
    return teams


# --- Name matching -----------------------------------------------------------------------


def normalise(name: str) -> str:
    """Lower-case ASCII words without club-type tokens: "Brighton & Hove Albion FC" ->
    "brighton and hove albion", "1. FC Köln" -> "koln"."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    text = text.lower().replace("&", " and ")
    words = re.sub(r"[^a-z0-9]+", " ", text).split()
    return " ".join(w for w in words if w not in _STOPWORDS and not w.isdigit())


def _candidates(team: Mapping[str, Any]) -> set[str]:
    return {normalise(team[k]) for k in ("name", "shortName") if team.get(k)} - {""}


def _similarity(a: str, b: str) -> float:
    score = difflib.SequenceMatcher(None, a, b).ratio()
    a_words, b_words = a.split(), b.split()
    if a_words and b_words[: len(a_words)] == a_words:  # "leicester" ~ "leicester city"
        score = max(score, 0.9)
    return score


@dataclass
class MatchResult:
    team: dict[str, Any] | None
    method: str  # exact | alias | fuzzy | none
    score: float = 0.0
    best_guess: str | None = None


def match_team(csv_name: str, teams: list[dict[str, Any]]) -> MatchResult:
    """Finds the API team for a CSV team name: exact (name/shortName/tla), then the alias
    table, then a fuzzy match that must clear MATCH_THRESHOLD and beat the runner-up."""
    norm = normalise(csv_name)
    for team in teams:
        tla = (team.get("tla") or "").lower()
        if norm in _candidates(team) or (tla and csv_name.strip().lower() == tla):
            return MatchResult(team, "exact", 1.0)

    if csv_name in ALIASES:
        target = ALIASES[csv_name]
        for team in teams:
            if target in _candidates(team):
                return MatchResult(team, "alias", 1.0)
        # Known club, just not in this payload (e.g. relegated): do not fuzzy-guess.
        return MatchResult(None, "none", 0.0, None)

    scored = sorted(
        ((max(_similarity(norm, c) for c in _candidates(t)), t) for t in teams if _candidates(t)),
        key=lambda st: st[0],
        reverse=True,
    )
    if not scored:
        return MatchResult(None, "none")
    best_score, best = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    if best_score >= MATCH_THRESHOLD and best_score - runner_up >= MATCH_MARGIN:
        return MatchResult(best, "fuzzy", best_score)
    return MatchResult(None, "none", best_score, best["name"])


# --- teams_api.yaml ----------------------------------------------------------------------


def team_entry(team: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "api_id": team["id"],
        "api_name": team["name"],
        "tla": team.get("tla"),
        "crest_url": team.get("crest"),
        "club_colors": team.get("clubColors"),
    }


def csv_season_code(start_year: int) -> str:
    return f"{start_year % 100:02d}{(start_year + 1) % 100:02d}"


def csv_team_names(data_dir: Path, league: str, seasons: Iterable[str] | None = None) -> list[str]:
    """Team names in the downloaded CSVs of one league: the given season codes ("2425"), or
    by default the most recent season file on disk. Empty if nothing is downloaded."""
    league_dir = Path(data_dir) / "raw" / league
    if seasons is None:
        files = sorted(league_dir.glob("*.csv"), key=lambda p: (int(p.stem[:2]) < 90, p.stem))
        paths = files[-1:]
    else:
        paths = [raw_path(data_dir, league, s) for s in seasons]
    names: set[str] = set()
    for path in paths:
        if not path.exists():
            log.warning("csv_missing", path=str(path))
            continue
        df = parse_csv(path, league, path.stem)
        names.update(df["home"])
        names.update(df["away"])
    return sorted(names)


@dataclass
class TeamsUpdate:
    path: Path
    matched: dict[str, str] = field(default_factory=dict)  # CSV name -> API name
    unmatched: list[tuple[str, str]] = field(default_factory=list)  # (league, CSV name)
    failed: list[str] = field(default_factory=list)  # league codes whose fetch failed


def _load_yaml(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return dict(raw.get("teams") or {})


_HEADER = (
    "# Written by scripts/fetch_teams.py from the football-data.org API v4. Do not edit by hand:\n"
    "# hand-made display data (Ukrainian names, badge colours) lives in config/teams.yaml.\n"
    "# Key = team name as in the football-data.co.uk CSVs. crest_url is the API's crest link;\n"
    "# the app loads it at runtime (images are never copied into this repo).\n"
)


def update_teams_file(
    leagues: Iterable[str],
    path: Path = TEAMS_API_PATH,
    *,
    names: Mapping[str, Iterable[str]] | None = None,
    seasons: Iterable[int | None] = (None,),
    data_dir: Path | None = None,
    client: httpx.Client | None = None,
    api_key: str | None = None,
    pause: float = REQUEST_PAUSE,
    sleep: Callable[[float], None] = time.sleep,
) -> TeamsUpdate:
    """Fetches each league's teams for each of `seasons` (start years, None = current), matches
    them to CSV team names and merges the result into `path`.

    `names` maps league code -> CSV team names; by default they are read from the downloaded
    CSVs in `data_dir` (default ROOT/data): the seasons matching `seasons`, or the latest file
    when only the current season is fetched. Existing entries are updated, never removed."""
    api_key = api_key or get_api_key()
    seasons = list(seasons)
    data_dir = data_dir or ROOT / "data"
    result = TeamsUpdate(path=path)
    entries = _load_yaml(path)

    own_client = client is None
    if client is None:
        client = httpx.Client(timeout=30.0)
    first_request = True
    try:
        for league in leagues:
            competition = LEAGUE_TO_COMPETITION.get(league)
            if competition is None:
                log.warning("league_not_supported", league=league)
                result.failed.append(league)
                continue

            teams: dict[int, dict[str, Any]] = {}
            failed = False
            for season in seasons:
                if not first_request and pause > 0:
                    sleep(pause)
                first_request = False
                try:
                    fetched = fetch_competition_teams(
                        competition, season, client, api_key=api_key, sleep=sleep
                    )
                except TeamsApiError as exc:
                    log.error("teams_fetch_failed", league=league, season=season, error=str(exc))
                    failed = True
                    continue
                for team in fetched:
                    teams.setdefault(team["id"], team)  # first season listed wins
            if failed:
                result.failed.append(league)
            if not teams:
                continue

            if names is not None:
                league_names = list(names.get(league, []))
            elif seasons == [None]:
                league_names = csv_team_names(data_dir, league)
            else:
                codes = [csv_season_code(s) for s in seasons if s is not None]
                league_names = csv_team_names(data_dir, league, codes)
            if not league_names:
                log.warning("no_csv_names", league=league, data_dir=str(data_dir))

            for csv_name in league_names:
                m = match_team(csv_name, list(teams.values()))
                if m.team is None:
                    log.warning(
                        "team_unmatched",
                        league=league,
                        name=csv_name,
                        best_guess=m.best_guess,
                        score=round(m.score, 3),
                    )
                    result.unmatched.append((league, csv_name))
                    continue
                if m.method == "fuzzy":
                    log.info(
                        "team_fuzzy_match", name=csv_name, api_name=m.team["name"], score=m.score
                    )
                entries[csv_name] = team_entry(m.team)
                result.matched[csv_name] = m.team["name"]
    finally:
        if own_client:
            client.close()

    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(
        {"teams": dict(sorted(entries.items()))}, allow_unicode=True, sort_keys=False, width=120
    )
    tmp = path.with_suffix(".yaml.part")
    tmp.write_text(_HEADER + body, encoding="utf-8")
    tmp.replace(path)
    log.info(
        "teams_file_written",
        path=str(path),
        matched=len(result.matched),
        unmatched=len(result.unmatched),
    )
    return result

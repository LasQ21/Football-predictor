"""UEFA club competitions from ESPN's public scoreboard (no key): fixtures and results.

football-data.co.uk has no European cups, so the Champions League comes from
`https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard?dates={year}`, which
returns one CALENDAR year (January to December) of one competition: main-draw matches only
(league phase and knockouts, no qualifiers), with kick-off times, final scores, team logos and
colours. Scheduled matches are listed too, so the next year holds the coming fixtures. It has
no odds.

Years are cached as small CSVs under `<paths.data>/espn/{code}/{year}.csv` (the cloud bot
keeps `<paths.data>` in Redis). Past years are fetched once; the current and the next year are
refreshed on every update. A network failure keeps the cached copy.

The Champions League model is fitted on every match of the three UEFA competitions (CL,
Europa League, Conference League): clubs move between them from season to season and
through the qualifiers, so together they rank far more clubs against each other than the
Champions League alone. Domestic leagues are not used (other team names, other sources).

Output frame (`load_cup_matches`), one row per match, sorted by kick-off:

| column | type | meaning |
|---|---|---|
| `match_id` | str | `{code}-{season}-{date:%Y%m%d}-{home}-{away}`, date in UTC |
| `league`, `season` | str | `UCL`/`UEL`/`UECL`, football-data style `2627` |
| `date` | datetime64[ns] | kick-off date (UTC, naive), what the model's time decay uses |
| `kickoff` | datetime64[ns, UTC] | kick-off instant |
| `home`, `away` | str | ESPN display names |
| `home_goals`, `away_goals` | float | NaN until the match is finished |
| `result` | str | H/D/A, "" until finished |
| `finished` | bool | ESPN says completed |
| `neutral` | bool | neutral venue (finals) |
| `stage` | str | ESPN season stage slug, e.g. `league-phase`, `round-of-16` |
| `home_abbr`, `away_abbr`, `home_color`, `away_color`, `home_logo`, `away_logo` | str | display |
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd

from football_predictor.log import get_logger

log = get_logger(__name__)

BASE_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer"
COMPETITIONS = {"UCL": "uefa.champions", "UEL": "uefa.europa", "UECL": "uefa.europa.conf"}
CUP_NAMES = {"UCL": "Ліга чемпіонів"}
_SIDE_COLS = ("abbr", "color", "logo")
COLUMNS = [
    "match_id", "league", "season", "date", "kickoff", "home", "away", "home_goals",
    "away_goals", "result", "finished", "neutral", "stage",
    *(f"{side}_{c}" for side in ("home", "away") for c in _SIDE_COLS),
]  # fmt: skip
_USER_AGENT = "football-predictor/0.1 (personal; low-volume)"


def season_code(start_year: int) -> str:
    """2026 -> "2627" (the season that starts in July 2026)."""
    return f"{start_year % 100:02d}{(start_year + 1) % 100:02d}"


def season_start_year(now: datetime | pd.Timestamp) -> int:
    """Start year of the season `now` falls in (July starts a season)."""
    ts = pd.Timestamp(now)
    return ts.year if ts.month >= 7 else ts.year - 1


def year_url(slug: str, year: int) -> str:
    """ESPN scoreboard for one calendar year of a competition."""
    return f"{BASE_URL}/{slug}/scoreboard?dates={year}&limit=1000"


def cache_path(data_dir: Path, code: str, year: int) -> Path:
    return Path(data_dir) / "espn" / code / f"{year}.csv"


def _drop_legacy(folder: Path) -> None:
    """Removes caches from the first version, which named calendar-year files like seasons
    (`2627.csv` held 2026). Their rows are the same matches, so nothing is lost."""
    for old in folder.glob("*.csv"):
        if not old.stem.startswith("20"):
            old.unlink(missing_ok=True)


def empty_cup_matches() -> pd.DataFrame:
    df = pd.DataFrame({c: pd.Series(dtype=object) for c in COLUMNS})
    return _finalise(df)


def _finalise(df: pd.DataFrame) -> pd.DataFrame:
    df = df.reindex(columns=COLUMNS).copy()
    for c in ("match_id", "league", "season", "home", "away", "result", "stage"):
        df[c] = df[c].astype(object).fillna("").astype(str)
    for c in (f"{s}_{k}" for s in ("home", "away") for k in _SIDE_COLS):
        df[c] = df[c].astype(object).fillna("").astype(str)
    df["home_goals"] = pd.to_numeric(df["home_goals"], errors="coerce").astype("float64")
    df["away_goals"] = pd.to_numeric(df["away_goals"], errors="coerce").astype("float64")
    df["finished"] = df["finished"].astype(str).str.lower().isin(["true", "1"])
    df["neutral"] = df["neutral"].astype(str).str.lower().isin(["true", "1"])
    df["kickoff"] = pd.to_datetime(df["kickoff"], utc=True, errors="coerce").astype(
        "datetime64[ns, UTC]"
    )
    df["date"] = df["kickoff"].dt.tz_localize(None).dt.normalize().astype("datetime64[ns]")
    df = df[df["kickoff"].notna() & (df["home"] != "") & (df["away"] != "")]
    return df.sort_values(["kickoff", "home"], kind="stable").reset_index(drop=True)


def _score(c: Mapping[str, Any]) -> float:
    try:
        return float(c.get("score"))
    except (TypeError, ValueError):
        return np.nan


def parse_scoreboard(payload: Mapping[str, Any], code: str) -> pd.DataFrame:
    """One ESPN scoreboard response -> cup match frame (see module docstring).

    Events with anything but exactly one home and one away team are skipped; so are
    postponed and cancelled ones (no final score, not in the future either)."""
    rows = []
    for ev in payload.get("events") or []:
        comp = (ev.get("competitions") or [{}])[0]
        sides = {c.get("homeAway"): c for c in comp.get("competitors") or []}
        h, a = sides.get("home"), sides.get("away")
        if not h or not a:
            continue
        status = (comp.get("status") or ev.get("status") or {}).get("type") or {}
        state = status.get("state")
        finished = bool(status.get("completed")) and state == "post"
        if state == "post" and not finished:
            continue  # postponed / cancelled / abandoned
        hg, ag = (_score(h), _score(a)) if finished else (np.nan, np.nan)
        if finished and not (np.isfinite(hg) and np.isfinite(ag)):
            continue
        kickoff = pd.Timestamp(comp.get("date") or ev.get("date"))
        kickoff = kickoff.tz_localize("UTC") if kickoff.tzinfo is None else kickoff
        kickoff = kickoff.tz_convert("UTC")
        start = season_start_year(kickoff.tz_localize(None))
        year = (ev.get("season") or {}).get("year")
        if isinstance(year, int) and abs(year - start) <= 1:
            start = year
        row: dict[str, Any] = {
            "league": code,
            "season": season_code(start),
            "kickoff": kickoff,
            "home": str(h.get("team", {}).get("displayName") or "").strip(),
            "away": str(a.get("team", {}).get("displayName") or "").strip(),
            "home_goals": hg,
            "away_goals": ag,
            "finished": finished,
            "neutral": bool(comp.get("neutralSite")),
            "stage": str((ev.get("season") or {}).get("slug") or ""),
        }
        for side, c in (("home", h), ("away", a)):
            t = c.get("team") or {}
            row[f"{side}_abbr"] = str(t.get("abbreviation") or "")
            row[f"{side}_color"] = str(t.get("color") or "")
            row[f"{side}_logo"] = str(t.get("logo") or "")
        if finished:
            row["result"] = "H" if hg > ag else "A" if hg < ag else "D"
        rows.append(row)
    if not rows:
        return empty_cup_matches()
    df = pd.DataFrame(rows)
    df["match_id"] = (
        df["league"] + "-" + df["season"] + "-"
        + df["kickoff"].dt.strftime("%Y%m%d") + "-" + df["home"] + "-" + df["away"]
    )  # fmt: skip
    df = df.drop_duplicates(subset="match_id", keep="last")
    return _finalise(df)


def fetch_year(client: httpx.Client, code: str, year: int) -> pd.DataFrame | None:
    """One calendar year of a competition from ESPN; None if the request failed (logged)."""
    url = year_url(COMPETITIONS[code], year)
    try:
        resp = client.get(url)
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("espn_fetch_failed", code=code, year=year, error=type(exc).__name__)
        return None
    return parse_scoreboard(payload, code)


def download_cups(
    data_dir: Path,
    now: datetime | pd.Timestamp,
    *,
    seasons_back: int = 3,
    codes: Iterable[str] = tuple(COMPETITIONS),
    client: httpx.Client | None = None,
) -> list[Path]:
    """Fetches the calendar years that cover the current season and `seasons_back` earlier
    ones, plus next year (coming fixtures), for each competition into the cache. Past years
    already cached are not fetched again; this year and next year always are. Returns the
    cache files now on disk."""
    ts = pd.Timestamp(now)
    ts = ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo else ts
    current = ts.year
    first = season_start_year(ts) - seasons_back
    own = client is None
    client = client or httpx.Client(
        timeout=30.0, follow_redirects=True, headers={"User-Agent": _USER_AGENT}
    )
    paths = []
    try:
        for code in codes:
            _drop_legacy(Path(data_dir) / "espn" / code)
            for year in range(first, current + 2):
                path = cache_path(data_dir, code, year)
                if path.exists() and year < current:
                    paths.append(path)
                    continue
                df = fetch_year(client, code, year)
                if df is None or (df.empty and year < current):
                    if path.exists():
                        paths.append(path)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".csv.part")
                out = df.copy()
                out["kickoff"] = out["kickoff"].map(lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ"))
                out.drop(columns=["date"]).to_csv(tmp, index=False)
                tmp.replace(path)
                log.info("espn_downloaded", code=code, year=year, n=len(df))
                paths.append(path)
    finally:
        if own:
            client.close()
    return paths


def load_cup_matches(data_dir: Path) -> pd.DataFrame:
    """Every cached year of every competition, one frame (empty if none)."""
    frames = []
    for path in sorted((Path(data_dir) / "espn").glob("*/*.csv")):
        try:
            raw = pd.read_csv(path, dtype=str, keep_default_na=False).replace("", np.nan)
            frames.append(_finalise(raw))
        except (ValueError, OSError) as exc:
            log.warning("espn_cache_unreadable", path=str(path), error=str(exc))
    frames = [f for f in frames if not f.empty]
    if not frames:
        return empty_cup_matches()
    df = pd.concat(frames, ignore_index=True).drop_duplicates(subset="match_id", keep="last")
    return _finalise(df)

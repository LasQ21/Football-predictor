"""football-data.co.uk CSVs: download to disk and normalise into the Match frame (CONTRACT.md).

The files span many seasons and their layout drifted over time (column names, date formats,
encodings, trailing junk), so all of that is absorbed here and nothing downstream ever sees a
raw column name."""

from __future__ import annotations

import csv
import io
import time
from collections.abc import Iterable
from pathlib import Path
from typing import IO

import httpx
import numpy as np
import pandas as pd

from football_predictor.config import Settings
from football_predictor.log import get_logger

log = get_logger(__name__)

OUTCOMES = ("h", "d", "a")
ODDS_SOURCES = ("avg", "max", "b365", "pin", "bfe")

# Candidate raw column prefixes per odds source, newest naming first; the raw name is
# prefix + H/D/A. Older seasons used Betbrain aggregates (BbAv/BbMx) and "P" for Pinnacle.
# bfe = Betfair Exchange (BFEH.., closing BFECH..): the sharp price once Pinnacle columns
# disappeared from football-data (from mid-2025/26; absent from fixtures.csv).
_PRE_MATCH: dict[str, tuple[str, ...]] = {
    "avg": ("Avg", "BbAv"),
    "max": ("Max", "BbMx"),
    "b365": ("B365",),
    "pin": ("PS", "P"),
    "bfe": ("BFE",),
}
# Closing odds exist only from 2019/20 on: prefix + "C" + H/D/A.
_CLOSING: dict[str, tuple[str, ...]] = {
    "avg": ("AvgC",),
    "max": ("MaxC",),
    "b365": ("B365C",),
    "pin": ("PSC",),
    "bfe": ("BFEC",),
}
_GOALS = (("FTHG", "FTAG"), ("HG", "AG"))

BASE_COLUMNS = [
    "match_id",
    "league",
    "season",
    "date",
    "home",
    "away",
    "home_goals",
    "away_goals",
    "result",
]
ODDS_COLUMNS = [f"odds_{s}_{o}" for s in ODDS_SOURCES for o in OUTCOMES]
CLOSE_COLUMNS = [f"close_{s}_{o}" for s in ODDS_SOURCES for o in OUTCOMES]
COLUMNS = BASE_COLUMNS + ODDS_COLUMNS + CLOSE_COLUMNS

_USER_AGENT = "football-predictor/0.1 (research; low-volume)"


# --- URLs and seasons --------------------------------------------------------------------


def csv_url(base_url: str, season: str, league: str) -> str:
    return f"{base_url.rstrip('/')}/{season}/{league}.csv"


def seasons_between(first: str, last: str) -> list[str]:
    """Inclusive list of football-data season codes, e.g. ("1213", "1415") -> 1213, 1314, 1415.

    Codes are two two-digit years; years >= 90 are read as 19xx so "9900" works."""

    def start_year(code: str) -> int:
        if len(code) != 4 or not code.isdigit():
            raise ValueError(f"bad season code {code!r}, expected e.g. '1213'")
        yy = int(code[:2])
        if (yy + 1) % 100 != int(code[2:]):
            raise ValueError(f"bad season code {code!r}: years are not consecutive")
        return 1900 + yy if yy >= 90 else 2000 + yy

    y0, y1 = start_year(first), start_year(last)
    if y1 < y0:
        raise ValueError(f"last season {last} is before first season {first}")
    return [f"{y % 100:02d}{(y + 1) % 100:02d}" for y in range(y0, y1 + 1)]


def raw_path(data_dir: Path, league: str, season: str) -> Path:
    return Path(data_dir) / "raw" / league / f"{season}.csv"


# --- Download ----------------------------------------------------------------------------


def download(
    settings: Settings,
    force: bool = False,
    *,
    client: httpx.Client | None = None,
    pause: float = 1.0,
) -> list[Path]:
    """Fetches every configured league/season CSV into `<paths.data>/raw/{league}/{season}.csv`.

    Existing files are kept unless `force`, except the last season, which is still being
    played and therefore always refreshed. A season the site does not have (404) is skipped.
    Returns the paths of all season files now on disk for the configured range.
    `client` and `pause` exist for tests (mock transport, no sleeping)."""
    cfg = settings.data
    seasons = seasons_between(cfg.first_season, cfg.last_season)
    own_client = client is None
    if client is None:
        client = httpx.Client(
            timeout=30.0, follow_redirects=True, headers={"User-Agent": _USER_AGENT}
        )

    paths: list[Path] = []
    first_request = True
    try:
        for league in cfg.leagues:
            for season in seasons:
                path = raw_path(settings.paths.data, league, season)
                in_progress = season == seasons[-1]
                if path.exists() and not force and not in_progress:
                    paths.append(path)
                    continue
                if not first_request and pause > 0:
                    time.sleep(pause)  # be polite: one small site, run by one person
                first_request = False
                url = csv_url(cfg.base_url, season, league)
                body = _fetch(client, url, pause)
                if body is None:
                    if path.exists():  # keep the stale copy rather than losing data
                        paths.append(path)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".csv.part")
                tmp.write_bytes(body)
                tmp.replace(path)  # atomic: never leave a half-written season behind
                log.info("downloaded", league=league, season=season, bytes=len(body))
                paths.append(path)
    finally:
        if own_client:
            client.close()
    return paths


def _fetch(client: httpx.Client, url: str, pause: float) -> bytes | None:
    """GET with one retry on network errors and 5xx; None if unavailable (logged)."""
    for attempt in (1, 2):
        try:
            resp = client.get(url)
        except httpx.HTTPError as exc:
            log.warning("download_error", url=url, attempt=attempt, error=str(exc))
        else:
            if resp.status_code == 404:
                log.warning("season_missing", url=url)
                return None
            if resp.status_code < 400 and resp.content.strip():
                return resp.content
            log.warning("download_bad_response", url=url, attempt=attempt, status=resp.status_code)
            if resp.status_code < 500 and resp.status_code != 429:
                return None  # other client errors will not fix themselves
        if attempt == 1 and pause > 0:
            time.sleep(pause * 5)
    return None


# --- Parsing -----------------------------------------------------------------------------


def _decode(raw: bytes) -> str:
    # Most files are UTF-8 (some with BOM); older ones are latin-1 ("M\xe1laga").
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _read_raw(source: str | Path | bytes | IO) -> pd.DataFrame:
    """Reads a CSV into an all-string frame, tolerating ragged rows.

    Some seasons have more fields in data rows than in the header (trailing commas) or
    blank header cells, which pandas' parser either rejects or misaligns; so rows are cut or
    padded to the header width by hand and unnamed columns are dropped."""
    if isinstance(source, (str, Path)):
        raw = Path(source).read_bytes()
    elif isinstance(source, bytes):
        raw = source
    else:
        data = source.read()
        raw = data.encode("utf-8") if isinstance(data, str) else data
    rows = list(csv.reader(io.StringIO(_decode(raw))))
    if not rows:
        return pd.DataFrame()
    header = [h.strip() for h in rows[0]]
    width = len(header)
    body = [(r + [""] * width)[:width] for r in rows[1:] if any(c.strip() for c in r)]
    keep = [i for i, h in enumerate(header) if h]
    return pd.DataFrame(
        [[r[i] for i in keep] for r in body], columns=[header[i] for i in keep], dtype=object
    )


def _parse_dates(s: pd.Series) -> pd.Series:
    """Day-first dates with two- or four-digit years; both appear across seasons."""
    s = s.astype(str).str.strip()
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    two_digit = s.str.rsplit("/", n=1).str[-1].str.len() == 2
    for mask, fmt in ((two_digit, "%d/%m/%y"), (~two_digit, "%d/%m/%Y")):
        if mask.any():
            out[mask] = pd.to_datetime(s[mask], format=fmt, errors="coerce").astype(
                "datetime64[ns]"
            )
    return out


def _odds(raw: pd.DataFrame, names: Iterable[str]) -> pd.Series:
    """First available non-null value across candidate columns; odds <= 1 are not odds."""
    out = pd.Series(np.nan, index=raw.index, dtype="float64")
    for name in names:
        if name in raw.columns:
            out = out.fillna(pd.to_numeric(raw[name], errors="coerce").astype("float64"))
    return out.where(out > 1.0)


def parse_csv(source: str | Path | bytes | IO, league: str, season: str) -> pd.DataFrame:
    """Normalises one football-data season file into the Match frame of CONTRACT.md."""
    raw = _read_raw(source)
    if raw.empty:
        return empty_matches()

    goals_cols = next(((h, a) for h, a in _GOALS if h in raw.columns and a in raw.columns), None)
    missing = [c for c in ("Date", "HomeTeam", "AwayTeam") if c not in raw.columns]
    if goals_cols is None or missing:
        # Very old files call teams "HT"/"AT"; we never go back that far, so fail loudly.
        raise ValueError(f"{league} {season}: unrecognised layout, columns {list(raw.columns)}")

    df = pd.DataFrame(index=raw.index)
    df["date"] = _parse_dates(raw["Date"])
    df["home"] = raw["HomeTeam"].astype(str).str.strip()
    df["away"] = raw["AwayTeam"].astype(str).str.strip()
    df["home_goals"] = pd.to_numeric(raw[goals_cols[0]], errors="coerce")
    df["away_goals"] = pd.to_numeric(raw[goals_cols[1]], errors="coerce")

    for src in ODDS_SOURCES:
        for o in OUTCOMES:
            suffix = o.upper()
            df[f"odds_{src}_{o}"] = _odds(raw, (p + suffix for p in _PRE_MATCH[src]))
            df[f"close_{src}_{o}"] = _odds(raw, (p + suffix for p in _CLOSING[src]))

    # Unplayed fixtures (in-progress season) and junk rows have no goals.
    df = df.dropna(subset=["home_goals", "away_goals"])
    bad = df["date"].isna() | (df["home"] == "") | (df["away"] == "")
    if bad.any():
        log.warning("rows_dropped", league=league, season=season, n=int(bad.sum()))
        df = df[~bad]

    df["home_goals"] = df["home_goals"].astype("int64")
    df["away_goals"] = df["away_goals"].astype("int64")
    # Derived from goals rather than FTR/Res: one source of truth, no naming quirks.
    df["result"] = np.select(
        [df["home_goals"] > df["away_goals"], df["home_goals"] < df["away_goals"]],
        ["H", "A"],
        default="D",
    )
    df["league"] = league
    df["season"] = season
    df["match_id"] = (
        f"{league}-{season}-"
        + df["date"].dt.strftime("%Y%m%d")
        + "-"
        + df["home"]
        + "-"
        + df["away"]
    )
    return _finalise(df)


def empty_matches() -> pd.DataFrame:
    df = pd.DataFrame({c: pd.Series(dtype="float64") for c in COLUMNS})
    for c in ("match_id", "league", "season", "home", "away", "result"):
        df[c] = df[c].astype(str)
    df["date"] = df["date"].astype("datetime64[ns]")
    df["home_goals"] = df["home_goals"].astype("int64")
    df["away_goals"] = df["away_goals"].astype("int64")
    return df


def _finalise(df: pd.DataFrame) -> pd.DataFrame:
    df = df[COLUMNS].copy()
    for c in ("match_id", "league", "season", "home", "away", "result"):
        df[c] = df[c].astype(str)
    df["date"] = df["date"].astype("datetime64[ns]")
    return df.sort_values(["date", "home"], kind="stable").reset_index(drop=True)


# --- Loading -----------------------------------------------------------------------------


def load_matches(settings: Settings) -> pd.DataFrame:
    """All seasons of all leagues found under `<paths.data>/raw/`, as one Match frame.

    Duplicate match_ids (e.g. a fixture listed twice) keep the later file's row."""
    raw_dir = Path(settings.paths.data) / "raw"
    frames = []
    for path in sorted(raw_dir.glob("*/*.csv")):
        league, season = path.parent.name, path.stem
        try:
            frames.append(parse_csv(path, league, season))
        except ValueError as exc:
            log.error("parse_failed", path=str(path), error=str(exc))
    frames = [f for f in frames if not f.empty]
    if not frames:
        log.warning("no_matches", raw_dir=str(raw_dir))
        return empty_matches()
    df = pd.concat(frames, ignore_index=True)
    n = len(df)
    df = df.drop_duplicates(subset="match_id", keep="last")
    if len(df) < n:
        log.warning("duplicates_dropped", n=n - len(df))
    return _finalise(df)

"""Upcoming fixtures with pre-match odds from football-data.co.uk (`fixtures.csv`).

The site publishes one file for all its main leagues, refreshed a few times a week:
https://football-data.co.uk/fixtures.csv — columns Div, Date, Time, HomeTeam, AwayTeam and
the same odds columns as the results files (B365H.., PSH.., MaxH.., AvgH..), no goals.

`Date` + `Time` are UK local time (Europe/London, GMT or BST). They are converted to an aware
UTC timestamp, which is what the Mini App's state.json stores (DATA_FORMAT.md); the app shows it
in Kyiv time. `kyiv_time` / `kyiv_date` do that conversion on the Python side.

Output of `load_fixtures` / `parse_fixtures` (one row per fixture, sorted by kickoff):

| column | type | meaning |
|---|---|---|
| `match_id` | str | as in the Match frame: `{league}-{season}-{date:%Y%m%d}-{home}-{away}` |
| `league`, `season` | str | `E0`, `2627` (season inferred from the UK date: July starts a season) |
| `date` | datetime64[ns] (naive) | UK calendar date, as in the results files |
| `kickoff` | datetime64[ns, UTC] | kick-off instant |
| `home`, `away` | str | CSV team names |
| `odds_{src}_{o}` | float | pre-match odds, as in the Match frame (no closing odds) |
| `odds_avg_over25`, `odds_avg_under25` | float | market-average odds on over / under 2.5 goals |
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import IO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import numpy as np
import pandas as pd

from football_predictor.config import Settings
from football_predictor.data.football_data import (
    _PRE_MATCH,
    _USER_AGENT,
    ODDS_COLUMNS,
    ODDS_SOURCES,
    OUTCOMES,
    _fetch,
    _odds,
    _parse_dates,
    _read_raw,
)
from football_predictor.log import get_logger

log = get_logger(__name__)

FIXTURES_URL = "https://football-data.co.uk/fixtures.csv"
UK = ZoneInfo("Europe/London")
try:
    KYIV = ZoneInfo("Europe/Kyiv")
except ZoneInfoNotFoundError:  # tz databases older than 2022b only know the old spelling
    KYIV = ZoneInfo("Europe/Kiev")

DEFAULT_UK_TIME = "15:00"  # the traditional Saturday kick-off, used when Time is blank

# Over/under 2.5 goals, market average (older files: Betbrain average). NaN when absent.
TOTALS_COLUMNS = ["odds_avg_over25", "odds_avg_under25"]
_TOTALS_RAW = {
    "odds_avg_over25": ("Avg>2.5", "BbAv>2.5"),
    "odds_avg_under25": ("Avg<2.5", "BbAv<2.5"),
}
FIXTURE_COLUMNS = [
    "match_id", "league", "season", "date", "kickoff", "home", "away", *ODDS_COLUMNS,
    *TOTALS_COLUMNS,
]  # fmt: skip


def fixtures_path(data_dir: Path) -> Path:
    """Where the downloaded file lives. Deliberately outside `raw/`, whose `*/*.csv` files are
    all read as results by `load_matches`."""
    return Path(data_dir) / "fixtures" / "fixtures.csv"


# --- time --------------------------------------------------------------------------------


def uk_to_utc(date: pd.Timestamp | datetime, hhmm: str | None) -> pd.Timestamp:
    """UK local date + "HH:MM" -> aware UTC Timestamp (GMT in winter, BST in summer).

    A time inside the spring-forward gap or the autumn overlap resolves like zoneinfo's
    fold=0 (the earlier offset); football is never played at 01:00-02:00 anyway."""
    text = (hhmm or "").strip() or DEFAULT_UK_TIME
    hour, minute = (int(x) for x in text.split(":")[:2])
    d = pd.Timestamp(date)
    local = datetime(d.year, d.month, d.day, hour, minute, tzinfo=UK)
    return pd.Timestamp(local.astimezone(UTC))


def iso_utc(ts: pd.Timestamp | datetime) -> str:
    """ISO 8601 in UTC with a `Z`, seconds precision: "2026-12-19T15:00:00Z"."""
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def kyiv_time(ts: pd.Timestamp | datetime | str) -> pd.Timestamp:
    """The same instant in Kyiv local time (EET/EEST). Naive input is taken as UTC."""
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t
    return t.tz_convert(KYIV)


def kyiv_date(ts: pd.Timestamp | datetime | str) -> str:
    """Kyiv calendar day of an instant, "YYYY-MM-DD" (the app groups match cards by it)."""
    return kyiv_time(ts).strftime("%Y-%m-%d")


def season_of(date: pd.Timestamp | datetime) -> str:
    """football-data season code of a date: July-December -> that year's season."""
    d = pd.Timestamp(date)
    start = d.year if d.month >= 7 else d.year - 1
    return f"{start % 100:02d}{(start + 1) % 100:02d}"


# --- download / parse --------------------------------------------------------------------


def download_fixtures(
    settings: Settings,
    *,
    client: httpx.Client | None = None,
    url: str = FIXTURES_URL,
    pause: float = 1.0,
) -> Path | None:
    """Fetches fixtures.csv into `<paths.data>/fixtures/fixtures.csv` (atomic replace).

    Returns the path, or None if the download failed (an older copy, if any, is kept and
    still used by `load_fixtures`)."""
    path = fixtures_path(settings.paths.data)
    own_client = client is None
    if client is None:
        client = httpx.Client(
            timeout=30.0, follow_redirects=True, headers={"User-Agent": _USER_AGENT}
        )
    try:
        body = _fetch(client, url, pause)
    finally:
        if own_client:
            client.close()
    if body is None:
        log.warning("fixtures_download_failed", url=url, kept_old=path.exists())
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.part")
    tmp.write_bytes(body)
    tmp.replace(path)
    log.info("fixtures_downloaded", bytes=len(body), path=str(path))
    return path


def empty_fixtures() -> pd.DataFrame:
    df = pd.DataFrame({c: pd.Series(dtype="float64") for c in FIXTURE_COLUMNS})
    for c in ("match_id", "league", "season", "home", "away"):
        df[c] = df[c].astype(str)
    df["date"] = df["date"].astype("datetime64[ns]")
    df["kickoff"] = pd.Series(dtype="datetime64[ns, UTC]")
    return df


def parse_fixtures(
    source: str | Path | bytes | IO, leagues: list[str] | tuple[str, ...] | None = None
) -> pd.DataFrame:
    """Normalises fixtures.csv (see module docstring), keeping only `leagues` (None = all)."""
    raw = _read_raw(source)
    needed = ("Div", "Date", "HomeTeam", "AwayTeam")
    if raw.empty:
        return empty_fixtures()
    missing = [c for c in needed if c not in raw.columns]
    if missing:
        raise ValueError(f"fixtures: unrecognised layout, missing {missing}")

    raw = raw.copy()
    raw["Div"] = raw["Div"].astype(str).str.strip()
    if leagues is not None:
        raw = raw[raw["Div"].isin(list(leagues))]
    if raw.empty:
        return empty_fixtures()

    df = pd.DataFrame(index=raw.index)
    df["league"] = raw["Div"]
    df["date"] = _parse_dates(raw["Date"])
    df["home"] = raw["HomeTeam"].astype(str).str.strip()
    df["away"] = raw["AwayTeam"].astype(str).str.strip()
    times = raw["Time"] if "Time" in raw.columns else pd.Series("", index=raw.index)
    for src in ODDS_SOURCES:
        for o in OUTCOMES:
            df[f"odds_{src}_{o}"] = _odds(raw, (p + o.upper() for p in _PRE_MATCH[src]))
    for col, names in _TOTALS_RAW.items():
        df[col] = _odds(raw, names)

    bad = df["date"].isna() | (df["home"] == "") | (df["away"] == "")
    if bad.any():
        log.warning("fixture_rows_dropped", n=int(bad.sum()))
        df, times = df[~bad], times[~bad]
    if df.empty:
        return empty_fixtures()

    kickoffs = []
    for d, t in zip(df["date"], times, strict=True):
        try:
            kickoffs.append(uk_to_utc(d, t))
        except ValueError:
            log.warning("fixture_bad_time", date=str(d.date()), time=t)
            kickoffs.append(uk_to_utc(d, None))
    df["kickoff"] = pd.DatetimeIndex(kickoffs).as_unit("ns")
    df["season"] = df["date"].map(season_of)
    df["match_id"] = (
        df["league"]
        + "-"
        + df["season"]
        + "-"
        + df["date"].dt.strftime("%Y%m%d")
        + "-"
        + df["home"]
        + "-"
        + df["away"]
    )
    df = df[FIXTURE_COLUMNS].copy()
    for c in ("match_id", "league", "season", "home", "away"):
        df[c] = df[c].astype(str)
    df["date"] = df["date"].astype("datetime64[ns]")
    df = df.drop_duplicates(subset="match_id", keep="last")
    return df.sort_values(["kickoff", "home"], kind="stable").reset_index(drop=True)


def load_fixtures(settings: Settings) -> pd.DataFrame:
    """Fixtures of the configured leagues from the downloaded file (empty if none on disk)."""
    path = fixtures_path(settings.paths.data)
    if not path.exists():
        log.warning("no_fixtures_file", path=str(path))
        return empty_fixtures()
    try:
        df = parse_fixtures(path, settings.data.leagues)
    except ValueError as exc:
        log.error("fixtures_parse_failed", path=str(path), error=str(exc))
        return empty_fixtures()
    log.info("fixtures_loaded", n=len(df), leagues=sorted(set(df["league"])))
    return df


# --- demo --------------------------------------------------------------------------------

# (days after the next Saturday, UK kick-off time) for a 10-match round, interleaved so a
# smaller round still spans Saturday to Monday.
_DEMO_SLOTS = [
    (0, "12:30"), (1, "14:00"), (0, "15:00"), (2, "20:00"), (0, "17:30"),
    (1, "16:30"), (0, "15:00"), (1, "14:00"), (0, "15:00"), (2, "20:00"),
]  # fmt: skip
# Bookmakers for the synthetic odds: (log-odds noise, margin), like make_demo_data.py.
_DEMO_BOOKS = {"b365": (0.12, 0.060), "pin": (0.05, 0.025), "x1": (0.12, 0.065)}


def synthetic_fixtures(
    matches: pd.DataFrame,
    now: datetime | pd.Timestamp,
    *,
    league: str | None = None,
    seed: int = 20261214,
) -> pd.DataFrame:
    """A fake next round for offline demos: the teams of the last season in `matches`, paired
    at random, kicking off from the first Saturday after `now`, with noisy odds around a
    Dixon-Coles fit (so some prices are "wrong" and a few value picks appear). Same columns as
    `parse_fixtures`. Nothing here is real data."""
    from football_predictor.model.dixon_coles import DixonColes

    if matches.empty:
        return empty_fixtures()
    league = league or str(matches["league"].iloc[-1])
    lm = matches[matches["league"] == league]
    last = lm[lm["season"] == lm.sort_values("date")["season"].iloc[-1]]
    teams = sorted(set(last["home"]) | set(last["away"]))
    rng = np.random.default_rng(seed)
    order = [teams[i] for i in rng.permutation(len(teams))]
    pairs = [(order[2 * i], order[2 * i + 1]) for i in range(len(order) // 2)]

    now_ts = pd.Timestamp(now)
    now_ts = now_ts.tz_localize("UTC") if now_ts.tzinfo is None else now_ts.tz_convert("UTC")
    today = pd.Timestamp(now_ts.tz_convert(UK).date())
    saturday = today + pd.Timedelta(days=(5 - today.day_of_week) % 7 or 7)

    dc = DixonColes(365.0, 10).fit(lm, as_of=lm["date"].max() + pd.Timedelta(days=1))
    rows = []
    for i, (home, away) in enumerate(pairs):
        day, hhmm = _DEMO_SLOTS[i % len(_DEMO_SLOTS)]
        date = saturday + pd.Timedelta(days=day + 7 * (i // len(_DEMO_SLOTS)))
        p = dc.predict(pd.DataFrame({"home": [home], "away": [away]})).iloc[0].to_numpy(float)
        row: dict = {"league": league, "date": date, "home": home, "away": away}
        row |= dict.fromkeys(ODDS_COLUMNS + TOTALS_COLUMNS, np.nan)
        books = {}
        for name, (noise, margin) in _DEMO_BOOKS.items():
            q = np.exp(np.log(p) + rng.normal(0, noise, 3))
            q /= q.sum()
            books[name] = np.round(1.0 / (q * (1.0 + margin)), 2)
        stack = np.stack(list(books.values()))
        prices = {"b365": books["b365"], "pin": books["pin"]}
        prices |= {"avg": np.round(stack.mean(axis=0), 2), "max": stack.max(axis=0)}
        for src, vals in prices.items():
            for o, v in zip(OUTCOMES, vals, strict=True):
                row[f"odds_{src}_{o}"] = float(v)
        row["kickoff"] = uk_to_utc(date, hhmm)
        row["season"] = season_of(date)
        row["match_id"] = f"{league}-{row['season']}-{date:%Y%m%d}-{home}-{away}"
        rows.append(row)
    df = pd.DataFrame(rows)
    df["kickoff"] = pd.DatetimeIndex(df["kickoff"]).as_unit("ns")
    df = df[FIXTURE_COLUMNS].copy()
    for c in ("match_id", "league", "season", "home", "away"):
        df[c] = df[c].astype(str)
    df["date"] = df["date"].astype("datetime64[ns]")
    return df.sort_values(["kickoff", "home"], kind="stable").reset_index(drop=True)

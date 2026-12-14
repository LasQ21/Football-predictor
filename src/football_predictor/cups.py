"""Champions League forecasts for the Mini App (state.json `cups`).

Data: `data.espn` (fixtures and results of the three UEFA club competitions, no odds). Model:
Dixon-Coles fitted on every finished UEFA match before today, with a slower time decay and no
promoted-team prior (`CUP_*` below): clubs play only 6-17 European matches a season, so a
longer memory is needed, and in UEFA data the "weakest teams" are qualifier minnows, a bad
default for a club new to Europe. A club with no UEFA history at all gets the average.

There are no odds for these matches in any free source we found, so there is no market
comparison, no pick and no backtest bankroll here: forecasts only."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from football_predictor.data.espn import CUP_NAMES, load_cup_matches
from football_predictor.data.fixtures import iso_utc
from football_predictor.log import get_logger
from football_predictor.model.dixon_coles import DixonColes
from football_predictor.model.markets import market_probs

log = get_logger(__name__)

CUP_HALF_LIFE_DAYS = 730.0
CUP_PRIOR_WEIGHT = 0.0
CUP_MAX_GOALS = 10
ROUND_DAYS = 4  # a matchday spans Tuesday-Thursday at most
MIN_TRAIN = 300
GRID_SIZE = 6
STAGES_UK = {
    "league-phase": "Загальний етап",
    "knockout-round-playoffs": "Плей-оф раунд",
    "round-of-16": "1/8 фіналу",
    "quarterfinals": "1/4 фіналу",
    "semifinals": "1/2 фіналу",
    "final": "Фінал",
}


def fit_cup_model(
    train: pd.DataFrame,
    as_of: pd.Timestamp,
    *,
    half_life_days: float = CUP_HALF_LIFE_DAYS,
    prior_weight: float = CUP_PRIOR_WEIGHT,
) -> DixonColes:
    """Dixon-Coles on finished cup matches dated before `as_of`."""
    tr = train[train["finished"] & (train["date"] < as_of)]
    model = DixonColes(half_life_days, CUP_MAX_GOALS, prior_weight=prior_weight)
    model.fit(tr, as_of=as_of)
    if prior_weight == 0:
        model.weak_attack = model.weak_defence = 0.0  # unknown club = UEFA average
    return model


def next_round(matches: pd.DataFrame, code: str, now: pd.Timestamp) -> pd.DataFrame:
    """Unplayed matches of competition `code` from the next kick-off after `now` up to
    ROUND_DAYS later (one matchday or one leg of a knockout round)."""
    fut = matches[(matches["league"] == code) & ~matches["finished"] & (matches["kickoff"] > now)]
    if fut.empty:
        return fut
    first = fut["kickoff"].min()
    return fut[fut["kickoff"] < first + pd.Timedelta(days=ROUND_DAYS)]


def _hex(c: str) -> str | None:
    c = str(c or "").strip().lstrip("#")
    return (
        f"#{c.upper()}" if len(c) == 6 and all(x in "0123456789abcdefABCDEF" for x in c) else None
    )


def cup_team_entry(name: str, row: Mapping[str, Any], side: str) -> dict[str, Any]:
    """state.json `teams[name]` for a club known only from ESPN (code, colours, logo)."""
    abbr = "".join(ch for ch in str(row.get(f"{side}_abbr") or "") if ch.isalnum()).upper()
    words = [w for w in name.replace("-", " ").split() if w[:1].isalpha()]
    code = abbr[:3] if len(abbr) >= 3 else ("".join(w[0] for w in words) + "XXX")[:3].upper()
    primary = _hex(row.get(f"{side}_color")) or "#8A8F98"
    second = "#FFFFFF" if primary != "#FFFFFF" else "#000000"
    entry: dict[str, Any] = {"code": code, "name_uk": name, "colors": [primary, second]}
    logo = str(row.get(f"{side}_logo") or "")
    if logo.startswith("https://"):
        entry["crest_url"] = logo
    return entry


def cups_block(
    data_dir: Path, now: datetime | pd.Timestamp, codes: tuple[str, ...] = ("UCL",)
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """(cups, teams): one entry per competition with a next round on the calendar, and
    display data for its clubs (ESPN names). Empty when nothing is cached or nothing is
    scheduled."""
    now_ts = pd.Timestamp(now)
    now_ts = now_ts.tz_localize("UTC") if now_ts.tzinfo is None else now_ts.tz_convert("UTC")
    matches = load_cup_matches(data_dir)
    if matches.empty:
        return [], {}
    as_of = pd.Timestamp(now_ts.date())
    train = matches[matches["finished"] & (matches["date"] < as_of)]
    cups: list[dict[str, Any]] = []
    teams: dict[str, dict[str, Any]] = {}
    model: DixonColes | None = None
    for code in codes:
        rows = next_round(matches, code, now_ts)
        if rows.empty:
            continue
        if model is None:
            if len(train) < MIN_TRAIN:
                log.warning("cup_history_too_short", n=len(train))
                return [], {}
            model = fit_cup_model(train, as_of)
        xg = model.expected_goals(rows)
        probs = model.predict(rows)
        items = []
        for idx, r in rows.iterrows():
            mat = model.score_matrix(r["home"], r["away"])
            p = probs.loc[idx, ["p_h", "p_d", "p_a"]].to_numpy(float)
            if not np.isfinite(p).all():
                continue
            items.append(
                {
                    "match_id": r["match_id"],
                    "kickoff": iso_utc(r["kickoff"]),
                    "home": r["home"],
                    "away": r["away"],
                    "stage": STAGES_UK.get(r["stage"], ""),
                    "p_model": dict(zip("hda", _round3(p), strict=True)),
                    "exp_goals": {
                        "home": round(float(xg.at[idx, "lam_home"]), 2),
                        "away": round(float(xg.at[idx, "lam_away"]), 2),
                    },
                    "score_grid": [
                        [round(float(c), 4) for c in row] for row in mat[:GRID_SIZE, :GRID_SIZE]
                    ],
                    "markets": market_probs(mat),
                    "new_in_europe": [
                        side for side in ("home", "away") if model.n_matches.get(r[side], 0.0) < 3.0
                    ],
                }
            )
            for side in ("home", "away"):
                teams.setdefault(r[side], cup_team_entry(r[side], r, side))
        if items:
            cups.append(
                {
                    "code": code,
                    "name": CUP_NAMES.get(code, code),
                    "season": str(rows["season"].iloc[0]),
                    "upcoming": items,
                }
            )
    log.info("cups_built", cups=[c["code"] for c in cups], n=sum(len(c["upcoming"]) for c in cups))
    return cups, teams


def _round3(p: np.ndarray) -> list[float]:
    """Rounded to 4 dp, summing to exactly 1 (the largest absorbs the rounding)."""
    r = [round(float(x), 4) for x in p]
    k = int(np.argmax(p))
    r[k] = round(1.0 - sum(v for i, v in enumerate(r) if i != k), 4)
    return r

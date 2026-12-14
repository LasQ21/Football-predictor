"""Walk-forward betting simulation over historical matches.

Causality rules (the whole point of a backtest is to not cheat):
- matches are processed date by date; every bet of a date is sized from the bankroll at the
  START of that date, and nothing settles until all of that date's bets are placed;
- the weekly bet budget (ISO calendar week = "round") is spent date by date in order of edge,
  never looking at later dates of the same week;
- probabilities must themselves be pre-match (the model modules guarantee that).

Drawdown kill: when the end-of-day bankroll is `drawdown_kill` or more below its kill-line peak,
betting stops for the rest of that season and resumes when the next season starts. On resumption
the kill-line peak is reset to the bankroll at that moment, so the new season gets a fair run
instead of being re-killed after one date for the old season's losses. The reported
`max_drawdown` is unaffected: it is always computed on the full, global bankroll curve.

Minimum stake: once 3% (max_stake_pct) of the bankroll is below `min_stake`, every Kelly stake
rounds to "no bet" and betting stops for good (a bankroll that cannot bet cannot recover). That
is what would really happen, so it is kept, but it is never silent: the skipped picks are
counted (`summary["min_stake_skipped"]`, first date in `summary["min_stake_since"]`, seasons in
`summary["min_stake_seasons"]`) and logged.

Flat-stake evaluation (`summary["flat"]`, `flat_stake_bets`): because a shrinking bankroll can
end the Kelly simulation early, the strategy's picks are also evaluated independently of the
bankroll: every value pick (same `pick_bet` filters, same weekly cap, largest edge first, no
drawdown kill, no minimum stake) settled at 1 unit. Its ROI covers every season.

CLV is measured against Pinnacle's closing price with the margin removed (proportional
de-vig), the standard proxy for whether we beat the efficient price; falls back to the
Betfair Exchange close (football-data has no Pinnacle prices from mid-2025/26), then the
market-average close, else NaN."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from football_predictor.betting.staking import OUTCOMES, kelly_stake, pick_bet
from football_predictor.config import BettingConfig
from football_predictor.log import get_logger
from football_predictor.model.market import SHARP_SOURCES

log = get_logger(__name__)

BET_COLUMNS = [
    "match_id",
    "date",
    "season",
    "league",
    "home",
    "away",
    "outcome",
    "result",
    "p_model",
    "odds",
    "edge",
    "stake",
    "pnl",
    "bankroll_after",
    "clv",
]

BOOTSTRAP_RESAMPLES = 1000
BOOTSTRAP_SEED = 20261214


FLAT_COLUMNS = ["match_id", "date", "season", "outcome", "result", "p_model", "odds", "edge",
                "pnl", "clv"]  # fmt: skip


@dataclass
class BacktestResult:
    bets: pd.DataFrame
    summary: dict
    equity: pd.Series = field(default_factory=lambda: pd.Series(dtype=float, name="bankroll"))
    flat_bets: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=FLAT_COLUMNS))


def _fair_close_odds(row: pd.Series, outcome: str) -> float:
    """1 / de-vigged closing probability of `outcome`; Pinnacle first, then Betfair Exchange,
    then market average (`model.market.SHARP_SOURCES`)."""
    for src in SHARP_SOURCES:
        odds = np.array([row.get(f"close_{src}_{o}", np.nan) for o in OUTCOMES], dtype=float)
        if np.all(np.isfinite(odds)) and np.all(odds > 1.0):
            inv = 1.0 / odds
            p = inv[OUTCOMES.index(outcome)] / inv.sum()
            return float(1.0 / p)
    return math.nan


def _max_drawdown(curve: np.ndarray) -> float:
    """Largest fall from a running peak, as a fraction of that peak."""
    if curve.size == 0:
        return 0.0
    peak = np.maximum.accumulate(curve)
    return float(np.max(1.0 - curve / peak))


def _bootstrap_roi_ci(stake: np.ndarray, pnl: np.ndarray) -> tuple[float, float]:
    """90% percentile CI of ROI by resampling bets (fixed seed => reproducible reports)."""
    n = stake.size
    if n == 0:
        return (math.nan, math.nan)
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    idx = rng.integers(0, n, size=(BOOTSTRAP_RESAMPLES, n))
    rois = pnl[idx].sum(axis=1) / stake[idx].sum(axis=1)
    lo, hi = np.percentile(rois, [5, 95])
    return (float(lo), float(hi))


def _sim_rows(matches: pd.DataFrame, probs: pd.DataFrame) -> pd.DataFrame:
    """Matches with a probability row, probabilities joined, sorted by date."""
    probs = probs[["p_h", "p_d", "p_a"]].dropna()
    rows = matches.loc[matches.index.intersection(probs.index)].copy()
    rows = rows.join(probs, how="inner")
    rows["date"] = pd.to_datetime(rows["date"])
    return rows.sort_values(["date"], kind="stable")


def _day_candidates(day: pd.DataFrame, cfg: BettingConfig, skip=None) -> list:
    """(pick, row) for the value picks of one date, largest edge first (match_id breaks ties,
    so runs are deterministic). `skip(row)` -> True excludes a row (killed seasons)."""
    candidates = []
    for _, r in day.iterrows():
        if skip is not None and skip(r):
            continue
        odds_row = {o: r[f"odds_{cfg.bet_odds}_{o}"] for o in OUTCOMES}
        pick = pick_bet(r, odds_row, cfg)
        if pick is not None:
            candidates.append((pick, r))
    candidates.sort(key=lambda c: (-c[0].edge, c[1]["match_id"]))
    return candidates


def _week(date: pd.Timestamp) -> tuple[int, int]:
    iso = date.isocalendar()
    return (iso.year, iso.week)


def flat_stake_bets(matches: pd.DataFrame, probs: pd.DataFrame, cfg: BettingConfig) -> pd.DataFrame:
    """Every value pick settled at 1 unit: same `pick_bet` filters and weekly cap (largest
    edge first) as `run_backtest`, but no bankroll, no minimum stake and no drawdown kill.
    One row per pick: FLAT_COLUMNS, `pnl` in units (odds - 1 or -1)."""
    rows = _sim_rows(matches, probs)
    week_count: dict[tuple[int, int], int] = {}
    out: list[dict] = []
    for date, day in rows.groupby("date", sort=True):
        week = _week(date)
        for pick, r in _day_candidates(day, cfg):
            if week_count.get(week, 0) >= cfg.max_bets_per_round:
                break
            week_count[week] = week_count.get(week, 0) + 1
            won = r["result"] == pick.outcome.upper()
            fair = _fair_close_odds(r, pick.outcome)
            out.append(
                {
                    "match_id": r["match_id"],
                    "date": date,
                    "season": r["season"],
                    "outcome": pick.outcome.upper(),
                    "result": r["result"],
                    "p_model": pick.p,
                    "odds": pick.odds,
                    "edge": pick.edge,
                    "pnl": pick.odds - 1.0 if won else -1.0,
                    "clv": pick.odds / fair - 1.0 if math.isfinite(fair) else math.nan,
                }
            )
    return pd.DataFrame(out, columns=FLAT_COLUMNS)


def flat_summary(flat: pd.DataFrame, seasons: list[str] | None = None) -> dict:
    """n_bets, profit (units), roi, roi_ci90, mean_clv, share_clv_positive, by_season
    (n_bets, profit, roi per season, in `seasons` order if given) of 1-unit bets."""
    n = len(flat)
    pnl = flat["pnl"].to_numpy(dtype=float)
    clv = flat["clv"].dropna()
    g = flat.groupby("season")
    by_season = pd.DataFrame({"n_bets": g.size(), "profit": g["pnl"].sum()})
    if seasons is not None:
        by_season = by_season.reindex(seasons)
    by_season["n_bets"] = by_season["n_bets"].fillna(0).astype(int)
    by_season["profit"] = by_season["profit"].fillna(0.0)
    by_season["roi"] = by_season["profit"] / by_season["n_bets"].where(by_season["n_bets"] > 0)
    by_season.index.name = "season"
    return {
        "n_bets": n,
        "profit": float(pnl.sum()),
        "roi": float(pnl.sum() / n) if n else math.nan,
        "roi_ci90": _bootstrap_roi_ci(np.ones(n), pnl),
        "mean_clv": float(clv.mean()) if len(clv) else math.nan,
        "share_clv_positive": float((clv > 0).mean()) if len(clv) else math.nan,
        "by_season": by_season,
    }


def run_backtest(matches: pd.DataFrame, probs: pd.DataFrame, cfg: BettingConfig) -> BacktestResult:
    """Simulate betting on every match that has a probability row (index-aligned with
    `matches`); matches without probabilities are ignored entirely."""
    rows = _sim_rows(matches, probs)

    # Season order by first appearance (season codes like "9900" -> "0001" do not sort).
    season_rank = {
        s: i for i, s in enumerate(rows.groupby("season")["date"].min().sort_values().index)
    }

    bankroll = float(cfg.initial_bankroll)
    kill_peak = bankroll  # peak for the kill rule only; reset when betting resumes
    killed_rank: int | None = None  # betting off for seasons with rank <= this
    resumed = True  # whether kill_peak was already reset after the last kill
    killed_seasons: list[str] = []
    week_count: dict[tuple[int, int], int] = {}
    bets: list[dict] = []
    equity: dict[pd.Timestamp, float] = {}

    starved: list[tuple[pd.Timestamp, str]] = []  # picks skipped: max stake < min_stake
    starved_week: dict[tuple[int, int], int] = {}  # of those, per ISO week (weekly cap applies)

    for date, day in rows.groupby("date", sort=True):
        week = _week(date)
        start_bankroll = bankroll
        day_rank = max(season_rank[s] for s in day["season"])
        if not resumed and day_rank > killed_rank:
            kill_peak, resumed = start_bankroll, True  # new season after a kill: fresh line

        def killed(r, kr=killed_rank) -> bool:
            return kr is not None and season_rank[r["season"]] <= kr

        candidates = _day_candidates(day, cfg, skip=killed)

        placed = []
        cash = start_bankroll
        for pick, r in candidates:
            if week_count.get(week, 0) >= cfg.max_bets_per_round:
                break
            kelly = kelly_stake(pick.p, pick.odds, start_bankroll, cfg)
            # Even the capped maximum stake is below the bookmaker's minimum: no pick can be
            # bet at all until the bankroll recovers (it cannot: nothing is staked).
            too_small = math.floor(cfg.max_stake_pct * start_bankroll + 1e-9) < cfg.min_stake
            if kelly <= 0 and too_small:
                if not starved:
                    log.warning(
                        "bankroll_too_small_for_min_stake",
                        date=f"{date:%Y-%m-%d}",
                        bankroll=round(start_bankroll, 2),
                        min_stake=cfg.min_stake,
                    )
                # Count only picks the weekly cap would have let through.
                if week_count.get(week, 0) + starved_week.get(week, 0) < cfg.max_bets_per_round:
                    starved.append((date, r["season"]))
                    starved_week[week] = starved_week.get(week, 0) + 1
                continue
            stake = float(min(kelly, math.floor(cash)))  # cannot stake money already on the table
            if stake <= 0 or stake < cfg.min_stake:
                continue
            cash -= stake
            week_count[week] = week_count.get(week, 0) + 1
            placed.append((pick, r, stake))

        # Settle only after the whole date is placed.
        for pick, r, stake in placed:
            won = r["result"] == pick.outcome.upper()
            pnl = stake * (pick.odds - 1.0) if won else -stake
            bankroll += pnl
            fair = _fair_close_odds(r, pick.outcome)
            bets.append(
                {
                    "match_id": r["match_id"],
                    "date": date,
                    "season": r["season"],
                    "league": r.get("league"),
                    "home": r.get("home"),
                    "away": r.get("away"),
                    "outcome": pick.outcome.upper(),
                    "result": r["result"],
                    "p_model": pick.p,
                    "odds": pick.odds,
                    "edge": pick.edge,
                    "stake": stake,
                    "pnl": pnl,
                    "bankroll_after": bankroll,
                    "clv": pick.odds / fair - 1.0 if math.isfinite(fair) else math.nan,
                }
            )
        equity[date] = bankroll

        kill_peak = max(kill_peak, bankroll)
        killed_now = bankroll <= kill_peak * (1.0 - cfg.drawdown_kill)
        if killed_now and (killed_rank is None or killed_rank < day_rank):
            killed_rank, resumed = day_rank, False
            killed_seasons.append(next(s for s, i in season_rank.items() if i == day_rank))

    bets_df = pd.DataFrame(bets, columns=BET_COLUMNS)
    equity_s = pd.Series(equity, name="bankroll", dtype=float)
    equity_s.index.name = "date"
    summary = _summarise(bets_df, equity_s, rows, cfg)
    summary["killed_seasons"] = killed_seasons
    summary["min_stake_skipped"] = len(starved)
    summary["min_stake_since"] = f"{starved[0][0]:%Y-%m-%d}" if starved else None
    summary["min_stake_seasons"] = list(dict.fromkeys(s for _, s in starved))
    if starved:
        log.warning(
            "betting_stopped_min_stake",
            since=summary["min_stake_since"],
            skipped=len(starved),
            seasons=summary["min_stake_seasons"],
        )
    flat = flat_stake_bets(matches, probs, cfg)
    summary["flat"] = flat_summary(flat, list(dict.fromkeys(rows["season"])))
    return BacktestResult(bets=bets_df, summary=summary, equity=equity_s, flat_bets=flat)


def _summarise(
    bets: pd.DataFrame, equity: pd.Series, rows: pd.DataFrame, cfg: BettingConfig
) -> dict:
    staked = float(bets["stake"].sum())
    profit = float(bets["pnl"].sum())
    clv = bets["clv"].dropna()
    curve = np.concatenate([[cfg.initial_bankroll], equity.to_numpy(dtype=float)])

    seasons = list(dict.fromkeys(rows["season"]))  # all seasons simulated, in date order
    g = bets.groupby("season")
    by_season = pd.DataFrame(
        {
            "n_bets": g.size(),
            "staked": g["stake"].sum(),
            "profit": g["pnl"].sum(),
        }
    ).reindex(seasons)
    by_season["n_bets"] = by_season["n_bets"].fillna(0).astype(int)
    by_season[["staked", "profit"]] = by_season[["staked", "profit"]].fillna(0.0)
    by_season["roi"] = by_season["profit"] / by_season["staked"].where(by_season["staked"] > 0)
    by_season.index.name = "season"

    return {
        "n_bets": len(bets),
        "staked": staked,
        "profit": profit,
        "roi": profit / staked if staked > 0 else math.nan,
        "roi_ci90": _bootstrap_roi_ci(
            bets["stake"].to_numpy(dtype=float), bets["pnl"].to_numpy(dtype=float)
        ),
        "mean_clv": float(clv.mean()) if len(clv) else math.nan,
        "share_clv_positive": float((clv > 0).mean()) if len(clv) else math.nan,
        "max_drawdown": _max_drawdown(curve),
        "initial_bankroll": float(cfg.initial_bankroll),
        "final_bankroll": float(curve[-1]),
        "by_season": by_season,
    }

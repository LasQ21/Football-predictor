"""End-to-end backtest: matches on disk -> walk-forward probabilities -> betting simulation ->
gate -> report.

Every probability source here is strictly pre-match:
- elo, dixon_coles: the model modules guarantee it (sequential / walk-forward fits);
- market: de-vigged CLOSING odds (Pinnacle, else Betfair Exchange, else market average). The
  close is the best public estimate available just before kick-off, so it is the benchmark to
  beat, not an input to the bets (bets use pre-match odds, see backtest.engine);
- base_rate: H/D/A shares of all matches of the league in earlier seasons only.

Model comparison (`evaluate_all`) is done on the rows where EVERY source has probabilities, so
no model looks better just because it skipped hard matches (e.g. early-season rows)."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd

from football_predictor.backtest.engine import BacktestResult, run_backtest
from football_predictor.backtest.gate import check_gate
from football_predictor.backtest.report import write_report
from football_predictor.config import ModelConfig, Settings
from football_predictor.data.football_data import load_matches
from football_predictor.log import get_logger
from football_predictor.model.elo import elo_probabilities
from football_predictor.model.evaluate import brier, log_loss
from football_predictor.model.market import devig_first_available
from football_predictor.model.walk_forward import blend, dixon_coles_walk_forward

log = get_logger(__name__)

PROB_COLS = ["p_h", "p_d", "p_a"]
MODELS = ("elo", "dixon_coles", "blend")
SOURCES = (*MODELS, "market", "base_rate")


class NoDataError(RuntimeError):
    """No matches found under `<paths.data>/raw/`."""


# --- probabilities -----------------------------------------------------------------------


def market_probabilities(matches: pd.DataFrame) -> pd.DataFrame:
    """De-vigged closing odds: Pinnacle where all three prices exist, else Betfair Exchange,
    else market average (`model.market.SHARP_SOURCES`).

    Rows with none of them are omitted. Index = the input rows'."""
    return devig_first_available(matches, "close").dropna()


def base_rate_probabilities(matches: pd.DataFrame) -> pd.DataFrame:
    """Per (league, season): shares of H, D, A among all matches of that league dated before
    the season's first match. A league's first season has no history and is omitted."""
    parts = []
    for _, g in matches.groupby("league", sort=False):
        season_start = g.groupby("season")["date"].min().sort_values()
        for season, start in season_start.items():
            hist = g.loc[g["date"] < start, "result"]
            if hist.empty:
                continue
            shares = hist.value_counts(normalize=True).reindex(["H", "D", "A"], fill_value=0.0)
            rows = g.index[g["season"] == season]
            parts.append(
                pd.DataFrame(
                    np.tile(shares.to_numpy(dtype=float), (len(rows), 1)),
                    index=rows,
                    columns=PROB_COLS,
                )
            )
    if not parts:
        return pd.DataFrame(columns=PROB_COLS, dtype=float)
    out = pd.concat(parts)
    return out.loc[matches.index[matches.index.isin(out.index)]]


def predict_all(matches: pd.DataFrame, model_cfg: ModelConfig) -> dict[str, pd.DataFrame]:
    """Out-of-sample p_h/p_d/p_a for every source in SOURCES, each indexed like `matches`
    (rows a source cannot predict are absent, never NaN-filled)."""
    elo = elo_probabilities(matches, k=model_cfg.elo_k, home_adv=model_cfg.elo_home_adv)
    elo = elo[PROB_COLS]
    dc = dixon_coles_walk_forward(
        matches,
        half_life_days=model_cfg.dc_half_life_days,
        max_goals=model_cfg.dc_max_goals,
        refit_days=model_cfg.dc_refit_days,
        min_train_matches=model_cfg.dc_min_train_matches,
    )[PROB_COLS]
    preds = {
        "elo": elo,
        "dixon_coles": dc,
        "blend": blend(elo, dc),
        "market": market_probabilities(matches),
        "base_rate": base_rate_probabilities(matches),
    }
    log.info("predicted", **{name: len(p) for name, p in preds.items()})
    return preds


# --- evaluation --------------------------------------------------------------------------


def common_index(preds: dict[str, pd.DataFrame]) -> pd.Index:
    """Rows where every source has finite probabilities (in the first source's order)."""
    idx: pd.Index | None = None
    for p in preds.values():
        ok = p.index[np.isfinite(p[PROB_COLS].to_numpy(dtype=float)).all(axis=1)]
        idx = ok if idx is None else idx[idx.isin(ok)]
    return idx if idx is not None else pd.Index([])


def evaluate_all(matches: pd.DataFrame, preds: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """log_loss, brier and n per source, all on the same common rows (see `common_index`).

    The common row count is also stored in `.attrs["n_common"]`."""
    idx = common_index(preds)
    result = matches.loc[idx, "result"]
    rows = {}
    for name, p in preds.items():
        sub = p.loc[idx, PROB_COLS]
        rows[name] = {
            "log_loss": log_loss(sub, result) if len(idx) else math.nan,
            "brier": brier(sub, result) if len(idx) else math.nan,
            "n": len(idx),
        }
    table = pd.DataFrame.from_dict(rows, orient="index")
    table["n"] = table["n"].astype(int)
    table.index.name = "model"
    table.attrs["n_common"] = len(idx)
    return table


def _metrics_for_report(metrics: pd.DataFrame) -> dict[str, dict]:
    return {
        str(name): {"log_loss": float(r.log_loss), "brier": float(r.brier), "n": int(r.n)}
        for name, r in metrics.iterrows()
    }


# --- orchestration -----------------------------------------------------------------------


def run(settings: Settings) -> tuple[BacktestResult, bool, list[str], pd.DataFrame, Path]:
    """Full backtest with `settings`. Returns (result, gate_ok, gate_reasons, metrics,
    report_path). Raises NoDataError if there are no matches on disk."""
    matches = load_matches(settings)
    if matches.empty:
        raise NoDataError(f"no matches under {settings.paths.data}/raw")
    log.info(
        "matches_loaded",
        n=len(matches),
        seasons=matches["season"].nunique(),
        leagues=matches["league"].nunique(),
    )

    preds = predict_all(matches, settings.model)
    metrics = evaluate_all(matches, preds)
    log.info("evaluated", n_common=metrics.attrs["n_common"])

    probs = preds[settings.model.use]
    result = run_backtest(matches, probs, settings.betting)
    gate_ok, reasons = check_gate(result.summary, settings.gate)
    report_path = write_report(
        result, gate_ok, reasons, _metrics_for_report(metrics), settings, settings.paths.reports
    )
    log.info(
        "backtest_done",
        model=settings.model.use,
        n_bets=result.summary["n_bets"],
        gate_ok=gate_ok,
        report=str(report_path),
    )
    return result, gate_ok, reasons, metrics, report_path

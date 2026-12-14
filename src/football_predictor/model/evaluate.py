"""Proper scoring rules for 1X2 probabilities.

Log-loss is the primary metric (it punishes confident mistakes, which is what loses money);
Brier is reported alongside because it is bounded and less dominated by a few outliers."""

from __future__ import annotations

import numpy as np
import pandas as pd

PROB_COLS = ["p_h", "p_d", "p_a"]
_OUTCOME_POS = {"H": 0, "D": 1, "A": 2}
_EPS = 1e-15


def _aligned(probs: pd.DataFrame, result: pd.Series) -> tuple[np.ndarray, np.ndarray]:
    """Rows present in both, with finite probabilities and a valid result.

    Returns (P[n, 3], outcome position[n])."""
    res = result.reindex(probs.index)
    p = probs[PROB_COLS].to_numpy(dtype=float)
    pos = res.map(_OUTCOME_POS).to_numpy(dtype=float)
    keep = np.isfinite(p).all(axis=1) & np.isfinite(pos)
    return p[keep], pos[keep].astype(int)


def log_loss(probs: pd.DataFrame, result: pd.Series) -> float:
    """Mean negative log-probability of the actual outcome (natural log; lower is better)."""
    p, pos = _aligned(probs, result)
    if len(p) == 0:
        return float("nan")
    picked = np.clip(p[np.arange(len(p)), pos], _EPS, 1.0)
    return float(-np.log(picked).mean())


def brier(probs: pd.DataFrame, result: pd.Series) -> float:
    """Multi-class Brier score: mean over rows of sum_k (p_k - 1{outcome=k})^2, range 0..2."""
    p, pos = _aligned(probs, result)
    if len(p) == 0:
        return float("nan")
    onehot = np.zeros_like(p)
    onehot[np.arange(len(p)), pos] = 1.0
    return float(((p - onehot) ** 2).sum(axis=1).mean())


def calibration_table(probs: pd.DataFrame, result: pd.Series, bins: int = 10) -> pd.DataFrame:
    """Reliability table with H, D and A pooled: each (match, outcome) pair is one forecast.

    Equal-width bins on [0, 1]; columns bin_lo, bin_hi, n, p_mean (mean forecast),
    obs_freq (share of those forecasts that happened). Empty bins are dropped."""
    p, pos = _aligned(probs, result)
    onehot = np.zeros_like(p)
    onehot[np.arange(len(p)), pos] = 1.0
    f, o = p.ravel(), onehot.ravel()
    edges = np.linspace(0.0, 1.0, bins + 1)
    b = np.clip(np.digitize(f, edges[1:-1]), 0, bins - 1)
    n = np.bincount(b, minlength=bins)
    with np.errstate(invalid="ignore", divide="ignore"):
        p_mean = np.bincount(b, weights=f, minlength=bins) / n
        obs = np.bincount(b, weights=o, minlength=bins) / n
    table = pd.DataFrame(
        {"bin_lo": edges[:-1], "bin_hi": edges[1:], "n": n, "p_mean": p_mean, "obs_freq": obs}
    )
    return table[table["n"] > 0].reset_index(drop=True)

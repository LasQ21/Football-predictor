"""Walk-forward (out-of-sample) predictions and simple model blending."""

from __future__ import annotations

import numpy as np
import pandas as pd

from football_predictor.model.dixon_coles import DixonColes

PROB_COLS = ["p_h", "p_d", "p_a"]


def dixon_coles_walk_forward(
    matches: pd.DataFrame,
    half_life_days: float = 365.0,
    max_goals: int = 10,
    refit_days: int = 7,
    min_train_matches: int = 380,
    **dc_kwargs,
) -> pd.DataFrame:
    """Out-of-sample Dixon-Coles probabilities, one independent model per league.

    For each match date D of a league with at least `min_train_matches` matches dated
    strictly before D, the model is (re)fitted on exactly those matches (as_of = D) if
    `refit_days` or more days have passed since the last fit, and then predicts all of D's
    matches. Matches on D never enter the fit used for D, so there is no same-day leakage.
    Rows without enough history are omitted. Output keeps the input's index and order."""
    parts: list[pd.DataFrame] = []
    for _, g in matches.groupby("league", sort=False):
        g = g.sort_values("date", kind="stable")
        dates = pd.to_datetime(g["date"]).to_numpy()
        unique_dates, first = np.unique(dates, return_index=True)
        bounds = np.r_[first, len(g)]
        model = DixonColes(half_life_days, max_goals, **dc_kwargs)  # reused -> warm starts
        last_fit: np.datetime64 | None = None
        for j, d in enumerate(unique_dates):
            n_before = bounds[j]
            if n_before < min_train_matches:
                continue
            if last_fit is None or (d - last_fit) >= np.timedelta64(refit_days, "D"):
                model.fit(g.iloc[:n_before], as_of=pd.Timestamp(d))
                last_fit = d
            parts.append(model.predict(g.iloc[n_before : bounds[j + 1]]))
    if not parts:
        return pd.DataFrame(columns=PROB_COLS, dtype=float)
    out = pd.concat(parts)
    return out.loc[matches.index[matches.index.isin(out.index)]]


def blend(*prob_frames: pd.DataFrame, weights: list[float] | None = None) -> pd.DataFrame:
    """(Weighted) average of several probability frames on their common rows, renormalised.

    Only rows present in every frame are returned (in the first frame's order); a NaN in any
    input makes that row NaN rather than silently falling back to the other models."""
    if not prob_frames:
        raise ValueError("blend needs at least one probability frame")
    idx = prob_frames[0].index
    for f in prob_frames[1:]:
        idx = idx[idx.isin(f.index)]
    w = np.ones(len(prob_frames)) if weights is None else np.asarray(weights, dtype=float)
    if len(w) != len(prob_frames):
        raise ValueError("one weight per frame")
    stack = np.stack([f.loc[idx, PROB_COLS].to_numpy(dtype=float) for f in prob_frames])
    avg = np.tensordot(w / w.sum(), stack, axes=1)
    avg /= avg.sum(axis=1, keepdims=True)
    return pd.DataFrame(avg, index=idx, columns=PROB_COLS)

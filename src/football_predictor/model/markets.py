"""Every market a score matrix can price, not only 1X2.

The Dixon-Coles model gives a full probability matrix P(home goals = i, away goals = j), so
totals, both teams to score, double chance, handicaps and team totals all follow from it with
no extra fitting. They are as good (and as limited) as the matrix: the backtest found no edge
over the bookmakers in 1X2, totals or Asian handicaps, so these are forecasts, not bet tips.

Handicap convention (European style, applied to the home side): line L means the home team's
goal difference plus L; "win" is > 0, "push" (stake back on an Asian line) is == 0."""

from __future__ import annotations

from typing import Any

import numpy as np

TOTAL_LINES = (0.5, 1.5, 2.5, 3.5, 4.5)
HANDICAP_LINES = (-2.5, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.5)
TEAM_LINES = (0.5, 1.5, 2.5)


def _check(mat: np.ndarray) -> np.ndarray:
    m = np.asarray(mat, dtype=float)
    if m.ndim != 2 or m.shape[0] != m.shape[1] or m.shape[0] < 2:
        raise ValueError("score matrix must be square, at least 2x2")
    total = m.sum()
    if not np.isfinite(total) or total <= 0:
        raise ValueError("score matrix has no probability mass")
    return m / total


def _r(x: float) -> float:
    return round(float(x), 4)


def market_probs(mat: np.ndarray) -> dict[str, Any]:
    """All markets from one score matrix (rows = home goals). Probabilities rounded to 4 dp.

    Keys: totals {"0.5": {"over", "under"}, ...}, btts {"yes", "no"}, double_chance
    {"1x", "12", "x2"}, handicap [{"line", "win", "push", "lose"}, ...] for the home side,
    team_totals {"home": {"0.5": over, ...}, "away": {...}}, clean_sheet {"home", "away"},
    margin {"home_2plus", "home_1", "draw", "away_1", "away_2plus"}."""
    m = _check(mat)
    n = m.shape[0]
    i, j = np.indices((n, n))
    total, diff = i + j, i - j
    p_h, p_d, p_a = m[diff > 0].sum(), m[diff == 0].sum(), m[diff < 0].sum()

    totals = {}
    for line in TOTAL_LINES:
        over = m[total > line].sum()
        totals[str(line)] = {"over": _r(over), "under": _r(1.0 - over)}

    handicap = []
    for line in HANDICAP_LINES:
        adj = diff + line
        handicap.append(
            {
                "line": line,
                "win": _r(m[adj > 0].sum()),
                "push": _r(m[adj == 0].sum()),
                "lose": _r(m[adj < 0].sum()),
            }
        )

    home_goals, away_goals = m.sum(axis=1), m.sum(axis=0)
    goals = np.arange(n)
    team_totals = {
        side: {str(line): _r(dist[goals > line].sum()) for line in TEAM_LINES}
        for side, dist in (("home", home_goals), ("away", away_goals))
    }
    btts = m[(i > 0) & (j > 0)].sum()
    return {
        "totals": totals,
        "btts": {"yes": _r(btts), "no": _r(1.0 - btts)},
        "double_chance": {"1x": _r(p_h + p_d), "12": _r(p_h + p_a), "x2": _r(p_d + p_a)},
        "handicap": handicap,
        "team_totals": team_totals,
        "clean_sheet": {"home": _r(away_goals[0]), "away": _r(home_goals[0])},
        "margin": {
            "home_2plus": _r(m[diff >= 2].sum()),
            "home_1": _r(m[diff == 1].sum()),
            "draw": _r(p_d),
            "away_1": _r(m[diff == -1].sum()),
            "away_2plus": _r(m[diff <= -2].sum()),
        },
    }


def devig_two_way(odds_a: float, odds_b: float) -> tuple[float, float] | None:
    """Fair probabilities of a two-outcome market (proportional de-vig); None if a price is
    missing or not above 1."""
    try:
        a, b = float(odds_a), float(odds_b)
    except (TypeError, ValueError):
        return None
    if not (np.isfinite(a) and np.isfinite(b)) or a <= 1.0 or b <= 1.0:
        return None
    ia, ib = 1.0 / a, 1.0 / b
    return ia / (ia + ib), ib / (ia + ib)

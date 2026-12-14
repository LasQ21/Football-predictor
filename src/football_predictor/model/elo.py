"""Sequential Elo ratings with an ordered-logit 1X2 layer.

Design choices (all strictly pre-match, no lookahead):
- Ratings are keyed by (league, team): leagues are rated independently, so equal team names in
  two leagues never mix and a cross-league move starts afresh as a newcomer.
- Everyone starts at `init_rating` in a league's first season. A team first appearing in a later
  season (promoted, or returning after years away) enters at the mean of the 3 lowest ratings
  among the previous season's teams at that moment: it replaces the relegated sides, and
  promoted teams are about that strong. This keeps the league mean roughly stable.
- Rating update is World-Football-Elo style: K is multiplied by a goal-difference factor
  (1, 1.5, (11 + gd) / 8 for gd <= 1, 2, >= 3), so thrashings move ratings more than 1-0s.
- All matches of a date are predicted from the ratings before that date, and their updates
  are applied together afterwards, so same-day matches never see each other's results.
- Probabilities: x = elo_home + home_adv - elo_away, z = x / scale,
  P(H) = sigmoid(z - w), P(A) = sigmoid(-z - w), P(D) = rest (w >= 0 is the draw band).
  (scale, w) are fitted by maximum likelihood on the (x, result) pairs of all matches already
  played, at most once per season start; before `min_fit_matches` exist, defaults are used.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.special import expit, log_expit

DEFAULT_SCALE = 400.0 / math.log(10.0)  # the logistic scale implicit in Elo's 400-point rule
DEFAULT_DRAW_WIDTH = math.log(0.625 / 0.375)  # gives P(D) = 0.25 for equal teams
_RES_CODE = {"H": 0, "D": 1, "A": 2}


def goal_diff_multiplier(gd: int) -> float:
    """World Football Elo margin-of-victory factor on K."""
    gd = abs(gd)
    if gd <= 1:
        return 1.0
    if gd == 2:
        return 1.5
    return (11.0 + gd) / 8.0


def ordered_logit_probs(x: np.ndarray, scale: float, draw_width: float) -> np.ndarray:
    """(n, 3) array of P(H), P(D), P(A) from rating differences x (home advantage included)."""
    z = np.asarray(x, dtype=float) / scale
    p_h = expit(z - draw_width)
    p_a = expit(-z - draw_width)
    return np.column_stack([p_h, 1.0 - p_h - p_a, p_a])


def fit_ordered_logit(x: np.ndarray, outcome: np.ndarray) -> tuple[float, float]:
    """MLE of (scale, draw_width) given rating differences x and outcome codes 0=H, 1=D, 2=A."""
    x = np.asarray(x, dtype=float)
    is_h, is_d, is_a = outcome == 0, outcome == 1, outcome == 2

    def nll(params: np.ndarray) -> float:
        log_scale, w = params
        z = x / math.exp(log_scale)
        lp_h = log_expit(z - w)
        lp_a = log_expit(-z - w)
        p_d = np.clip(1.0 - np.exp(lp_h) - np.exp(lp_a), 1e-12, 1.0)
        return -(lp_h[is_h].sum() + np.log(p_d[is_d]).sum() + lp_a[is_a].sum()) / len(x)

    res = minimize(
        nll,
        x0=np.array([math.log(DEFAULT_SCALE), DEFAULT_DRAW_WIDTH]),
        method="L-BFGS-B",
        bounds=[(math.log(20.0), math.log(5000.0)), (1e-3, 3.0)],
    )
    return float(math.exp(res.x[0])), float(res.x[1])


def elo_probabilities(
    matches: pd.DataFrame,
    k: float = 20.0,
    home_adv: float = 60.0,
    *,
    init_rating: float = 1500.0,
    min_fit_matches: int = 300,
) -> pd.DataFrame:
    """Pre-match Elo 1X2 probabilities for every row of a Match frame (see module docstring).

    Returns a frame with the input index and columns p_h, p_d, p_a, elo_home, elo_away."""
    n = len(matches)
    order = np.argsort(matches["date"].to_numpy(), kind="stable")
    dates = matches["date"].to_numpy()[order]
    leagues = matches["league"].to_numpy()[order]
    seasons = matches["season"].astype(str).to_numpy()[order]
    homes = matches["home"].to_numpy()[order]
    aways = matches["away"].to_numpy()[order]
    hg = matches["home_goals"].to_numpy(dtype=int)[order]
    ag = matches["away_goals"].to_numpy(dtype=int)[order]
    outcome = np.where(hg > ag, 0, np.where(hg == ag, 1, 2))

    ratings: dict[tuple[str, str], float] = {}
    cur_season: dict[str, str] = {}
    cur_teams: dict[str, set[str]] = {}
    prev_teams: dict[str, set[str]] = {}
    scale, draw_width = DEFAULT_SCALE, DEFAULT_DRAW_WIDTH

    elo_h = np.empty(n)
    elo_a = np.empty(n)
    diff = np.empty(n)
    probs = np.empty((n, 3))

    def enter(league: str, team: str) -> None:
        """Register a team's first match of the current season (entry rating if newcomer)."""
        if team in cur_teams[league]:
            return
        cur_teams[league].add(team)
        prev = prev_teams.get(league)
        if not prev:
            ratings.setdefault((league, team), init_rating)  # league's first season
        elif team not in prev:
            bottom = sorted(ratings[(league, t)] for t in prev)[:3]
            ratings[(league, team)] = float(np.mean(bottom))

    # Boundaries of same-date blocks in the date-sorted arrays.
    starts = np.flatnonzero(np.r_[True, dates[1:] != dates[:-1]])
    ends = np.r_[starts[1:], n]
    for s, e in zip(starts, ends, strict=True):
        # Season roll-over per league; refit the draw model once if any league starts a season.
        refit = False
        for league, season in dict.fromkeys(zip(leagues[s:e], seasons[s:e], strict=True)):
            if cur_season.get(league) != season:
                if league in cur_season:
                    prev_teams[league] = cur_teams[league]
                    refit = True
                cur_season[league] = season
                cur_teams[league] = set()
        if refit and s >= min_fit_matches:
            scale, draw_width = fit_ordered_logit(diff[:s], outcome[:s])

        for i in range(s, e):
            enter(leagues[i], homes[i])
            enter(leagues[i], aways[i])
            elo_h[i] = ratings[(leagues[i], homes[i])]
            elo_a[i] = ratings[(leagues[i], aways[i])]
        diff[s:e] = elo_h[s:e] + home_adv - elo_a[s:e]

        # Apply the day's updates only after every match of the day was predicted.
        expected = 1.0 / (1.0 + 10.0 ** (-diff[s:e] / 400.0))
        for j, i in enumerate(range(s, e)):
            actual = (1.0, 0.5, 0.0)[outcome[i]]
            delta = k * goal_diff_multiplier(hg[i] - ag[i]) * (actual - expected[j])
            ratings[(leagues[i], homes[i])] += delta
            ratings[(leagues[i], aways[i])] -= delta

        probs[s:e] = ordered_logit_probs(diff[s:e], scale, draw_width)

    out = np.empty((n, 5))
    out[order] = np.column_stack([probs, elo_h, elo_a])
    return pd.DataFrame(
        out, index=matches.index, columns=["p_h", "p_d", "p_a", "elo_home", "elo_away"]
    )

"""Stake sizing and bet selection for one match.

Fractional Kelly with hard caps: full Kelly maximises long-run growth only if the probabilities
are exactly right; ours are estimates, so we scale it down and cap the stake per match.

Sanity filter (strategy v2): an edge above `max_edge` is treated as a model error, not as value.
Football 1X2 markets are efficient enough that a real +25% edge essentially never exists; when
the model claims one, it has almost surely mis-rated a team (typically a promoted side it has
barely seen). Such an outcome is never bet, and since the error affects the whole match, no
other outcome of that match is bet either (`pick_bet`)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from football_predictor.config import BettingConfig

OUTCOMES = ("h", "d", "a")


def edge(p: float, odds: float) -> float:
    """Expected profit per 1 UAH staked if `p` is the true probability."""
    return p * odds - 1.0


def _valid(x: float) -> bool:
    return x is not None and not (isinstance(x, float) and math.isnan(x))


def _priced(p: float, odds: float, cfg: BettingConfig) -> bool:
    """A probability and a bettable price (1 < odds <= max_odds)."""
    return _valid(p) and _valid(odds) and 1.0 < odds <= cfg.max_odds


def suspicious(p: float, odds: float, cfg: BettingConfig) -> bool:
    """Edge too large to be believable (> max_edge) on a bettable price: model error."""
    return _priced(p, odds, cfg) and edge(p, odds) > cfg.max_edge


def passes_filters(p: float, odds: float, cfg: BettingConfig) -> bool:
    """Price/edge filters that do not depend on the bankroll: min_edge <= edge <= max_edge."""
    if not _priced(p, odds, cfg):
        return False
    return cfg.min_edge <= edge(p, odds) <= cfg.max_edge


def kelly_stake(p: float, odds: float, bankroll: float, cfg: BettingConfig) -> float:
    """Stake in whole UAH (floored), or 0.0 if the bet should not be placed.

    Full Kelly f* = (p*odds - 1) / (odds - 1), scaled by `kelly_fraction` and capped at
    `max_stake_pct` of the bankroll. Below `min_stake` the bookmaker would not take the bet."""
    if not passes_filters(p, odds, cfg) or not _valid(bankroll) or bankroll <= 0:
        return 0.0
    f = edge(p, odds) / (odds - 1.0) * cfg.kelly_fraction
    f = min(f, cfg.max_stake_pct)
    stake = float(math.floor(f * bankroll + 1e-9))  # tolerance: 0.03*1000 must stay 30
    return stake if stake >= cfg.min_stake and stake > 0 else 0.0


@dataclass(frozen=True)
class Pick:
    outcome: str  # "h", "d" or "a"
    p: float
    odds: float
    edge: float


def _get(row: Mapping, keys: tuple[str, ...]) -> float:
    for k in keys:
        if k in row:
            return float(row[k])
    return math.nan


def pick_bet(p_row: Mapping, odds_row: Mapping, cfg: BettingConfig) -> Pick | None:
    """At most ONE outcome per match: the passing outcome with the largest edge.

    Betting two outcomes of one match partly hedges itself and doubles the margin paid, so we
    never do it. If any bettable outcome is `suspicious` (edge > max_edge), the model is wrong
    about this match and nothing is picked.

    `p_row` keys: `p_h/p_d/p_a` (or `h/d/a`); `odds_row` keys: `h/d/a` (explicit, so a full
    match row cannot silently supply closing odds)."""
    best: Pick | None = None
    for o in OUTCOMES:
        p = _get(p_row, (f"p_{o}", o))
        odds = _get(odds_row, (o,))
        if suspicious(p, odds, cfg):
            return None
        if not passes_filters(p, odds, cfg):
            continue
        e = edge(p, odds)
        if best is None or e > best.edge:
            best = Pick(o, p, odds, e)
    return best

"""Bookmaker odds -> implied probabilities.

Proportional de-vigging (divide 1/odds by their sum) is the simplest unbiased-enough way to turn
a 1X2 market into probabilities; it spreads the margin evenly, which slightly overstates long
shots (favourite-longshot bias), so treat it as a baseline, not the truth."""

from __future__ import annotations

import numpy as np
import pandas as pd

ArrayLike = pd.Series | np.ndarray | list[float]


def _inverse(odds: ArrayLike) -> np.ndarray:
    """1/odds, with odds <= 1 or missing mapped to NaN (such prices are data errors)."""
    o = np.asarray(odds, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(o > 1.0, 1.0 / o, np.nan)


def _index_of(*arrays: ArrayLike) -> pd.Index | None:
    for a in arrays:
        if isinstance(a, pd.Series):
            return a.index
    return None


def devig(odds_h: ArrayLike, odds_d: ArrayLike, odds_a: ArrayLike) -> pd.DataFrame:
    """Fair probabilities p_h, p_d, p_a; a row with any missing/invalid price is all-NaN.

    The index is taken from the first Series argument (RangeIndex for plain arrays), so the
    result aligns with the match frame it came from."""
    inv = np.column_stack([_inverse(odds_h), _inverse(odds_d), _inverse(odds_a)])
    probs = inv / inv.sum(axis=1, keepdims=True)  # NaN anywhere -> NaN row
    probs[np.isnan(probs).any(axis=1)] = np.nan
    return pd.DataFrame(
        probs, columns=["p_h", "p_d", "p_a"], index=_index_of(odds_h, odds_d, odds_a)
    )


# Sharp reference prices, best first: Pinnacle, then Betfair Exchange (football-data dropped
# Pinnacle from mid-2025/26), then the market average.
SHARP_SOURCES = ("pin", "bfe", "avg")


def devig_first_available(
    rows: pd.DataFrame, kind: str = "close", sources: tuple[str, ...] = SHARP_SOURCES
) -> pd.DataFrame:
    """Per row, de-vigged probabilities from the first source in `sources` whose three prices
    (`{kind}_{src}_h/d/a`, kind = "close" or "odds") all exist; all-NaN if none has them.
    Sources whose columns are absent from `rows` are skipped."""
    out = pd.DataFrame(np.nan, index=rows.index, columns=["p_h", "p_d", "p_a"])
    todo = pd.Series(True, index=rows.index)
    for src in sources:
        cols = [f"{kind}_{src}_{o}" for o in ("h", "d", "a")]
        if not all(c in rows.columns for c in cols):
            continue
        p = devig(rows[cols[0]], rows[cols[1]], rows[cols[2]])
        take = todo & p.notna().all(axis=1)
        out.loc[take] = p.loc[take]
        todo &= ~take
    return out


def overround(odds_h: ArrayLike, odds_d: ArrayLike, odds_a: ArrayLike) -> pd.Series:
    """Bookmaker margin: sum(1/odds) - 1 (e.g. 0.05 for a 105% book); NaN if any price missing."""
    total = _inverse(odds_h) + _inverse(odds_d) + _inverse(odds_a)
    return pd.Series(total - 1.0, index=_index_of(odds_h, odds_d, odds_a), name="overround")

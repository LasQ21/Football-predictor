import numpy as np
import pytest
from scipy.stats import poisson

from football_predictor.model.markets import devig_two_way, market_probs


def _indep(lam: float, mu: float, n: int = 15) -> np.ndarray:
    g = np.arange(n)
    return np.outer(poisson.pmf(g, lam), poisson.pmf(g, mu))


def test_totals_and_btts_match_poisson():
    lam, mu = 1.6, 1.1
    m = market_probs(_indep(lam, mu))
    # total goals of independent Poissons is Poisson(lam + mu)
    assert m["totals"]["2.5"]["over"] == pytest.approx(1 - poisson.cdf(2, lam + mu), abs=1e-4)
    assert m["totals"]["0.5"]["under"] == pytest.approx(np.exp(-(lam + mu)), abs=1e-4)
    p_btts = (1 - np.exp(-lam)) * (1 - np.exp(-mu))
    assert m["btts"]["yes"] == pytest.approx(p_btts, abs=1e-4)
    assert m["btts"]["yes"] + m["btts"]["no"] == pytest.approx(1.0, abs=1e-4)
    assert m["clean_sheet"]["home"] == pytest.approx(np.exp(-mu), abs=1e-4)
    assert m["team_totals"]["home"]["1.5"] == pytest.approx(1 - poisson.cdf(1, lam), abs=1e-4)


def test_handicap_and_margin_are_consistent():
    m = market_probs(_indep(1.4, 1.2))
    by_line = {h["line"]: h for h in m["handicap"]}
    mg = m["margin"]
    # -0.5 = home win, +0.5 = home or draw, 0 = draw no bet (push on a draw)
    assert by_line[-0.5]["win"] == pytest.approx(mg["home_1"] + mg["home_2plus"], abs=2e-4)
    assert by_line[0.5]["win"] == pytest.approx(m["double_chance"]["1x"], abs=2e-4)
    assert by_line[0.0]["push"] == pytest.approx(mg["draw"], abs=1e-4)
    assert by_line[-1.0]["push"] == pytest.approx(mg["home_1"], abs=1e-4)
    assert by_line[-1.5]["win"] == pytest.approx(mg["home_2plus"], abs=1e-4)
    for h in m["handicap"]:
        assert h["win"] + h["push"] + h["lose"] == pytest.approx(1.0, abs=3e-4)
    assert sum(mg.values()) == pytest.approx(1.0, abs=3e-4)


def test_matrix_is_normalised_and_checked():
    m = market_probs(_indep(1.0, 1.0, n=4) * 3)  # truncated and scaled: renormalised
    assert m["btts"]["yes"] + m["btts"]["no"] == pytest.approx(1.0)
    with pytest.raises(ValueError):
        market_probs(np.zeros((3, 3)))
    with pytest.raises(ValueError):
        market_probs(np.ones((2, 3)))


def test_devig_two_way():
    over, under = devig_two_way(1.9, 1.9)
    assert over == pytest.approx(0.5) and under == pytest.approx(0.5)
    o, u = devig_two_way(1.5, 2.6)
    assert o + u == pytest.approx(1.0) and o > u
    assert devig_two_way(float("nan"), 2.0) is None
    assert devig_two_way(1.0, 2.0) is None
    assert devig_two_way(None, 2.0) is None

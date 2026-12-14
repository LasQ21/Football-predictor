"""Tests for the probability models: correctness on synthetic data and absence of lookahead."""

from __future__ import annotations

import time

import numpy as np
import pandas as pd
import pytest

from football_predictor.model.dixon_coles import DixonColes
from football_predictor.model.elo import elo_probabilities, goal_diff_multiplier
from football_predictor.model.evaluate import brier, calibration_table, log_loss
from football_predictor.model.market import devig, overround
from football_predictor.model.walk_forward import blend, dixon_coles_walk_forward
from tests.synthetic import make_league

COLS = ["p_h", "p_d", "p_a"]


@pytest.fixture(scope="module")
def league():
    return make_league()


@pytest.fixture(scope="module")
def walk_forward(league):
    matches, _ = league
    return dixon_coles_walk_forward(matches, 365, 10, 7, 380)


def base_rate(matches: pd.DataFrame, idx: pd.Index) -> pd.DataFrame:
    """Constant predictor using the evaluated rows' own outcome shares (an in-sample bar)."""
    share = matches.loc[idx, "result"].value_counts(normalize=True)
    return pd.DataFrame({c: share[o] for c, o in zip(COLS, "HDA", strict=True)}, index=idx)


def perturb_from(matches: pd.DataFrame, date: pd.Timestamp) -> pd.DataFrame:
    """Swap home/away goals (and results) of every match on or after `date`."""
    m = matches.copy()
    sel = m["date"] >= date
    m.loc[sel, ["home_goals", "away_goals"]] = m.loc[sel, ["away_goals", "home_goals"]].to_numpy()
    m.loc[sel, "result"] = m.loc[sel, "result"].map({"H": "A", "A": "H", "D": "D"})
    return m


# --------------------------------------------------------------------------- market / evaluate
def test_devig_sums_to_one_and_keeps_nan_rows():
    oh = pd.Series([2.0, 1.5, np.nan, 3.0], index=[10, 11, 12, 13])
    od = pd.Series([3.4, 4.0, 3.0, 1.0])  # 1.0 is an invalid price -> NaN row
    oa = pd.Series([3.8, 6.5, 2.5, 2.4])
    p = devig(oh, od.to_numpy(), oa.to_numpy())
    assert list(p.index) == [10, 11, 12, 13]
    np.testing.assert_allclose(p.iloc[:2].sum(axis=1), 1.0)
    assert p.iloc[2:].isna().all().all()
    raw = 1 / np.array([2.0, 3.4, 3.8])
    np.testing.assert_allclose(p.iloc[0], raw / raw.sum())
    assert overround(oh, od.to_numpy(), oa.to_numpy()).iloc[0] == pytest.approx(raw.sum() - 1)


def test_scores_known_values_and_nan_exclusion():
    probs = pd.DataFrame(
        {"p_h": [0.5, 1.0, np.nan], "p_d": [0.3, 0.0, 0.3], "p_a": [0.2, 0.0, 0.4]}
    )
    result = pd.Series(["H", "A", "D"])
    assert log_loss(probs, result) == pytest.approx((-np.log(0.5) - np.log(1e-15)) / 2)
    assert brier(probs.iloc[:1], result) == pytest.approx(0.25 + 0.09 + 0.04)
    table = calibration_table(probs, result, bins=10)
    assert table["n"].sum() == 6  # 2 valid rows x 3 outcomes


# --------------------------------------------------------------------------- Elo
def test_goal_diff_multiplier():
    assert [goal_diff_multiplier(g) for g in (0, 1, -2, 3)] == [1.0, 1.0, 1.5, 1.75]


def test_elo_output_shape_and_beats_base_rate(league):
    matches, _ = league
    el = elo_probabilities(matches, k=20, home_adv=60)
    assert list(el.columns) == COLS + ["elo_home", "elo_away"]
    assert el.index.equals(matches.index)
    np.testing.assert_allclose(el[COLS].sum(axis=1), 1.0)
    assert (el[COLS] > 0).all().all()
    late = matches.index[matches["season"] != "2021"]
    assert log_loss(el.loc[late], matches["result"]) < log_loss(
        base_rate(matches, late), matches["result"]
    )


def test_elo_no_lookahead(league):
    matches, _ = league
    d = matches["date"].iloc[len(matches) // 2]
    before = elo_probabilities(matches)
    after = elo_probabilities(perturb_from(matches, d))
    upto = matches["date"] <= d  # incl. the other matches of the same date
    pd.testing.assert_frame_equal(before[upto], after[upto])
    assert not np.allclose(before[~upto].to_numpy(), after[~upto].to_numpy())


def test_elo_same_date_matches_do_not_see_each_other():
    rows = [
        ("2020-08-01", "A", "B", 3, 0),
        ("2020-08-01", "C", "A", 0, 0),  # same day: A's rating must still be 1500
        ("2020-08-08", "C", "A", 0, 0),  # next week: A's win is now visible
    ]
    m = pd.DataFrame(rows, columns=["date", "home", "away", "home_goals", "away_goals"])
    m["date"] = pd.to_datetime(m["date"])
    m["league"], m["season"] = "E0", "2021"
    el = elo_probabilities(m, k=20, home_adv=60)
    assert el.loc[1, "elo_away"] == 1500.0
    assert el.loc[2, "elo_away"] > 1500.0


def test_elo_promoted_team_enters_at_bottom_three_mean():
    rows = []
    teams = ["A", "B", "C", "D"]
    day = pd.Timestamp("2020-08-01")
    for i, h in enumerate(teams):  # season 1: earlier teams beat later ones
        for a in teams[i + 1 :]:
            rows.append((day, "2021", h, a, 2, 0))
            day += pd.Timedelta(days=7)
    # Season 2: D relegated, E promoted; both matches on the opening day.
    opening = pd.Timestamp("2021-08-01")
    rows += [(opening, "2122", "A", "E", 1, 1), (opening, "2122", "B", "C", 1, 1)]
    m = pd.DataFrame(rows, columns=["date", "season", "home", "away", "home_goals", "away_goals"])
    m["league"] = "E0"
    el = elo_probabilities(m)
    end = {"A": el.iloc[-2]["elo_home"], "B": el.iloc[-1]["elo_home"], "C": el.iloc[-1]["elo_away"]}
    end["D"] = 4 * 1500.0 - sum(end.values())  # updates are zero-sum
    expected = np.mean(sorted(end.values())[:3])
    assert el.iloc[-2]["elo_away"] == pytest.approx(expected)
    assert end["D"] < expected < 1500.0


# --------------------------------------------------------------------------- Dixon-Coles
def test_dixon_coles_recovers_home_advantage_and_is_fast(league):
    matches, _ = league
    as_of = matches["date"].max() + pd.Timedelta(days=1)
    model = DixonColes(half_life_days=10_000, max_goals=10)
    t0 = time.perf_counter()
    model.fit(matches, as_of)
    elapsed = time.perf_counter() - t0
    assert len(matches) == 1140
    assert elapsed < 1.5
    assert model.home == pytest.approx(0.25, abs=0.07)
    assert model.mu == pytest.approx(0.2, abs=0.07)
    assert sum(model.attack.values()) == pytest.approx(0.0, abs=1e-9)
    assert sum(model.defence.values()) == pytest.approx(0.0, abs=1e-9)
    # Warm start converges to the same optimum.
    cold = dict(model.attack)
    model.fit(matches, as_of)
    assert max(abs(cold[t] - model.attack[t]) for t in cold) < 1e-4


def test_dixon_coles_predict_matrix_and_unknown_team(league):
    matches, _ = league
    model = DixonColes(365, 10).fit(matches, matches["date"].max())
    mat = model.score_matrix("Team00", "Team01")
    assert mat.shape == (11, 11)
    assert mat.sum() == pytest.approx(1.0)
    rows = pd.DataFrame({"home": ["Team00", "Newcomer"], "away": ["Team01", "Team00"]})
    p = model.predict(rows)
    np.testing.assert_allclose(p.sum(axis=1), 1.0)
    assert p.loc[0, "p_h"] == pytest.approx(np.tril(mat, -1).sum())
    xg = model.expected_goals(rows)
    assert (xg > 0).all().all()
    # The newcomer is treated as one of the weakest teams, i.e. below league average.
    assert model.weak_attack - model.weak_defence < 0


def test_walk_forward_close_to_truth_and_beats_base_rate(league, walk_forward):
    matches, truth = league
    s3 = matches.index[matches["season"] == "2223"]
    assert s3.isin(walk_forward.index).all()
    assert not walk_forward.index.isin(matches.index[matches["season"] == "2021"]).any()
    ll_dc = log_loss(walk_forward.loc[s3], matches["result"])
    ll_truth = log_loss(truth.loc[s3], matches["result"])
    ll_base = log_loss(base_rate(matches, s3), matches["result"])
    assert ll_dc - ll_truth < 0.03
    assert ll_dc < ll_base - 0.03


def test_walk_forward_no_lookahead(league, walk_forward):
    matches, _ = league
    s3_dates = matches.loc[matches["season"] == "2223", "date"].unique()
    d = s3_dates[len(s3_dates) // 2]
    perturbed = dixon_coles_walk_forward(perturb_from(matches, d), 365, 10, 7, 380)
    upto = walk_forward.index[matches.loc[walk_forward.index, "date"] <= d]
    pd.testing.assert_frame_equal(walk_forward.loc[upto], perturbed.loc[upto])


def test_walk_forward_leagues_are_independent(league, walk_forward):
    matches, _ = league
    other, _ = make_league(seed=1, league="SP1")  # same team names, different league
    both = pd.concat([matches, other], ignore_index=True).sort_values(["date", "home"])
    wf = dixon_coles_walk_forward(both, 365, 10, 7, 380)
    e0 = wf.loc[both.loc[wf.index, "league"] == "E0"]
    np.testing.assert_allclose(e0.to_numpy(), walk_forward.loc[e0.index].to_numpy())


def test_blend_averages_common_rows():
    a = pd.DataFrame({"p_h": [0.5, 0.2], "p_d": [0.3, 0.3], "p_a": [0.2, 0.5]}, index=[1, 2])
    b = pd.DataFrame({"p_h": [0.3, 0.6], "p_d": [0.3, 0.2], "p_a": [0.4, 0.2]}, index=[2, 3])
    out = blend(a, b)
    assert list(out.index) == [2]
    np.testing.assert_allclose(out.loc[2].to_numpy(), [0.25, 0.3, 0.45])


# --------------------------------------------------------------------------- DC prior
def test_dixon_coles_gradient_matches_finite_differences():
    """Analytic gradient of the penalised objective (ridge + per-team promoted prior) against
    central finite differences, at random parameters with rho != 0 so every DC cell counts."""
    from football_predictor.model.dixon_coles import _make_objective

    rng = np.random.default_rng(1)
    n, m = 6, 200
    hi = rng.integers(0, n, m)
    ai = (hi + rng.integers(1, n, m)) % n  # never a team against itself
    x = rng.poisson(1.4, m).astype(float)
    y = rng.poisson(1.1, m).astype(float)
    x[:20], y[:20] = rng.integers(0, 2, 20), rng.integers(0, 2, 20)  # plenty of 0/1 scores
    w = rng.uniform(0.2, 1.0, m)
    kappa = rng.uniform(0.0, 15.0, n)
    f = _make_objective(hi, ai, x, y, w, n, 1.3, kappa=kappa, prior=(-0.15, 0.1))
    for _ in range(3):
        theta = np.concatenate(
            [[0.1, 0.25, rng.uniform(-0.15, 0.15)], rng.normal(0, 0.3, 2 * (n - 1))]
        )
        _, g = f(theta)
        h = 1e-6
        num = np.array(
            [(f(theta + h * e)[0] - f(theta - h * e)[0]) / (2 * h) for e in np.eye(theta.size)]
        )
        np.testing.assert_allclose(g, num, rtol=1e-5, atol=1e-8)


def _with_promoted(matches: pd.DataFrame, n_weeks: int) -> pd.DataFrame:
    """Last season: Team19 is replaced by a promoted 'Newbie' that wins every match 2-1 (a top
    side's results), keeping only the first `n_weeks` weeks of that season."""
    m = matches.copy()
    last = m["season"] == m["season"].iloc[-1]
    m.loc[last, ["home", "away"]] = m.loc[last, ["home", "away"]].replace("Team19", "Newbie")
    new = last & ((m["home"] == "Newbie") | (m["away"] == "Newbie"))
    m.loc[new & (m["home"] == "Newbie"), ["home_goals", "away_goals"]] = [2, 1]
    m.loc[new & (m["away"] == "Newbie"), ["home_goals", "away_goals"]] = [1, 2]
    start = m.loc[last, "date"].min()
    return m[~last | (m["date"] < start + pd.Timedelta(weeks=n_weeks))]


def test_dixon_coles_promoted_team_shrinks_toward_weak_prior(league):
    matches, _ = league
    m = _with_promoted(matches, n_weeks=10)
    as_of = m["date"].max() + pd.Timedelta(days=1)
    plain = DixonColes(365, 10, prior_weight=0.0).fit(m, as_of)
    model = DixonColes(365, 10).fit(m, as_of)
    assert 3 < model.n_matches["Newbie"] < 8
    assert sum(model.attack.values()) == pytest.approx(0.0, abs=1e-9)
    assert sum(model.defence.values()) == pytest.approx(0.0, abs=1e-9)

    def net(mod, t):
        return mod.attack[t] - mod.defence[t]

    prior = model.weak_attack - model.weak_defence
    assert prior < 0  # the weakest established teams are below average
    # A handful of 2-1 wins: without the prior the newcomer looks like a top side; with it,
    # it is pulled more than halfway back to the promoted-team prior.
    assert net(plain, "Newbie") > 0.3
    assert abs(net(model, "Newbie") - prior) < 0.5 * abs(net(plain, "Newbie") - prior)
    # A team never seen gets the prior itself.
    rows = pd.DataFrame({"home": ["Unseen"], "away": ["Team00"]})
    np.testing.assert_allclose(
        model.expected_goals(rows)["lam_home"],
        np.exp(model.mu + model.home + model.weak_attack + model.defence["Team00"]),
    )
    # Established teams hardly move.
    assert abs(net(model, "Team00") - net(plain, "Team00")) < 0.05


def test_dixon_coles_prior_fades_with_matches(league):
    matches, _ = league
    short = _with_promoted(matches, n_weeks=10)
    full = _with_promoted(matches, n_weeks=60)
    shrink = []
    for m in (short, full):
        as_of = m["date"].max() + pd.Timedelta(days=1)
        a = DixonColes(365, 10, prior_weight=0.0).fit(m, as_of)
        b = DixonColes(365, 10).fit(m, as_of)
        prior = b.weak_attack - b.weak_defence
        raw = a.attack["Newbie"] - a.defence["Newbie"]
        shrunk = b.attack["Newbie"] - b.defence["Newbie"]
        shrink.append((raw - shrunk) / (raw - prior))  # share of the way pulled to the prior
    assert shrink[0] > 0.5  # ~6 weighted matches: the prior still dominates
    assert 0 <= shrink[1] < 0.1  # a full season (~31 weighted matches): the data does

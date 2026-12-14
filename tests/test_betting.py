"""Staking, backtest engine, gate and report. The "model" is the synthetic truth, so these
tests do not depend on the model modules."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from football_predictor.backtest.engine import flat_stake_bets, run_backtest
from football_predictor.backtest.gate import check_gate
from football_predictor.backtest.report import write_report
from football_predictor.betting.staking import edge, kelly_stake, pick_bet, suspicious
from football_predictor.config import BettingConfig, GateConfig, Settings
from tests.synthetic import make_league

CFG = BettingConfig()  # defaults mirror settings.yaml: min_edge 5%, 1/4 Kelly, cap 3%


# --- staking -------------------------------------------------------------------------------


def test_edge():
    assert edge(0.5, 2.2) == pytest.approx(0.1)
    assert edge(0.5, 2.0) == pytest.approx(0.0)


def test_kelly_math_uncapped():
    cfg = BettingConfig(max_stake_pct=1.0, min_stake=0)
    # full Kelly (0.55*2-1)/(2-1) = 0.10, quarter = 0.025 -> 25 UAH of 1000
    assert kelly_stake(0.55, 2.0, 1000, cfg) == 25.0
    # floored to whole UAH: 0.025 * 1010 = 25.25 -> 25
    assert kelly_stake(0.55, 2.0, 1010, cfg) == 25.0


def test_kelly_capped_at_max_stake_pct():
    # full Kelly (0.6*2-1)/1 = 0.2, quarter = 0.05 > 3% cap
    assert kelly_stake(0.6, 2.0, 1000, CFG) == 30.0


@pytest.mark.parametrize(
    ("p", "odds", "bankroll"),
    [
        (0.52, 2.0, 1000),  # edge 4% < min_edge 5%
        (0.30, 5.5, 1000),  # odds above max_odds
        (0.55, math.nan, 1000),  # no price
        (math.nan, 2.0, 1000),  # no probability
        (0.55, 2.0, 300),  # 0.025*300 = 7.5 < min_stake 10
        (0.55, 2.0, 0),  # broke
    ],
)
def test_kelly_filters_return_zero(p, odds, bankroll):
    assert kelly_stake(p, odds, bankroll, CFG) == 0.0


def test_pick_bet_one_outcome_largest_edge():
    p = {"p_h": 0.50, "p_d": 0.30, "p_a": 0.20}
    odds = {"h": 2.2, "d": 3.8, "a": 4.0}  # edges: 0.10, 0.14, -0.20
    pick = pick_bet(p, odds, CFG)
    assert pick is not None and pick.outcome == "d"
    assert pick.edge == pytest.approx(0.14)


def test_pick_bet_none_when_nothing_passes():
    p = {"p_h": 0.50, "p_d": 0.30, "p_a": 0.20}
    assert pick_bet(p, {"h": 1.9, "d": 3.2, "a": 4.5}, CFG) is None
    # a big edge on a long shot is filtered by max_odds
    assert (
        pick_bet({"p_h": 0.4, "p_d": 0.3, "p_a": 0.3}, {"h": 2.0, "d": 3.0, "a": 6.0}, CFG) is None
    )


def test_max_edge_is_a_model_error_not_a_bet():
    assert kelly_stake(0.6, 2.2, 1000, CFG) == 0.0  # edge +32% > max_edge 25%
    assert suspicious(0.6, 2.2, CFG) and not suspicious(0.5, 2.2, CFG)
    assert not suspicious(0.3, 6.0, CFG)  # above max_odds: not bettable, not "suspicious"
    # The draw alone would be a fine bet (+11%), but the home "edge" of +126% (the real
    # Hull v Tottenham case) says the model is wrong about this match: no bet at all.
    p = {"p_h": 0.50, "p_d": 0.30, "p_a": 0.20}
    assert pick_bet(p, {"h": 4.51, "d": 3.69, "a": 1.74}, CFG) is None
    assert pick_bet(p, {"h": 1.9, "d": 3.69, "a": 1.74}, CFG).outcome == "d"
    loose = BettingConfig(max_edge=2.0)
    assert pick_bet(p, {"h": 4.51, "d": 3.69, "a": 1.74}, loose).outcome == "h"


# --- engine on the synthetic league ---------------------------------------------------------


@pytest.fixture(scope="module")
def edged_league():
    return make_league(noise=0.15, margin=0.04, seed=0)


def test_one_bet_per_match(edged_league):
    matches, truth = edged_league
    bets = run_backtest(matches, truth, CFG).bets
    assert len(bets) > 0
    assert bets["match_id"].is_unique


def test_weekly_cap(edged_league):
    matches, truth = edged_league
    cfg = BettingConfig(max_bets_per_round=2)
    bets = run_backtest(matches, truth, cfg).bets
    iso = bets["date"].dt.isocalendar()
    assert bets.groupby([iso["year"], iso["week"]]).size().max() <= 2


def test_causality_future_results_do_not_change_stakes(edged_league):
    matches, truth = edged_league
    base = run_backtest(matches, truth, CFG).bets
    cut = base["date"].iloc[len(base) // 2]  # a date with at least one bet

    flipped = matches.copy()
    later = flipped["date"] >= cut
    flipped.loc[later, "result"] = flipped.loc[later, "result"].map({"H": "A", "D": "H", "A": "D"})
    alt = run_backtest(flipped, truth, CFG).bets

    cols = ["match_id", "outcome", "stake"]
    on_or_before = base[base["date"] <= cut][cols].reset_index(drop=True)
    alt_on_or_before = alt[alt["date"] <= cut][cols].reset_index(drop=True)
    # bets placed on the cut date and before are identical; results on `cut` changed the pnl,
    # but not which bets were placed nor their size
    pd.testing.assert_frame_equal(on_or_before, alt_on_or_before)


def test_causality_later_dates_of_week_do_not_change_selection(edged_league):
    matches, truth = edged_league
    base = run_backtest(matches, truth, CFG).bets
    first_date = base["date"].iloc[0]
    # drop everything after the first bet date: earlier bets must not change
    keep = matches["date"] <= first_date
    short = run_backtest(matches[keep], truth[keep], CFG).bets
    pd.testing.assert_frame_equal(
        short.reset_index(drop=True), base[base["date"] <= first_date].reset_index(drop=True)
    )


def test_truth_as_model_beats_noisy_market():
    seasons = tuple(f"{y:02d}{y + 1:02d}" for y in range(10, 18))
    matches, truth = make_league(noise=0.15, margin=0.04, seed=0, seasons=seasons)
    cfg = BettingConfig(max_bets_per_round=10, drawdown_kill=1.0)  # isolate the edge
    res = run_backtest(matches, truth, cfg)
    s = res.summary
    assert s["n_bets"] > 500
    assert s["roi"] > 0.05
    assert s["roi_ci90"][0] > 0
    assert s["mean_clv"] > 0.05 and 0.5 < s["share_clv_positive"] <= 1
    assert s["profit"] == pytest.approx(res.bets["pnl"].sum())
    assert s["final_bankroll"] == pytest.approx(cfg.initial_bankroll + s["profit"])
    assert s["final_bankroll"] == pytest.approx(res.equity.iloc[-1])
    assert set(s["by_season"].index) == set(seasons)
    assert s["by_season"]["n_bets"].sum() == s["n_bets"]


def test_flat_stake_evaluation(edged_league):
    matches, truth = edged_league
    res = run_backtest(matches, truth, CFG)
    flat, f = res.flat_bets, res.summary["flat"]
    pd.testing.assert_frame_equal(flat, flat_stake_bets(matches, truth, CFG))
    assert f["n_bets"] == len(flat) >= res.summary["n_bets"]
    assert flat["match_id"].is_unique
    # 1 unit per pick: pnl is odds - 1 or -1, ROI = mean pnl.
    won = flat["outcome"] == flat["result"]
    np.testing.assert_allclose(flat["pnl"], np.where(won, flat["odds"] - 1, -1.0))
    assert f["roi"] == pytest.approx(flat["pnl"].mean())
    assert f["roi_ci90"][0] <= f["roi"] <= f["roi_ci90"][1]
    assert f["mean_clv"] == pytest.approx(flat["clv"].mean())
    assert f["by_season"]["n_bets"].sum() == f["n_bets"]
    assert f["by_season"]["profit"].sum() == pytest.approx(f["profit"])
    iso = flat["date"].dt.isocalendar()
    assert flat.groupby([iso["year"], iso["week"]]).size().max() <= CFG.max_bets_per_round


def test_bankroll_below_min_stake_is_reported_not_silent(edged_league):
    matches, truth = edged_league
    cfg = BettingConfig(initial_bankroll=300)  # 3% of 300 = 9 < min_stake 10: nothing fits
    s = run_backtest(matches, truth, cfg).summary
    assert s["n_bets"] == 0
    # skipped picks do not use up the weekly cap, so there are at least as many as flat picks
    assert s["min_stake_skipped"] >= s["flat"]["n_bets"] > 0
    first = run_backtest(matches, truth, CFG).flat_bets["date"].min()
    assert s["min_stake_since"] == f"{first:%Y-%m-%d}"
    assert s["min_stake_seasons"] == list(dict.fromkeys(matches["season"]))
    healthy = run_backtest(matches, truth, CFG).summary
    assert healthy["min_stake_skipped"] == 0 and healthy["min_stake_since"] is None


def test_no_free_money_against_efficient_market():
    matches, truth = make_league(noise=0.0, margin=0.06, seed=0)
    s = run_backtest(matches, truth, CFG).summary
    assert s["n_bets"] == 0
    assert math.isnan(s["roi"]) and s["final_bankroll"] == CFG.initial_bankroll


def test_clv_falls_back_to_avg_close_then_nan(edged_league):
    matches, truth = edged_league
    m = matches.copy()
    m[["close_pin_h", "close_pin_d", "close_pin_a"]] = np.nan
    bets = run_backtest(m, truth, CFG).bets
    assert bets["clv"].notna().all()  # avg close used
    m[["close_avg_h", "close_avg_d", "close_avg_a"]] = np.nan
    bets = run_backtest(m, truth, CFG).bets
    assert bets["clv"].isna().all()
    assert math.isnan(run_backtest(m, truth, CFG).summary["mean_clv"])


# --- drawdown kill --------------------------------------------------------------------------


def _hand_league(results_by_season: dict[str, list[str]]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """One match a week, the model always likes the home side at even odds."""
    rows = []
    for s_idx, (season, results) in enumerate(results_by_season.items()):
        start = pd.Timestamp(2020 + s_idx, 8, 3)  # a Monday
        for i, res in enumerate(results):
            date = start + pd.Timedelta(weeks=i)
            row = {
                "match_id": f"X-{season}-{i}",
                "league": "X",
                "season": season,
                "date": date,
                "home": f"H{i}",
                "away": f"A{i}",
                "home_goals": 1 if res == "H" else 0,
                "away_goals": 1 if res == "A" else 0,
                "result": res,
            }
            for src in ("avg", "max", "b365", "pin"):
                for o, odd in zip("hda", (2.0, 3.5, 4.0), strict=True):
                    row[f"odds_{src}_{o}"] = odd
                    row[f"close_{src}_{o}"] = odd
            rows.append(row)
    matches = pd.DataFrame(rows)
    probs = pd.DataFrame({"p_h": 0.6, "p_d": 0.2, "p_a": 0.2}, index=matches.index)
    return matches, probs


def test_drawdown_kill_stops_then_resumes_next_season():
    cfg = BettingConfig(drawdown_kill=0.25, max_stake_pct=0.05, kelly_fraction=1.0)
    matches, probs = _hand_league({"2021": ["A"] * 20, "2122": ["H"] * 5})
    res = run_backtest(matches, probs, cfg)
    bets, s = res.bets, res.summary
    line = 0.75 * cfg.initial_bankroll

    first = bets[bets["season"] == "2021"]
    # 5% of bankroll lost each week (floored stakes): 1000, 950, 903, 858, 816, 776, 738 -> off
    assert len(first) == 6
    assert (first["bankroll_after"].iloc[:-1] > line).all()
    assert first["bankroll_after"].iloc[-1] <= line
    assert s["killed_seasons"] == ["2021"]
    # equity is flat for the rest of the killed season
    start2 = matches.loc[matches["season"] == "2122", "date"].min()
    eq = res.equity
    off = eq[(eq.index > first["date"].iloc[-1]) & (eq.index < start2)]
    assert len(off) == 14 and off.nunique() == 1
    # betting resumes on the first date of the next season (wins keep it above the line)
    second = bets[bets["season"] == "2122"]
    assert len(second) == 5
    assert second["date"].iloc[0] == start2
    assert s["max_drawdown"] == pytest.approx(1 - 738 / 1000)


def test_drawdown_kill_resets_line_on_resume_but_not_max_drawdown():
    """After a kill the next season starts with a fresh kill line; max_drawdown stays global."""
    cfg = BettingConfig(drawdown_kill=0.25, max_stake_pct=0.05, kelly_fraction=1.0)
    matches, probs = _hand_league({"2021": ["A"] * 10, "2122": ["A"] * 8, "2223": ["H"] * 2})
    res = run_backtest(matches, probs, cfg)
    bets, s = res.bets, res.summary
    # 2021 off at 738 (6 losses); 2122 starts a new line at 738 and needs to fall to <= 553.5:
    # 738, 702, 667, 634, 603, 573, 545 -> 6 losses before the second kill
    assert s["killed_seasons"] == ["2021", "2122"]
    assert (bets["season"] == "2122").sum() == 6
    assert (bets["season"] == "2223").sum() == 2
    assert s["max_drawdown"] == pytest.approx(1 - 545 / 1000)  # global curve, peak 1000


# --- gate and report ------------------------------------------------------------------------


def test_gate_pass_and_fail_lines():
    good = {"n_bets": 412, "roi": 0.031, "mean_clv": 0.012, "max_drawdown": 0.25}
    ok, reasons = check_gate(good, GateConfig())
    assert ok and len(reasons) == 4
    assert reasons[0] == "✅ Ставок: 412 (потрібно ≥ 300)"
    assert all(r.startswith("✅") for r in reasons)

    bad = {"n_bets": 120, "roi": -0.02, "mean_clv": math.nan, "max_drawdown": 0.55}
    ok, reasons = check_gate(bad, GateConfig())
    assert not ok
    assert all(r.startswith("❌") for r in reasons)
    assert "н/д" in reasons[2]


def test_gate_single_failure_fails():
    good = {"n_bets": 412, "roi": 0.031, "mean_clv": 0.012, "max_drawdown": 0.41}
    ok, reasons = check_gate(good, GateConfig())
    assert not ok and [r[0] for r in reasons] == ["✅", "✅", "✅", "❌"]


def test_write_report(tmp_path, edged_league):
    matches, truth = edged_league
    res = run_backtest(matches, truth, CFG)
    ok, reasons = check_gate(res.summary, GateConfig())
    metrics = {
        "Модель": {"log_loss": 0.97, "brier": 0.58},
        "Ринок (Pinnacle)": {"log_loss": 0.98, "brier": 0.59},
        "Базова частота": {"log_loss": 1.07, "brier": 0.65},
    }
    md = write_report(res, ok, reasons, metrics, Settings(), tmp_path)
    text = md.read_text(encoding="utf-8")
    assert md.exists() and md.with_suffix(".png").stat().st_size > 1000
    for needle in (
        "Вердикт",
        "log_loss",
        "Базова частота",
        "По сезонах",
        "2122",
        "найгірших",
        "kelly_fraction",
        "max_edge",
        "На фіксованих ставках",
        "Фікс.: ROI",
        reasons[0],
    ):
        assert needle in text
    assert "Банк замалий" not in text
    starved = run_backtest(matches, truth, BettingConfig(initial_bankroll=300))
    md = write_report(starved, False, reasons, metrics, Settings(), tmp_path / "s")
    assert "Банк замалий для мінімальної ставки" in md.read_text(encoding="utf-8")


def test_write_report_without_bets(tmp_path):
    matches, truth = make_league(noise=0.0, margin=0.06, seed=0)
    res = run_backtest(matches, truth, CFG)
    ok, reasons = check_gate(res.summary, GateConfig())
    md = write_report(res, ok, reasons, {}, Settings(), tmp_path)
    assert "НЕ ПРОЙДЕНО" in md.read_text(encoding="utf-8")

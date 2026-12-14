"""End to end on synthetic football-data-style CSVs: parse -> predict -> backtest -> report."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from football_predictor.config import ModelConfig, PathsConfig, Settings
from football_predictor.data.football_data import load_matches
from football_predictor.pipeline import (
    SOURCES,
    NoDataError,
    base_rate_probabilities,
    evaluate_all,
    market_probabilities,
    predict_all,
    run,
)

ROOT = Path(__file__).resolve().parents[1]
N_TEAMS, N_SEASONS = 10, 4  # 90 matches a season: small enough to be fast
MODEL_CFG = ModelConfig(dc_min_train_matches=90, dc_refit_days=14)


def _load_demo_module():
    spec = importlib.util.spec_from_file_location(
        "make_demo_data", ROOT / "scripts" / "make_demo_data.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def settings(tmp_path_factory) -> Settings:
    tmp = tmp_path_factory.mktemp("pipeline")
    _load_demo_module().write_demo_data(tmp / "data", n_seasons=N_SEASONS, n_teams=N_TEAMS, seed=7)
    return Settings(
        paths=PathsConfig(data=tmp / "data", reports=tmp / "reports", logs=tmp / "logs"),
        model=MODEL_CFG,
    )


@pytest.fixture(scope="module")
def matches(settings) -> pd.DataFrame:
    return load_matches(settings)


def test_demo_csvs_parse(matches):
    per_season = N_TEAMS * (N_TEAMS - 1)
    assert len(matches) == N_SEASONS * per_season
    assert matches["season"].nunique() == N_SEASONS
    assert matches[["odds_avg_h", "odds_max_h", "odds_b365_h", "odds_pin_h"]].notna().all().all()
    assert (matches["odds_max_h"] >= matches["odds_avg_h"]).all()
    # The first season mimics pre-2019 files: no closing odds at all.
    first = matches["season"] == matches["season"].min()
    assert matches.loc[first, "close_pin_h"].isna().all()
    assert matches.loc[~first, ["close_pin_h", "close_avg_a"]].notna().all().all()


def test_end_to_end_run(settings):
    result, gate_ok, reasons, metrics, report_path = run(settings)

    assert report_path.exists() and report_path.parent == settings.paths.reports
    assert report_path.with_suffix(".png").exists()
    text = report_path.read_text(encoding="utf-8")
    assert "Вердикт гейту" in text and "market" in text and "base_rate" in text
    assert isinstance(gate_ok, bool) and len(reasons) == 4
    assert result.summary["n_bets"] == len(result.bets)

    assert list(metrics.index) == list(SOURCES)
    assert metrics["n"].nunique() == 1  # every model scored on the same rows
    assert metrics["n"].iloc[0] == metrics.attrs["n_common"] > 0
    assert np.isfinite(metrics[["log_loss", "brier"]].to_numpy()).all()


def test_predict_all_and_common_rows(matches):
    preds = predict_all(matches, MODEL_CFG)
    assert set(preds) == set(SOURCES)
    for name, p in preds.items():
        assert list(p.columns) == ["p_h", "p_d", "p_a"], name
        assert p.index.isin(matches.index).all(), name
        np.testing.assert_allclose(p.sum(axis=1), 1.0, atol=1e-9, err_msg=name)

    assert len(preds["elo"]) == len(matches)
    blend_idx = preds["elo"].index.intersection(preds["dixon_coles"].index)
    assert preds["blend"].index.equals(blend_idx)

    metrics = evaluate_all(matches, preds)
    common = set(matches.index)
    for p in preds.values():
        common &= set(p.index)
    assert (metrics["n"] == len(common)).all()
    # Market has no first season (no closing odds), DC/base rate skip it too.
    assert len(common) <= len(matches) - N_TEAMS * (N_TEAMS - 1)


def test_evaluate_all_uses_only_common_rows(matches):
    idx = matches.index
    good = pd.DataFrame({"p_h": 0.45, "p_d": 0.27, "p_a": 0.28}, index=idx)
    partial = good.iloc[: len(idx) // 2].copy()
    with_nan = good.copy()
    with_nan.iloc[:10] = np.nan
    metrics = evaluate_all(matches, {"a": good, "b": partial, "c": with_nan})
    assert (metrics["n"] == len(idx) // 2 - 10).all()
    # Identical probabilities on identical rows -> identical scores.
    assert metrics["log_loss"].nunique() == 1


def test_market_prefers_pinnacle_close(matches):
    m = matches.copy()
    row = m.index[-1]
    m.loc[row, ["close_pin_h", "close_pin_d", "close_pin_a"]] = np.nan
    probs = market_probabilities(m)
    inv = 1.0 / m.loc[row, ["close_avg_h", "close_avg_d", "close_avg_a"]].to_numpy(dtype=float)
    np.testing.assert_allclose(probs.loc[row].to_numpy(), inv / inv.sum())
    other = m.index[-2]
    inv = 1.0 / m.loc[other, ["close_pin_h", "close_pin_d", "close_pin_a"]].to_numpy(dtype=float)
    np.testing.assert_allclose(probs.loc[other].to_numpy(), inv / inv.sum())


def test_base_rate_is_causal(matches):
    br = base_rate_probabilities(matches)
    seasons = matches.groupby("season")["date"].min().sort_values()
    assert not br.index.isin(matches.index[matches["season"] == seasons.index[0]]).any()

    for season, start in seasons.iloc[1:].items():
        rows = matches.index[matches["season"] == season]
        expected = (
            matches.loc[matches["date"] < start, "result"]
            .value_counts(normalize=True)
            .reindex(["H", "D", "A"], fill_value=0.0)
            .to_numpy()
        )
        np.testing.assert_allclose(br.loc[rows].to_numpy(), np.tile(expected, (len(rows), 1)))

    # Rewriting the results of the last season must not change any base-rate prediction.
    last = matches["season"] == seasons.index[-1]
    tampered = matches.copy()
    tampered.loc[last, "result"] = "H"
    pd.testing.assert_frame_equal(base_rate_probabilities(tampered), br)


def test_run_without_data_raises(tmp_path):
    settings = Settings(
        paths=PathsConfig(data=tmp_path / "data", reports=tmp_path / "r", logs=tmp_path / "l")
    )
    with pytest.raises(NoDataError):
        run(settings)

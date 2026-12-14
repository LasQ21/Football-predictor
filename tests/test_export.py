"""Mini App exporter: state.json format, picks, teams merge, paper ledger, fixture times.

Everything runs offline on the synthetic league of scripts/make_demo_data.py."""

from __future__ import annotations

import importlib.util
import json
import math
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
import yaml

from football_predictor import export
from football_predictor.betting.staking import kelly_stake, passes_filters
from football_predictor.config import BettingConfig, ModelConfig, PathsConfig, Settings
from football_predictor.data.fixtures import (
    download_fixtures,
    fixtures_path,
    iso_utc,
    kyiv_date,
    kyiv_time,
    load_fixtures,
    parse_fixtures,
    synthetic_fixtures,
    uk_to_utc,
)
from football_predictor.data.football_data import load_matches
from football_predictor.export import (
    backtest_block,
    build_state,
    load_teams,
    round_probs,
    select_picks,
    write_state,
)
from football_predictor.paper import Ledger

ROOT = Path(__file__).resolve().parents[1]
N_TEAMS, N_SEASONS = 10, 4
NOW = pd.Timestamp("2026-12-14T08:00:00Z")
MODEL_CFG = ModelConfig(dc_min_train_matches=90, dc_refit_days=14)


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- validator written from webapp/DATA_FORMAT.md -----------------------------------------

ISO_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
OUT = ("h", "d", "a")


def _is_num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _is_int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def validate_state(d: dict, gate_keys: tuple[str, ...] = ()) -> list[str]:
    errs: list[str] = []

    def need(cond: bool, msg: str) -> None:
        if not cond:
            errs.append(msg)

    def num_or_null(x) -> bool:
        return x is None or _is_num(x)

    for key in ("schema_version", "generated_at", "league", "mode", "betting", "bankroll",
                "summary", "teams", "upcoming", "bets"):  # fmt: skip
        need(key in d, f"missing top-level {key}")
    if errs:
        return errs
    need(d["schema_version"] == 1, "schema_version != 1")
    need(isinstance(d["generated_at"], str) and bool(ISO_Z.match(d["generated_at"])),
         "generated_at not ISO UTC Z")  # fmt: skip
    lg = d["league"]
    need(isinstance(lg, dict), "league not an object")
    for k in ("code", "name", "season"):
        need(isinstance(lg.get(k), str), f"league.{k} not str")
    need(bool(re.fullmatch(r"\d{4}", str(lg.get("season")))), "league.season not like 2627")
    need(d["mode"] in ("paper", "backtest"), "mode not paper/backtest")
    if "model_name" in d:
        need(isinstance(d["model_name"], str), "model_name not str")

    b = d["betting"]
    for k in ("initial_bankroll", "min_edge", "max_odds", "kelly_fraction", "max_stake_pct",
              "min_stake"):  # fmt: skip
        need(_is_num(b.get(k)), f"betting.{k} not a number")
    need(num_or_null(b.get("drawdown_kill")), "betting.drawdown_kill not number/null")
    need("bet_odds" in b and "max_bets_per_round" in b, "betting pass-through keys missing")

    br = d["bankroll"]
    for k in ("initial", "current", "peak"):
        need(_is_num(br.get(k)), f"bankroll.{k} not a number")
    hist = br.get("history")
    need(isinstance(hist, list), "bankroll.history not a list")
    if isinstance(hist, list):
        for p in hist:
            need(isinstance(p.get("date"), str) and bool(DAY.match(p["date"])), "history date")
            need(_is_num(p.get("bankroll")), "history bankroll")
        dates = [p.get("date") for p in hist]
        need(dates == sorted(dates), "bankroll.history not sorted by date")

    s = d["summary"]
    for k in ("n_bets", "n_won", "n_lost"):
        need(_is_int(s.get(k)), f"summary.{k} not int")
    for k in ("staked", "profit"):
        need(_is_num(s.get(k)), f"summary.{k} not a number")
    for k in ("roi", "mean_clv", "max_drawdown"):
        need(k in s and num_or_null(s[k]), f"summary.{k} not number/null")
    need(s.get("max_drawdown") is None or s["max_drawdown"] >= 0, "max_drawdown negative")

    if "gate" in d:
        g = d["gate"]
        need(isinstance(g.get("passed"), bool), "gate.passed not bool")
        need(g.get("period") is None or isinstance(g["period"], str), "gate.period")
        checks = g.get("checks") or []
        for c in checks:
            need(isinstance(c.get("key"), str) and isinstance(c.get("label"), str), "check key")
            need(num_or_null(c.get("value")) and _is_num(c.get("threshold")), "check values")
            need(c.get("op") in (">=", ">", "<=", "<"), "check op")
            need(c.get("unit") in ("count", "pct"), "check unit")
            need(isinstance(c.get("ok"), bool), "check ok")
        if gate_keys:
            need(sorted(c["key"] for c in checks) == sorted(gate_keys), "one check per gate key")
        if "flat" in g:
            f = g["flat"]
            need(_is_int(f.get("n_bets")) and f["n_bets"] >= 0, "gate.flat.n_bets")
            need(num_or_null(f.get("roi")) and num_or_null(f.get("mean_clv")), "gate.flat values")
            ci = f.get("roi_ci90")
            need(isinstance(ci, list) and len(ci) == 2 and all(map(num_or_null, ci)), "flat CI")
        if "min_stake_stop" in g:
            ms = g["min_stake_stop"]
            need(isinstance(ms.get("since"), str) and bool(DAY.match(ms["since"])), "stop since")
            need(_is_int(ms.get("skipped")) and ms["skipped"] > 0, "stop skipped")

    teams = d["teams"]
    need(isinstance(teams, dict), "teams not an object")
    for name, t in teams.items():
        need(isinstance(t.get("code"), str) and len(t["code"]) == 3, f"team {name} code")
        need(isinstance(t.get("name_uk"), str) and t["name_uk"], f"team {name} name_uk")
        cols = t.get("colors")
        need(isinstance(cols, list) and len(cols) == 2 and all(HEX.match(c) for c in cols),
             f"team {name} colors")  # fmt: skip
        if t.get("crest_url") is not None:
            need(t["crest_url"].startswith("https://") or not t["crest_url"].startswith("/"),
                 f"team {name} crest_url")  # fmt: skip

    referenced = set()
    need(isinstance(d["upcoming"], list), "upcoming not list")
    for m in d["upcoming"]:
        mid = m.get("match_id", "")
        need(bool(re.match(r"^[A-Z0-9]+-\d{4}-\d{8}-.+-.+$", mid)), f"match_id {mid}")
        need(isinstance(m.get("kickoff"), str) and bool(ISO_Z.match(m["kickoff"])), "kickoff")
        need(isinstance(m.get("home"), str) and isinstance(m.get("away"), str), "home/away")
        referenced |= {m.get("home"), m.get("away")}
        pm = m.get("p_model") or {}
        need(all(_is_num(pm.get(o)) for o in OUT), f"{mid} p_model")
        for opt in ("p_market", "market_odds"):
            if m.get(opt) is not None:
                need(all(_is_num(m[opt].get(o)) for o in OUT), f"{mid} {opt}")
        if m.get("market_odds") is not None:
            need(all(m["market_odds"][o] > 1 for o in OUT), f"{mid} odds <= 1")
        if m.get("exp_goals") is not None:
            need(_is_num(m["exp_goals"].get("home")) and _is_num(m["exp_goals"].get("away")),
                 f"{mid} exp_goals")  # fmt: skip
        if m.get("score_grid") is not None:
            g = m["score_grid"]
            need(len(g) == 6 and all(len(r) == 6 for r in g), f"{mid} grid not 6x6")
            need(all(_is_num(c) and 0 <= c <= 1 for r in g for c in r), f"{mid} grid cells")
        mk = m.get("markets")
        if mk is not None:
            for line, v in mk.get("totals", {}).items():
                need(_is_num(v.get("over")) and _is_num(v.get("under")), f"{mid} totals {line}")
            need(_is_num(mk["btts"]["yes"]) and _is_num(mk["btts"]["no"]), f"{mid} btts")
            need(all(_is_num(mk["double_chance"].get(k)) for k in ("1x", "12", "x2")),
                 f"{mid} double chance")  # fmt: skip
            for h in mk["handicap"]:
                need(all(_is_num(h.get(k)) for k in ("line", "win", "push", "lose")),
                     f"{mid} handicap")  # fmt: skip
        mt = m.get("market_totals")
        if mt is not None:
            need(all(_is_num(mt.get(k)) for k in ("line", "over", "under")), f"{mid} mkt totals")
            need(mt["odds_over"] > 1 and mt["odds_under"] > 1, f"{mid} totals odds <= 1")
        pk = m.get("pick")
        need("pick" not in m or pk is None or isinstance(pk, dict), f"{mid} pick type")
        if pk:
            need(pk.get("outcome") in OUT, f"{mid} pick outcome")
            need(all(_is_num(pk.get(k)) for k in ("odds", "edge", "stake")), f"{mid} pick nums")

    need(isinstance(d["bets"], list), "bets not list")
    for bet in d["bets"]:
        mid = bet.get("match_id", "?")
        need(isinstance(bet.get("kickoff"), str) and bool(ISO_Z.match(bet["kickoff"])),
             f"bet {mid} kickoff")  # fmt: skip
        referenced |= {bet.get("home"), bet.get("away")}
        need(bet.get("outcome") in OUT, f"bet {mid} outcome")
        need(bet.get("result") in ("won", "lost", "void"), f"bet {mid} result")
        for k in ("p_model", "odds", "stake", "pnl", "bankroll_after"):
            need(_is_num(bet.get(k)), f"bet {mid} {k}")
        for k in ("closing_odds", "clv"):
            need(k in bet and num_or_null(bet[k]), f"bet {mid} {k}")
        for k in ("home_goals", "away_goals"):
            need(bet.get(k) is None or _is_int(bet[k]), f"bet {mid} {k}")
        if bet.get("result") == "void":
            need(bet["pnl"] == 0, f"bet {mid} void pnl")
        elif bet.get("result") == "won":
            need(abs(bet["pnl"] - bet["stake"] * (bet["odds"] - 1)) < 0.011, f"bet {mid} pnl")
        elif bet.get("result") == "lost":
            need(bet["pnl"] == -bet["stake"], f"bet {mid} pnl")
    need(referenced <= set(teams), f"teams map misses {sorted(referenced - set(teams))}")

    if "model" in d:
        md = d["model"]
        need(_is_int(md.get("n_matches")), "model.n_matches")
        need(isinstance(md.get("period"), str), "model.period")
        need(all(_is_num(md["log_loss"].get(k)) for k in ("model", "market", "base_rate")),
             "model.log_loss")  # fmt: skip
        if "brier" in md:
            need(all(_is_num(md["brier"].get(k)) for k in ("model", "market", "base_rate")),
                 "model.brier")  # fmt: skip
        for c in md.get("calibration") or []:
            need(_is_num(c.get("p")) and _is_num(c.get("freq")) and _is_int(c.get("n")), "cal")
    return errs


def _reload(path: Path) -> dict:
    def no_const(c):
        raise ValueError(f"non-JSON constant {c}")

    return json.loads(path.read_text(encoding="utf-8"), parse_constant=no_const)


# --- fixtures ------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def settings(tmp_path_factory) -> Settings:
    tmp = tmp_path_factory.mktemp("export")
    _load_script("make_demo_data").write_demo_data(
        tmp / "data", n_seasons=N_SEASONS, n_teams=N_TEAMS, seed=7
    )
    return Settings(
        paths=PathsConfig(data=tmp / "data", reports=tmp / "reports", logs=tmp / "logs"),
        model=MODEL_CFG,
    )


@pytest.fixture(scope="module")
def matches(settings) -> pd.DataFrame:
    return load_matches(settings)


@pytest.fixture(scope="module")
def fixtures(matches) -> pd.DataFrame:
    # seed: a round whose noisy prices leave value picks to check (DC fitted on the same data
    # prices most fixtures fairly, so not every random round has one)
    return synthetic_fixtures(matches, NOW, seed=3)


@pytest.fixture(scope="module")
def team_files(tmp_path_factory, fixtures):
    """teams.yaml knows the first 4 fixture teams (one with its own crest); teams_api.yaml
    has crests for teams 0 and 2, a non-https crest for team 4 and a TLA for team 5."""
    tmp = tmp_path_factory.mktemp("teams")
    names = sorted(set(fixtures["home"]) | set(fixtures["away"]))
    hand = {
        n: {"code": n[:3].upper(), "name_uk": f"Клуб {n}", "colors": ["#123456", "#ABCDEF"]}
        for n in names[:4]
    }
    hand[names[3]]["crest_url"] = "https://own.example/crest.svg"
    api = {
        names[0]: {"api_id": 1, "tla": "ZZZ", "crest_url": "https://crests.example/0.png"},
        names[2]: {"api_id": 2, "crest_url": "https://crests.example/2.png"},
        names[3]: {"api_id": 3, "crest_url": "https://crests.example/3.png"},
        names[4]: {"api_id": 4, "crest_url": "http://insecure.example/4.png"},
        names[5]: {"api_id": 5, "tla": "QQQ", "club_colors": "Claret / Sky Blue"},
    }
    tp, ap = tmp / "teams.yaml", tmp / "teams_api.yaml"
    tp.write_text(yaml.safe_dump({"teams": hand}, allow_unicode=True), encoding="utf-8")
    ap.write_text(yaml.safe_dump({"teams": api}), encoding="utf-8")
    return names, load_teams(tp, ap)


@pytest.fixture(scope="module")
def backtest(settings, matches):
    return backtest_block(settings, matches)


@pytest.fixture(scope="module")
def fresh_state(settings, matches, fixtures, team_files, backtest, tmp_path_factory):
    ledger = Ledger(tmp_path_factory.mktemp("ledger") / "paper_ledger.json", 1000.0)
    state = build_state(
        settings, matches, fixtures, team_files[1], ledger=ledger, backtest=backtest, now=NOW
    )
    path = write_state(state, tmp_path_factory.mktemp("out") / "state.json")
    return _reload(path)


# --- state.json format ------------------------------------------------------------------


def test_fresh_state_validates_against_data_format(fresh_state, settings):
    errs = validate_state(fresh_state, tuple(settings.gate.model_dump()))
    assert errs == []
    assert fresh_state["mode"] == "backtest"  # no settled paper bets yet
    assert fresh_state["league"] == {"code": "E0", "name": "Прем'єр-ліга", "season": "2627"}
    assert fresh_state["betting"] == settings.betting.model_dump(mode="json")
    assert len(fresh_state["upcoming"]) == N_TEAMS // 2
    assert fresh_state["bets"] and fresh_state["summary"]["n_bets"] >= len(fresh_state["bets"])
    assert fresh_state["model"]["n_matches"] > 0 and fresh_state["gate"]["checks"]


def test_probabilities_sum_to_one(fresh_state):
    for m in fresh_state["upcoming"]:
        for key in ("p_model", "p_market"):
            assert sum(m[key].values()) == pytest.approx(1.0, abs=1e-9), (m["match_id"], key)
        grid = np.array(m["score_grid"])
        assert 0.85 < grid.sum() <= 1.0 + 1e-6  # 6+ goals is the rest
        assert m["exp_goals"]["home"] > 0 and m["exp_goals"]["away"] > 0
    assert sum(round_probs([0.33333, 0.33333, 0.33334])) == 1.0


def test_markets_agree_with_the_model(fresh_state):
    for m in fresh_state["upcoming"]:
        mk, pm = m["markets"], m["p_model"]  # p_model is Dixon-Coles here: same matrix
        assert mk["double_chance"]["1x"] == pytest.approx(pm["h"] + pm["d"], abs=1e-3)
        assert mk["margin"]["draw"] == pytest.approx(pm["d"], abs=1e-3)
        over = [mk["totals"][k]["over"] for k in ("0.5", "1.5", "2.5", "3.5", "4.5")]
        assert over == sorted(over, reverse=True)
        assert "market_totals" not in m  # the synthetic round has no over/under prices


def test_market_totals_from_over_under_odds(settings, matches, fixtures, tmp_path):
    fx = fixtures.copy()
    fx["odds_avg_over25"], fx["odds_avg_under25"] = 1.8, 2.1
    ledger = Ledger(tmp_path / "l.json", 1000.0)
    state = build_state(settings, matches, fx, {}, ledger=ledger, backtest={}, now=NOW)
    mt = state["upcoming"][0]["market_totals"]
    assert mt["line"] == 2.5 and mt["odds_over"] == 1.8
    assert mt["over"] == pytest.approx((1 / 1.8) / (1 / 1.8 + 1 / 2.1), abs=1e-4)


def test_upcoming_are_future_kyiv_grouped_and_sorted(fresh_state):
    kicks = [pd.Timestamp(m["kickoff"]) for m in fresh_state["upcoming"]]
    assert all(k > NOW for k in kicks) and kicks == sorted(kicks)
    # Synthetic round: Saturday-Monday after NOW, so three Kyiv days.
    assert len({kyiv_date(k) for k in kicks}) == 3


def test_market_prefers_pinnacle_pre_match(fixtures):
    rows = fixtures.copy()
    mk = export.market_pre_match(rows)
    inv = 1 / rows.loc[0, ["odds_pin_h", "odds_pin_d", "odds_pin_a"]].to_numpy(float)
    np.testing.assert_allclose(mk.loc[0].to_numpy(), inv / inv.sum())
    rows.loc[0, "odds_pin_d"] = np.nan
    inv = 1 / rows.loc[0, ["odds_avg_h", "odds_avg_d", "odds_avg_a"]].to_numpy(float)
    np.testing.assert_allclose(export.market_pre_match(rows).loc[0].to_numpy(), inv / inv.sum())


# --- picks ----------------------------------------------------------------------------------


def test_picks_obey_staking_rules(fresh_state, settings):
    cfg = settings.betting
    per_week = Counter()
    for m in fresh_state["upcoming"]:
        pk = m["pick"]
        if pk is None:
            continue
        o = pk["outcome"]
        p = m["p_model"][o]
        assert pk["odds"] == m["market_odds"][o]  # sized on the configured bet_odds column
        assert pk["odds"] <= cfg.max_odds
        assert pk["edge"] == pytest.approx(p * pk["odds"] - 1, abs=2e-4)
        assert pk["edge"] >= cfg.min_edge - 1e-9
        # The best passing outcome of the match, never two.
        best = max(
            (m["p_model"][x] * m["market_odds"][x] - 1, x)
            for x in OUT
            if passes_filters(m["p_model"][x], m["market_odds"][x], cfg)
        )
        assert best[1] == o
        # Stake: kelly_stake on the paper ledger's bankroll (fresh: initial), whole UAH.
        assert pk["stake"] == int(pk["stake"]) and pk["stake"] >= cfg.min_stake
        assert pk["stake"] <= math.floor(cfg.max_stake_pct * cfg.initial_bankroll)
        assert abs(pk["stake"] - kelly_stake(p, pk["odds"], cfg.initial_bankroll, cfg)) <= 1
        per_week[pd.Timestamp(m["match_id"].split("-")[2]).isocalendar()[:2]] += 1
    assert sum(per_week.values()) >= 1  # the demo round has value picks to check
    assert all(n <= cfg.max_bets_per_round for n in per_week.values())


def _value_rows(fixtures: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Fixtures where the home side is a clear value bet with distinct edges."""
    rows = fixtures.copy()
    probs = pd.DataFrame({"p_h": 0.5, "p_d": 0.25, "p_a": 0.25}, index=rows.index)
    for i, idx in enumerate(rows.index):
        # edges 0.10, 0.11, ... (below max_edge 0.25)
        rows.loc[idx, ["odds_avg_h", "odds_avg_d", "odds_avg_a"]] = [2.2 + 0.02 * i, 3.4, 3.6]
    return rows, probs


def test_weekly_cap_keeps_largest_edges(fixtures, settings, tmp_path):
    rows, probs = _value_rows(fixtures)
    s = settings.model_copy(deep=True)
    s.betting = BettingConfig(max_bets_per_round=2)
    picks = select_picks(rows, probs, Ledger(tmp_path / "l.json", 1000.0), s)
    # All fixtures fall in two ISO weeks at most (Sat/Sun one week, Mon the next).
    weeks = rows.groupby(rows["date"].map(lambda d: d.isocalendar()[:2]))
    assert len(picks) == sum(min(2, len(g)) for _, g in weeks)
    for _, g in weeks:
        chosen = [mid for mid in g["match_id"] if mid in picks]
        best = g.sort_values("odds_avg_h", ascending=False)["match_id"].head(2).tolist()
        assert sorted(chosen) == sorted(best)
    assert all(p["outcome"] == "h" and p["stake"] <= 30 for p in picks.values())


def test_no_new_picks_when_paused_or_out_of_cash(fixtures, settings, tmp_path):
    rows, probs = _value_rows(fixtures)
    # Drawdown: settled losses take 1000 -> 650, 35% below the 1000 peak (kill at 30%).
    led = Ledger(tmp_path / "a.json", 1000.0)
    led.bets = [
        {"match_id": "E0-2627-20261101-A-B", "kickoff": "2026-11-01T15:00:00Z", "home": "A",
         "away": "B", "outcome": "h", "odds": 2.0, "stake": 350.0, "status": "lost",
         "pnl": -350.0, "league": "E0"},
    ]  # fmt: skip
    led._rechain()
    assert select_picks(rows, probs, led, settings) == {}
    assert export.paper_paused_seasons(led, 0.30) == {"2627"}

    # Cash: pending stakes already use the whole bankroll.
    led = Ledger(tmp_path / "b.json", 1000.0)
    led.bets = [
        {"match_id": "E0-2627-20261101-A-B", "kickoff": "2026-11-01T15:00:00Z", "home": "A",
         "away": "B", "outcome": "h", "odds": 2.0, "stake": 995.0, "status": "pending",
         "league": "E0"},
    ]  # fmt: skip
    assert select_picks(rows, probs, led, settings) == {}


def test_drawdown_pause_lifts_in_a_new_season(fixtures, settings, tmp_path):
    rows, probs = _value_rows(fixtures)
    season = rows["match_id"].iloc[0].split("-")[1]
    old = f"{int(season[:2]) - 1:02d}{int(season[2:]) - 1:02d}"
    led = Ledger(tmp_path / "p.json", 1000.0)
    led.bets = [
        {"match_id": f"E0-{old}-20260501-A-B", "kickoff": "2026-05-01T15:00:00Z", "home": "A",
         "away": "B", "outcome": "h", "odds": 2.0, "stake": 350.0, "status": "lost",
         "pnl": -350.0, "league": "E0"},
    ]  # fmt: skip
    led._rechain()
    # Paused for the old season only: the upcoming (newer) season gets picks again.
    assert export.paper_paused_seasons(led, 0.30) == {old}
    assert select_picks(rows, probs, led, settings)
    # Once the new season has settled bets, its kill line starts from 650, not 1000.
    led.bets.append(
        {"match_id": f"E0-{season}-20260901-C-D", "kickoff": "2026-09-01T15:00:00Z",
         "home": "C", "away": "D", "outcome": "h", "odds": 2.0, "stake": 10.0,
         "status": "won", "pnl": 10.0, "league": "E0"},
    )  # fmt: skip
    led._rechain()
    assert export.paper_paused_seasons(led, 0.30) is None
    # ...and a 30% fall from that fresh line pauses the new season too.
    led.bets.append(
        {"match_id": f"E0-{season}-20260908-E-F", "kickoff": "2026-09-08T15:00:00Z",
         "home": "E", "away": "F", "outcome": "h", "odds": 2.0, "stake": 200.0,
         "status": "lost", "pnl": -200.0, "league": "E0"},
    )  # fmt: skip
    led._rechain()
    assert export.paper_paused_seasons(led, 0.30) == {old, season}


def test_recorded_pick_is_shown_unchanged(fixtures, settings, tmp_path):
    rows, probs = _value_rows(fixtures)
    led = Ledger(tmp_path / "c.json", 1000.0)
    mid = rows["match_id"].iloc[0]
    led.bets = [
        {"match_id": mid, "kickoff": "2026-12-19T15:00:00Z", "home": "X", "away": "Y",
         "outcome": "a", "odds": 9.99, "edge": 0.5, "stake": 12.0, "status": "pending",
         "league": "E0"},
    ]  # fmt: skip
    picks = select_picks(rows, probs, led, settings)
    assert picks[mid] == {"outcome": "a", "odds": 9.99, "edge": 0.5, "stake": 12}


# --- teams ------------------------------------------------------------------------------


def test_teams_merge_and_crest_passthrough(fresh_state, team_files):
    names, _ = team_files
    t = fresh_state["teams"]
    # teams.yaml wins on what it sets; crest from teams_api.yaml when present.
    assert t[names[0]] == {
        "code": names[0][:3].upper(),
        "name_uk": f"Клуб {names[0]}",
        "colors": ["#123456", "#ABCDEF"],
        "crest_url": "https://crests.example/0.png",
    }
    assert "crest_url" not in t[names[1]]  # in teams.yaml, not in the API file
    assert t[names[2]]["crest_url"] == "https://crests.example/2.png"
    assert t[names[3]]["crest_url"] == "https://own.example/crest.svg"  # hand-set wins
    assert "crest_url" not in t[names[4]]  # http:// is not passed through
    # Missing from teams.yaml: generated code/name, API TLA and colours where known.
    assert t[names[5]]["code"] == "QQQ" and t[names[5]]["name_uk"] == names[5]
    assert t[names[5]]["colors"] == ["#7A263A", "#6CABDD"]
    assert t[names[6]] == {
        "code": export.generated_code(names[6]),
        "name_uk": names[6],
        "colors": export.NEUTRAL_COLORS,
    }
    assert export.generated_code("Man United") == "MUN"
    assert export.generated_code("Nott'm Forest") == "NFO"


def test_real_teams_yaml_loads():
    merged = load_teams()
    entry = export.team_entry("Man United", merged)
    assert entry["code"] == "MUN" and entry["name_uk"] == "Манчестер Юнайтед"


# --- paper ledger ---------------------------------------------------------------------------


def _state_with_picks(fixtures: pd.DataFrame, n: int = 3) -> dict:
    up = []
    for i, r in fixtures.head(n).iterrows():
        up.append(
            {
                "match_id": r["match_id"],
                "kickoff": iso_utc(r["kickoff"]),
                "home": r["home"],
                "away": r["away"],
                "p_model": {"h": 0.5, "d": 0.25, "a": 0.25},
                "pick": {"outcome": "h", "odds": 2.5, "edge": 0.25, "stake": 20 + i},
            }
        )
    up.append({**up[0], "match_id": "E0-2627-20261219-No-Pick", "pick": None})
    return {"league": {"code": "E0"}, "upcoming": up}


def _results(fixtures: pd.DataFrame, goals: list[tuple[int, int]], days_after: int = 0):
    rows = fixtures.head(len(goals)).copy()
    rows["home_goals"] = [g[0] for g in goals]
    rows["away_goals"] = [g[1] for g in goals]
    rows["date"] = rows["date"] + pd.Timedelta(days=days_after)
    for o in OUT:  # Pinnacle close: 2.2 / 3.5 / 3.5
        rows[f"close_pin_{o}"] = {"h": 2.2, "d": 3.5, "a": 3.5}[o]
        rows[f"close_avg_{o}"] = np.nan
    return rows


def test_ledger_record_is_idempotent_and_skips_started(fixtures, tmp_path):
    led = Ledger(tmp_path / "paper_ledger.json", 1000.0)
    state = _state_with_picks(fixtures)
    assert led.record_picks(state, NOW) == 3
    assert led.record_picks(state, NOW) == 0
    led.save()
    again = Ledger.load(tmp_path / "paper_ledger.json", 1000.0)
    assert again.record_picks(state, NOW) == 0 and len(again.bets) == 3
    assert {b["status"] for b in again.bets} == {"pending"}
    # Picks whose match already started are not recorded.
    late = Ledger(tmp_path / "late.json", 1000.0)
    assert late.record_picks(state, pd.Timestamp("2027-01-01T00:00:00Z")) == 0


def test_ledger_settle_math(fixtures, tmp_path):
    led = Ledger(tmp_path / "paper_ledger.json", 1000.0)
    led.record_picks(_state_with_picks(fixtures), NOW)
    stakes = {b["match_id"]: b["stake"] for b in led.bets}
    res = _results(fixtures, [(2, 0), (0, 1), (1, 1)])
    assert led.settle(res, NOW) == 3
    mids = list(res["match_id"])
    won, lost1, lost2 = (led.get(m) for m in mids)
    assert won["status"] == "won" and won["pnl"] == pytest.approx(stakes[mids[0]] * 1.5)
    assert lost1["status"] == "lost" and lost1["pnl"] == -stakes[mids[1]]
    assert lost2["status"] == "lost" and lost2["pnl"] == -stakes[mids[2]]
    expected = 1000 + stakes[mids[0]] * 1.5 - stakes[mids[1]] - stakes[mids[2]]
    assert led.current_bankroll == pytest.approx(expected)
    assert led.settled[-1]["bankroll_after"] == pytest.approx(expected)
    # CLV against the de-vigged Pinnacle close.
    inv = np.array([1 / 2.2, 1 / 3.5, 1 / 3.5])
    assert won["clv"] == pytest.approx(2.5 / (inv.sum() / inv[0]) - 1)
    assert won["closing_odds"] == 2.2 and (won["home_goals"], won["away_goals"]) == (2, 0)
    # Settling again changes nothing.
    snapshot = json.dumps(led.bets, sort_keys=True)
    assert led.settle(res, NOW) == 0
    assert json.dumps(led.bets, sort_keys=True) == snapshot


def test_ledger_rescheduled_and_void(fixtures, tmp_path):
    led = Ledger(tmp_path / "paper_ledger.json", 1000.0)
    led.record_picks(_state_with_picks(fixtures, n=2), NOW)
    first, second = fixtures["match_id"].iloc[0], fixtures["match_id"].iloc[1]
    # Played a day later (new match_id), plus results running well past both kick-offs.
    res = _results(fixtures.head(1), [(3, 1)], days_after=1)
    res["match_id"] = res["match_id"] + "-moved"
    later = res.copy()
    later["home"], later["away"] = "Somebody", "Else"
    later["match_id"] = "E0-2627-20270110-Somebody-Else"
    later["date"] = pd.Timestamp("2027-01-10")
    assert led.settle(pd.concat([res, later], ignore_index=True), NOW) == 2
    assert led.get(first)["status"] == "won"
    assert led.get(second)["status"] == "void" and led.get(second)["pnl"] == 0
    # A void bet neither wins nor loses money.
    assert led.current_bankroll == pytest.approx(1000 + led.get(first)["pnl"])


def test_pending_stays_pending_without_newer_results(fixtures, tmp_path):
    led = Ledger(tmp_path / "paper_ledger.json", 1000.0)
    led.record_picks(_state_with_picks(fixtures, n=1), NOW)
    old = _results(fixtures.head(1), [(1, 0)], days_after=-30)
    old["home"], old["match_id"] = "Other", "E0-2627-20261119-Other-X"
    assert led.settle(old, NOW) == 0 and len(led.pending) == 1


def test_paper_mode_state(settings, matches, fixtures, team_files, backtest, tmp_path):
    led = Ledger(tmp_path / "paper_ledger.json", 1000.0, created_at="2026-12-14T08:00:00Z")
    led.record_picks(_state_with_picks(fixtures), NOW)
    res = _results(fixtures, [(2, 0), (0, 1), (1, 1)])
    led.settle(res, NOW)
    later_now = pd.Timestamp("2026-12-23T08:00:00Z")
    state = build_state(
        settings,
        pd.concat([matches, res], ignore_index=True),
        fixtures,
        team_files[1],
        ledger=led,
        backtest=backtest,
        now=later_now,
    )
    out = _reload(write_state(state, tmp_path / "state.json"))
    assert validate_state(out, tuple(settings.gate.model_dump())) == []
    assert out["mode"] == "paper"
    assert out["upcoming"] == []  # every fixture is now in the past
    assert out["summary"]["n_bets"] == 3 and out["summary"]["n_won"] == 1
    assert out["summary"]["staked"] == sum(b["stake"] for b in out["bets"])
    assert out["summary"]["roi"] == pytest.approx(
        out["summary"]["profit"] / out["summary"]["staked"], abs=1e-4
    )
    assert out["bankroll"]["current"] == pytest.approx(led.current_bankroll)
    assert out["bankroll"]["history"][0] == {"date": "2026-12-14", "bankroll": 1000}
    assert out["bankroll"]["history"][-1]["bankroll"] == pytest.approx(led.current_bankroll)
    assert out["gate"] == backtest["gate"]  # gate and model stay from the backtest


# --- backtest block ---------------------------------------------------------------------------


def test_backtest_block_is_cached(settings, matches, backtest, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("backtest recomputed despite a valid cache")

    monkeypatch.setattr(export, "predict_all", boom)
    assert backtest_block(settings, matches) == backtest
    changed = settings.model_copy(deep=True)
    changed.betting = BettingConfig(min_edge=0.07)
    with pytest.raises(AssertionError):
        backtest_block(changed, matches)


def test_backtest_block_matches_engine_summary(backtest, settings):
    s = backtest["summary"]
    assert s["n_won"] + s["n_lost"] == s["n_bets"]
    assert backtest["bankroll"]["initial"] == settings.betting.initial_bankroll
    assert backtest["bankroll"]["history"][-1]["bankroll"] == backtest["bankroll"]["current"]
    assert backtest["bankroll"]["current"] == pytest.approx(
        settings.betting.initial_bankroll + s["profit"], abs=0.02
    )
    gate = {c["key"]: c for c in backtest["gate"]["checks"]}
    assert gate["min_bets"]["value"] == s["n_bets"]
    assert gate["min_bets"]["ok"] == (s["n_bets"] >= settings.gate.min_bets)
    flat = backtest["gate"]["flat"]  # bankroll-independent evaluation travels with the gate
    assert flat["n_bets"] >= s["n_bets"] and flat["n_bets"] > 0
    lo, hi = flat["roi_ci90"]
    assert lo <= flat["roi"] <= hi


# --- fixtures.csv and time zones ------------------------------------------------------------

FIXTURES_CSV = (
    "﻿Div,Date,Time,HomeTeam,AwayTeam,B365H,B365D,B365A,PSH,PSD,PSA,MaxH,MaxD,MaxA,"
    "AvgH,AvgD,AvgA\n"
    "E0,19/12/2026,15:00,Arsenal,Chelsea,2.0,3.5,3.8,2.05,3.6,3.9,2.1,3.7,4.0,2.0,3.5,3.8\n"
    "E0,19/12/2026,22:30,Fulham,Everton,2.4,3.3,3.0,2.45,3.4,3.1,2.5,3.5,3.2,2.4,3.3,3.0\n"
    "E0,27/03/2027,15:00,Leeds,Burnley,2.4,3.3,3.0,,,,2.5,3.5,3.2,2.4,3.3,3.0\n"
    "E0,28/03/2027,15:00,Man City,Wolves,1.3,6.0,9.0,1.3,6.2,9.5,1.35,6.5,10,1.3,6.0,9.0\n"
    "E0,24/10/2026,15:00,Liverpool,Brighton,1.5,4.5,6.0,1.5,4.6,6.2,1.55,4.8,6.5,1.5,4.5,6\n"
    "E0,25/10/2026,,Tottenham,Newcastle,2.4,3.4,2.9,2.4,3.5,3.0,2.5,3.6,3.1,2.4,3.4,2.9\n"
    "SP1,19/12/2026,20:00,Barcelona,Getafe,1.2,7.0,13,1.2,7,14,1.25,7.5,15,1.2,7,13\n"
)


def test_parse_fixtures_converts_uk_time_to_utc_and_kyiv():
    fx = parse_fixtures(FIXTURES_CSV.encode("utf-8"), ["E0"])
    assert set(fx["league"]) == {"E0"} and len(fx) == 6
    by = fx.set_index("home")
    # Winter (GMT = UTC): 15:00 UK -> 15:00Z -> 17:00 Kyiv.
    assert iso_utc(by.loc["Arsenal", "kickoff"]) == "2026-12-19T15:00:00Z"
    assert kyiv_time(by.loc["Arsenal", "kickoff"]).strftime("%H:%M") == "17:00"
    # Late kick-off: still the 19th in the UK, already the 20th in Kyiv.
    assert iso_utc(by.loc["Fulham", "kickoff"]) == "2026-12-19T22:30:00Z"
    assert kyiv_date(by.loc["Fulham", "kickoff"]) == "2026-12-20"
    # Spring DST boundary (both countries switch at 01:00 UTC on 28 March 2027).
    assert iso_utc(by.loc["Leeds", "kickoff"]) == "2027-03-27T15:00:00Z"
    assert iso_utc(by.loc["Man City", "kickoff"]) == "2027-03-28T14:00:00Z"
    assert kyiv_time(by.loc["Leeds", "kickoff"]).strftime("%H:%M") == "17:00"
    assert kyiv_time(by.loc["Man City", "kickoff"]).strftime("%H:%M") == "17:00"
    assert kyiv_time(by.loc["Man City", "kickoff"]).utcoffset().total_seconds() == 3 * 3600
    # Autumn boundary (25 October 2026): BST before, GMT after; blank Time -> 15:00 UK.
    assert iso_utc(by.loc["Liverpool", "kickoff"]) == "2026-10-24T14:00:00Z"
    assert iso_utc(by.loc["Tottenham", "kickoff"]) == "2026-10-25T15:00:00Z"
    # Same match_id / season format as the results frame; odds parsed like results files.
    assert by.loc["Arsenal", "match_id"] == "E0-2627-20261219-Arsenal-Chelsea"
    assert by.loc["Leeds", "season"] == "2627"
    assert by.loc["Arsenal", "odds_pin_h"] == 2.05 and by.loc["Arsenal", "odds_avg_a"] == 3.8
    assert np.isnan(by.loc["Leeds", "odds_pin_h"])
    assert str(fx["kickoff"].dtype) == "datetime64[ns, UTC]"
    assert list(fx["kickoff"]) == sorted(fx["kickoff"])


def test_uk_time_edge_cases():
    # Inside the spring-forward gap (01:30 does not exist in the UK that night): no crash.
    t = uk_to_utc(pd.Timestamp("2027-03-28"), "01:30")
    assert t.tzinfo is not None
    # Summer: BST = UTC+1, Kyiv = UTC+3.
    t = uk_to_utc(pd.Timestamp("2026-08-15"), "12:30")
    assert iso_utc(t) == "2026-08-15T11:30:00Z" and kyiv_time(t).strftime("%H:%M") == "14:30"
    assert iso_utc(datetime(2026, 12, 19, 15, 0, tzinfo=UTC)) == "2026-12-19T15:00:00Z"


def test_download_and_load_fixtures(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/fixtures.csv"
        return httpx.Response(200, content=FIXTURES_CSV.encode("utf-8"))

    settings = Settings(paths=PathsConfig(data=tmp_path, reports=tmp_path, logs=tmp_path))
    assert load_fixtures(settings).empty  # nothing downloaded yet
    client = httpx.Client(transport=httpx.MockTransport(handler))
    path = download_fixtures(settings, client=client, pause=0)
    assert path == fixtures_path(tmp_path) and path.exists()
    fx = load_fixtures(settings)
    assert len(fx) == 6 and set(fx["league"]) == {"E0"}
    # Not picked up as a results file by load_matches.
    assert load_matches(settings).empty

    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    bad = httpx.Client(transport=httpx.MockTransport(fail))
    assert download_fixtures(settings, client=bad, pause=0) is None
    assert path.exists()  # the older copy is kept


# --- CLI ------------------------------------------------------------------------------------


def test_update_webapp_demo_offline(tmp_path, monkeypatch):
    mod = _load_script("update_webapp")
    monkeypatch.setattr(mod, "DEMO_DIR", tmp_path / "demo")
    real = mod._make_demo_data

    def small(out):  # keep the test fast: a smaller league than the default demo
        # seed 5: its synthetic round has value picks, so the ledger gets written
        _load_script("make_demo_data").write_demo_data(out, n_seasons=3, n_teams=10, seed=5)

    monkeypatch.setattr(mod, "_make_demo_data", small)
    assert real is not small
    out = tmp_path / "state.json"
    assert mod.main(["--demo", "--offline", "--out", str(out)]) == 0
    state = _reload(out)
    assert validate_state(state) == []
    assert state["league"]["name"].startswith("Демо")
    ledger = json.loads((tmp_path / "demo" / "paper_ledger.json").read_text(encoding="utf-8"))
    picks = [m for m in state["upcoming"] if m["pick"]]
    assert picks and len(ledger["bets"]) == len(picks)
    # Second run: same picks are not recorded twice.
    assert mod.main(["--demo", "--offline", "--out", str(out)]) == 0
    ledger2 = json.loads((tmp_path / "demo" / "paper_ledger.json").read_text(encoding="utf-8"))
    assert len({b["match_id"] for b in ledger2["bets"]}) == len(ledger2["bets"])


# --- Betfair Exchange fallback (no Pinnacle from mid-2025/26) ------------------------------

BFE_CSV = (
    "Div,Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,FTR,B365H,B365D,B365A,MaxH,MaxD,MaxA,"
    "AvgH,AvgD,AvgA,BFEH,BFED,BFEA,AvgCH,AvgCD,AvgCA,BFECH,BFECD,BFECA\n"
    "E0,15/08/2026,15:00,Arsenal,Chelsea,2,1,H,2.0,3.5,3.8,2.1,3.7,4.0,2.0,3.5,3.8,"
    "2.08,3.65,4.1,1.95,3.6,3.9,2.02,3.7,4.2\n"
    "E0,15/08/2026,17:30,Fulham,Everton,0,0,D,2.4,3.3,3.0,2.5,3.5,3.2,2.4,3.3,3.0,"
    ",,,2.3,3.4,3.1,,,\n"
)


def test_bfe_columns_parsed():
    from football_predictor.data.football_data import parse_csv

    df = parse_csv(BFE_CSV.encode(), "E0", "2627")
    a = df.set_index("home").loc["Arsenal"]
    assert (a["odds_bfe_h"], a["odds_bfe_d"], a["odds_bfe_a"]) == (2.08, 3.65, 4.1)
    assert (a["close_bfe_h"], a["close_bfe_d"], a["close_bfe_a"]) == (2.02, 3.7, 4.2)
    assert np.isnan(a["odds_pin_h"]) and np.isnan(a["close_pin_h"])
    fx = parse_fixtures(
        b"Div,Date,Time,HomeTeam,AwayTeam,AvgH,AvgD,AvgA,BFEH,BFED,BFEA\n"
        b"E0,19/12/2026,15:00,Leeds,Burnley,2.4,3.3,3.0,2.5,3.45,3.15\n"
    )
    assert fx.loc[0, "odds_bfe_d"] == 3.45 and np.isnan(fx.loc[0, "odds_pin_d"])


def _fair(*odds: float) -> np.ndarray:
    inv = 1 / np.array(odds)
    return inv / inv.sum()


def test_sharp_chain_pin_then_bfe_then_avg():
    from football_predictor.backtest.engine import _fair_close_odds
    from football_predictor.data.football_data import parse_csv
    from football_predictor.paper import fair_close_odds
    from football_predictor.pipeline import market_probabilities

    df = parse_csv(BFE_CSV.encode(), "E0", "2627")
    # Closing market probabilities: no Pinnacle -> Betfair Exchange, else market average.
    mp = market_probabilities(df)
    np.testing.assert_allclose(mp.loc[0].to_numpy(), _fair(2.02, 3.7, 4.2))
    np.testing.assert_allclose(mp.loc[1].to_numpy(), _fair(2.3, 3.4, 3.1))
    # Pinnacle still wins when present.
    with_pin = df.copy()
    with_pin.loc[0, ["close_pin_h", "close_pin_d", "close_pin_a"]] = [2.1, 3.5, 3.9]
    np.testing.assert_allclose(market_probabilities(with_pin).loc[0], _fair(2.1, 3.5, 3.9))
    # CLV fair close (backtest engine and paper ledger agree).
    row = df.loc[0]
    assert _fair_close_odds(row, "h") == pytest.approx(1 / _fair(2.02, 3.7, 4.2)[0])
    assert fair_close_odds(row, "h") == pytest.approx(_fair_close_odds(row, "h"))
    assert fair_close_odds(df.loc[1], "d") == pytest.approx(1 / _fair(2.3, 3.4, 3.1)[1])
    # Upcoming fixtures use the PRE-MATCH chain.
    mk = export.market_pre_match(df)
    np.testing.assert_allclose(mk.loc[0].to_numpy(), _fair(2.08, 3.65, 4.1))
    np.testing.assert_allclose(mk.loc[1].to_numpy(), _fair(2.4, 3.3, 3.0))


def test_parse_fixtures_reads_over_under_odds():
    csv = (
        "Div,Date,Time,HomeTeam,AwayTeam,AvgH,AvgD,AvgA,Avg>2.5,Avg<2.5\n"
        "E0,19/12/2026,15:00,Arsenal,Chelsea,2.0,3.5,3.8,1.85,2.0\n"
        "E0,19/12/2026,17:30,Fulham,Everton,2.4,3.3,3.0,,\n"
    )
    by = parse_fixtures(csv.encode(), ["E0"]).set_index("home")
    assert by.loc["Arsenal", "odds_avg_over25"] == 1.85
    assert by.loc["Arsenal", "odds_avg_under25"] == 2.0
    assert np.isnan(by.loc["Fulham", "odds_avg_over25"])
    # files without the columns at all still parse
    fx = parse_fixtures(FIXTURES_CSV.encode("utf-8"), ["E0"])
    assert fx["odds_avg_over25"].isna().all()

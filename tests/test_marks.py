"""The user's real decisions in the paper ledger (`my_bets`) and the state.json block."""

# ruff: noqa: F811  (pytest fixtures imported from test_export are parameters below)

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from football_predictor.export import my_bets_block
from football_predictor.paper import Ledger, MarkError
from tests.remote_helpers import MID, MID2, make_agent, state
from tests.test_export import NOW as EXPORT_NOW
from tests.test_export import (  # noqa: F401  (pytest fixtures)
    backtest,
    fixtures,
    matches,
    settings,
    team_files,
    validate_state,
)

NOW = pd.Timestamp("2026-12-14T08:00:00Z")


def _match(st, mid=MID):
    return next(m for m in st["upcoming"] if m["match_id"] == mid)


def _result(home_goals, away_goals, mid=MID, home="Brentford", away="Ipswich"):
    row = {
        "match_id": mid, "league": "E0", "season": "2627", "date": pd.Timestamp("2026-12-19"),
        "home": home, "away": away, "home_goals": home_goals, "away_goals": away_goals,
    }  # fmt: skip
    for src in ("pin", "bfe", "avg"):
        for o, v in zip("hda", (1.6, 4.2, 5.5), strict=True):
            row[f"close_{src}_{o}"] = v if src == "pin" else np.nan
    return pd.DataFrame([row])


def test_placed_defaults_to_the_virtual_pick(tmp_path):
    led = Ledger(tmp_path / "l.json", 1000.0)
    st = state()
    e = led.mark(MID, "placed", match=_match(st), now=NOW)
    assert (e["outcome"], e["odds"], e["stake"], e["status"]) == ("h", 1.64, 30, "pending")
    assert e["pick"] == {"outcome": "h", "odds": 1.64, "stake": 30}
    assert e["kickoff"] == "2026-12-19T15:00:00Z" and e["league"] == "E0"
    assert led.bets == []  # the virtual ledger is untouched
    assert led.current_bankroll == 1000.0


def test_placed_with_own_outcome_odds_and_stake(tmp_path):
    led = Ledger(tmp_path / "l.json", 1000.0)
    e = led.mark(MID, "placed", outcome="d", odds=4.5, stake=100, match=_match(state()), now=NOW)
    assert (e["outcome"], e["odds"], e["stake"]) == ("d", 4.5, 100)
    # Another outcome without odds: the market price of that outcome, but no default stake.
    with pytest.raises(MarkError, match="Сума"):
        led.mark(MID, "placed", outcome="a", match=_match(state()), now=NOW)


def test_skip_undo_and_remark(tmp_path):
    led = Ledger(tmp_path / "l.json", 1000.0)
    st = state()
    led.mark(MID2, "skipped", match=_match(st, MID2), now=NOW)
    assert led.get_mine(MID2)["status"] == "skipped" and "stake" not in led.get_mine(MID2)
    led.mark(MID2, "placed", outcome="h", odds=2.5, stake=40, match=_match(st, MID2), now=NOW)
    assert len(led.my_bets) == 1 and led.get_mine(MID2)["action"] == "placed"
    assert led.mark(MID2, "undo") is None and led.my_bets == []
    assert led.mark(MID2, "undo") is None  # undo of nothing is fine


@pytest.mark.parametrize(
    "kwargs, error",
    [
        ({"action": "placed", "odds": 1.0}, "Коефіцієнт"),
        ({"action": "placed", "odds": float("nan")}, "Коефіцієнт"),
        ({"action": "placed", "stake": -5}, "Сума"),
        ({"action": "placed", "outcome": "x"}, "П1"),
        ({"action": "won"}, "Невідома"),
    ],
)
def test_bad_marks_are_refused(tmp_path, kwargs, error):
    led = Ledger(tmp_path / "l.json", 1000.0)
    with pytest.raises(MarkError, match=error):
        led.mark(MID, match=_match(state()), now=NOW, **kwargs)


def test_unknown_match_is_refused(tmp_path):
    with pytest.raises(MarkError, match="не знайдено"):
        Ledger(tmp_path / "l.json", 1000.0).mark("E0-2627-20261219-A-B", "placed", odds=2, stake=1)


def test_settle_mine_and_summary_and_persistence(tmp_path):
    path = tmp_path / "paper_ledger.json"
    led = Ledger(path, 1000.0)
    st = state()
    led.record_picks(st, NOW)  # the virtual pick on the same match
    led.mark(MID, "placed", odds=1.7, stake=200, match=_match(st), now=NOW)
    led.mark(MID2, "skipped", match=_match(st, MID2), now=NOW)
    led.save()
    led = Ledger.load(path, 1000.0)
    assert len(led.my_bets) == 2 and len(led.bets) == 1

    res = _result(2, 0)
    assert led.settle(res, NOW) == 1  # virtual
    assert led.settle_mine(res, NOW) == 1  # mine
    assert led.settle_mine(res, NOW) == 0  # idempotent
    mine = led.get_mine(MID)
    assert mine["status"] == "won" and mine["pnl"] == pytest.approx(200 * 0.7)
    assert mine["closing_odds"] == 1.6 and mine["clv"] is not None
    # Real money never moves the virtual bankroll.
    assert led.current_bankroll == pytest.approx(1000 + 30 * 0.64)
    s = led.my_summary()
    assert (s["n_placed"], s["n_skipped"], s["n_settled"], s["n_won"]) == (1, 1, 1, 1)
    assert s["staked"] == 200 and s["profit"] == pytest.approx(140) and s["roi"] == 0.7
    with pytest.raises(MarkError, match="розрахована"):
        led.mark(MID, "undo")


def test_old_ledger_without_my_bets_loads(tmp_path):
    path = tmp_path / "paper_ledger.json"
    path.write_text(json.dumps({"version": 1, "initial_bankroll": 1000, "bets": []}), "utf-8")
    led = Ledger.load(path, 1000.0)
    assert led.my_bets == [] and led.my_summary()["n_placed"] == 0
    led.save()
    assert "my_bets" not in json.loads(path.read_text("utf-8"))  # unchanged format when unused


def test_my_bets_block_format(tmp_path):
    led = Ledger(tmp_path / "l.json", 1000.0)
    assert my_bets_block(led) is None
    st = state()
    led.mark(MID, "placed", outcome="h", odds=1.7, stake=200, match=_match(st), now=NOW)
    led.mark(MID2, "skipped", match=_match(st, MID2), now=NOW)
    block = my_bets_block(led)
    assert set(block) == {"summary", "bets"}
    placed, skipped = block["bets"]
    assert placed["action"] == "placed" and placed["result"] == "pending"
    assert (placed["outcome"], placed["odds"], placed["stake"]) == ("h", 1.7, 200)
    assert placed["pnl"] is None
    assert skipped == {
        "match_id": MID2, "kickoff": "2026-12-19T17:30:00Z", "home": "Fulham",
        "away": "Everton", "action": "skipped", "result": "skipped",
        "marked_at": "2026-12-14T08:00:00Z", "pick": None,
    }  # fmt: skip
    json.dumps(block, allow_nan=False)


def test_agent_mark_updates_state_without_rerunning_the_model(tmp_path):
    msgs: list[str] = []
    agent = make_agent(tmp_path, msgs)
    agent.mark(MID, "placed", odds=1.8, stake=50)
    on_disk = json.loads((tmp_path / "state.json").read_text("utf-8"))
    assert on_disk["my_bets"]["summary"]["n_placed"] == 1
    assert on_disk["my_bets"]["bets"][0]["odds"] == 1.8
    assert on_disk["upcoming"] == state()["upcoming"]  # nothing else changed
    agent.mark(MID, "undo")
    assert "my_bets" not in json.loads((tmp_path / "state.json").read_text("utf-8"))
    assert msgs == []


def test_build_state_carries_my_bets(
    settings,
    matches,
    fixtures,
    team_files,
    backtest,
    tmp_path,
):
    from football_predictor.export import build_state

    led = Ledger(tmp_path / "paper_ledger.json", 1000.0)
    st = build_state(settings, matches, fixtures, team_files[1], ledger=led, backtest=backtest,
                     now=EXPORT_NOW)  # fmt: skip
    assert "my_bets" not in st  # optional block: absent until the user marks something
    m = next(m for m in st["upcoming"])
    led.mark(m["match_id"], "placed", outcome="d", odds=3.4, stake=50, match=m, now=EXPORT_NOW)
    st = build_state(settings, matches, fixtures, team_files[1], ledger=led, backtest=backtest,
                     now=EXPORT_NOW)  # fmt: skip
    assert validate_state(st) == []
    assert st["my_bets"]["bets"][0]["match_id"] == m["match_id"]
    assert {m["home"], m["away"]} <= set(st["teams"])
    json.dumps(st, allow_nan=False)

"""Shared helpers for the bot / relay / marks tests (no network, no Telegram)."""

from __future__ import annotations

import copy
from pathlib import Path

from football_predictor.agent import Agent
from football_predictor.config import PathsConfig, Settings
from football_predictor.export import write_state
from football_predictor.paper import Ledger
from football_predictor.update import UpdateResult

MID = "E0-2627-20261219-Brentford-Ipswich"
MID2 = "E0-2627-20261219-Fulham-Everton"

STATE = {
    "schema_version": 1,
    "generated_at": "2026-12-14T08:00:00Z",
    "league": {"code": "E0", "name": "Прем'єр-ліга", "season": "2627"},
    "mode": "backtest",
    "teams": {
        "Brentford": {"code": "BRE", "name_uk": "Брентфорд", "colors": ["#E30613", "#FFFFFF"]},
        "Ipswich": {"code": "IPS", "name_uk": "Іпсвіч", "colors": ["#0033A0", "#FFFFFF"]},
        "Fulham": {"code": "FUL", "name_uk": "Фулгем", "colors": ["#FFFFFF", "#000000"]},
        "Everton": {"code": "EVE", "name_uk": "Евертон", "colors": ["#003399", "#FFFFFF"]},
    },
    "upcoming": [
        {
            "match_id": MID,
            "kickoff": "2026-12-19T15:00:00Z",
            "home": "Brentford",
            "away": "Ipswich",
            "p_model": {"h": 0.656, "d": 0.185, "a": 0.159},
            "market_odds": {"h": 1.64, "d": 4.38, "a": 4.62},
            "pick": {"outcome": "h", "odds": 1.64, "edge": 0.0749, "stake": 30},
        },
        {
            "match_id": MID2,
            "kickoff": "2026-12-19T17:30:00Z",
            "home": "Fulham",
            "away": "Everton",
            "p_model": {"h": 0.4, "d": 0.3, "a": 0.3},
            "market_odds": {"h": 2.4, "d": 3.3, "a": 3.0},
            "pick": None,
        },
    ],
    "bets": [],
}


def state() -> dict:
    return copy.deepcopy(STATE)


def settings_for(tmp: Path) -> Settings:
    paths = PathsConfig(data=tmp / "data", reports=tmp / "reports", logs=tmp / "logs")
    return Settings(paths=paths)


def make_agent(tmp: Path, msgs: list, updater=None, with_state: bool = True) -> Agent:
    s = settings_for(tmp)
    path = tmp / "state.json"
    if with_state:
        write_state(state(), path)
    return Agent(s, msgs.append, state_path=path, updater=updater or (lambda *a, **k: None))


def result(tmp: Path, *, new_picks=(), settled=(), settled_mine=(), st=None) -> UpdateResult:
    return UpdateResult(
        state=st or state(),
        out=tmp / "state.json",
        ledger=Ledger(tmp / "l.json", 1000.0),
        new_picks=list(new_picks),
        settled=list(settled),
        settled_mine=list(settled_mine),
    )

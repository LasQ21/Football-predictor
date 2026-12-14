"""One refresh of the Mini App data, shared by scripts/update_webapp.py and the Telegram bot.

download results + fixtures -> settle paper bets and the user's real bets -> build state.json
-> record the new suggested picks in the paper ledger (virtual money only).

`run_update` returns what changed, so the bot can stay quiet when nothing did."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from football_predictor.config import Settings
from football_predictor.cups import cups_block
from football_predictor.data.espn import download_cups
from football_predictor.data.fixtures import (
    download_fixtures,
    load_fixtures,
    season_of,
    synthetic_fixtures,
)
from football_predictor.data.football_data import download, load_matches
from football_predictor.export import STATE_PATH, build_state, cup_teams, load_teams, write_state
from football_predictor.log import get_logger
from football_predictor.paper import SETTLED, Ledger

log = get_logger(__name__)


class NoDataError(RuntimeError):
    """No finished matches on disk: download the data first."""


@dataclass
class UpdateResult:
    state: dict[str, Any]
    out: Path
    ledger: Ledger
    new_picks: list[dict[str, Any]] = field(default_factory=list)  # upcoming[] items
    settled: list[dict[str, Any]] = field(default_factory=list)  # paper bets settled now
    settled_mine: list[dict[str, Any]] = field(default_factory=list)  # user's bets settled now
    warnings: list[str] = field(default_factory=list)


def add_cups(
    state: dict[str, Any],
    settings: Settings,
    now: datetime,
    teams: dict[str, dict[str, Any]],
    *,
    download: bool = True,
) -> None:
    """Adds the Champions League forecasts (`state["cups"]`) and their clubs to `state`.

    Best effort: ESPN being down, or anything else going wrong here, never stops the league
    update; the cups block is simply missing (or built from the cached seasons)."""
    try:
        if download:
            download_cups(Path(settings.paths.data), now)
        cups, espn_teams = cups_block(Path(settings.paths.data), now)
    except Exception as exc:  # noqa: BLE001 - a side feature must not break the update
        log.warning("cups_failed", error=type(exc).__name__, detail=str(exc)[:200])
        return
    if not cups:
        return
    state["cups"] = cups
    for name, entry in cup_teams(espn_teams, teams).items():
        state["teams"].setdefault(name, entry)


def run_update(
    settings: Settings,
    *,
    offline: bool = False,
    demo: bool = False,
    out: Path = STATE_PATH,
    record: bool = True,
    now: datetime | None = None,
    league_name: str | None = None,
) -> UpdateResult:
    """The whole refresh. `offline` uses the files on disk; `demo` expects the synthetic
    league already in `settings.paths.data` and synthesises the next round of fixtures."""
    now = now or datetime.now(UTC)
    if not (offline or demo):
        download(settings)
        download_fixtures(settings)

    matches = load_matches(settings)
    if matches.empty:
        raise NoDataError(f"Немає результатів у {Path(settings.paths.data) / 'raw'}")
    fixtures = synthetic_fixtures(matches, now) if demo else load_fixtures(settings)

    warnings = []
    current = season_of(now.replace(tzinfo=None))
    if not demo and settings.data.last_season < current and current[:2] != "99":
        warnings.append(
            f"data.last_season = {settings.data.last_season}, а поточний сезон {current}. "
            "Результати поточного сезону не завантажуються, тож ставки не розрахуються. "
            "Оновіть config/settings.yaml."
        )

    ledger = Ledger.for_settings(settings)
    pending = {b["match_id"] for b in ledger.pending}
    my_pending = {b["match_id"] for b in ledger.my_pending}
    n_settled = ledger.settle(matches, now)
    n_mine = ledger.settle_mine(matches, now)
    if n_settled or n_mine:
        ledger.save()
    settled = [b for b in ledger.bets if b["match_id"] in pending and b["status"] in SETTLED]
    settled_mine = [
        b for b in ledger.my_bets if b["match_id"] in my_pending and b["status"] in SETTLED
    ]

    teams = load_teams()
    state = build_state(
        settings, matches, fixtures, teams, ledger=ledger, now=now, league_name=league_name
    )
    if not demo:
        add_cups(state, settings, now, teams, download=not offline)
    path = write_state(state, out)

    new_picks: list[dict[str, Any]] = []
    if record:
        known = {b["match_id"] for b in ledger.bets}
        if ledger.record_picks(state, now):
            ledger.save()
            new_ids = {b["match_id"] for b in ledger.bets} - known
            new_picks = [m for m in state["upcoming"] if m["match_id"] in new_ids]

    log.info(
        "update_done",
        upcoming=len(state["upcoming"]),
        new_picks=len(new_picks),
        settled=len(settled),
        settled_mine=len(settled_mine),
    )
    return UpdateResult(
        state=state,
        out=path,
        ledger=ledger,
        new_picks=new_picks,
        settled=settled,
        settled_mine=settled_mine,
        warnings=warnings,
    )

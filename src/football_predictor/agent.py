"""The bot's worker: runs the update pipeline, stores the user's marks, builds texts.

Everything here is blocking (downloads, pandas, file writes) and runs in a worker thread
under one lock, so a scheduled update, a /refresh and a mark from the Mini App never write
the ledger or state.json at the same time. Telegram messages go through `notify`, which must
be safe to call from a worker thread (see telegram.bot.make_notifier)."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from football_predictor.config import Settings
from football_predictor.export import STATE_PATH, load_teams, my_bets_block, teams_for, write_state
from football_predictor.log import get_logger
from football_predictor.paper import Ledger
from football_predictor.telegram import texts
from football_predictor.update import UpdateResult, run_update

log = get_logger(__name__)
_BOT_TOKEN = re.compile(r"bot\d+:[\w-]+")


def short_error(exc: BaseException, limit: int = 300) -> str:
    """One line for Telegram: no bot token, no stack trace."""
    text = _BOT_TOKEN.sub("bot***", f"{type(exc).__name__}: {exc}").replace("\n", " ")
    return text[:limit]


class Agent:
    def __init__(
        self,
        settings: Settings,
        notify: Callable[[str], None],
        *,
        state_path: Path = STATE_PATH,
        offline: bool = False,
        updater: Callable[..., UpdateResult] = run_update,
    ):
        self.s, self.notify, self.state_path = settings, notify, Path(state_path)
        self.offline, self.updater = offline, updater
        self.lock = threading.Lock()
        self._state: dict[str, Any] | None = None
        self._error_sent = False  # one Telegram message per outage, not one per attempt
        self._warned: set[str] = set()

    # --- state ---------------------------------------------------------------------------
    def current_state(self) -> dict[str, Any] | None:
        """The last state.json (from this run, or from disk after a restart)."""
        if self._state is None and self.state_path.exists():
            try:
                self._state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except ValueError:
                log.warning("state_unreadable", path=str(self.state_path))
        return self._state

    def ledger(self) -> Ledger:
        return Ledger.for_settings(self.s)

    # --- the update pipeline ---------------------------------------------------------------
    def update(self, reason: str = "schedule", *, notify: bool = True) -> UpdateResult | None:
        """Runs the pipeline. Sends a Telegram message only when there are new picks or newly
        settled bets. Never raises: a failure is logged and reported once per outage."""
        log.info("update_start", reason=reason)
        try:
            with self.lock:
                res = self.updater(self.s, offline=self.offline, out=self.state_path)
                self._state = res.state
        except Exception as exc:
            self.report_error("Оновлення даних", exc)
            return None
        if self._error_sent:
            self._error_sent = False
            self.send("✅ Оновлення даних знову працює.")
        for w in res.warnings:
            if w not in self._warned:
                self._warned.add(w)
                self.send(f"⚠️ {w}")
        if notify:
            text = self.update_message(res)
            if text:
                self.send(text)
        return res

    @staticmethod
    def update_message(res: UpdateResult) -> str | None:
        bankroll = res.ledger.current_bankroll if res.settled else None
        return texts.update_text(
            res.state, res.new_picks, res.settled, res.settled_mine, bankroll=bankroll
        )

    def report_error(self, what: str, exc: BaseException) -> None:
        log.exception("agent_error", what=what)
        if not self._error_sent:
            self._error_sent = True
            self.send(f"❌ {what} не вдалося: {short_error(exc)}\nСпробую знову за розкладом.")

    def send(self, text: str) -> None:
        try:
            self.notify(text)
        except Exception:  # a lost message must never stop the pipeline
            log.exception("notify_failed")

    # --- the user's marks from the Mini App ------------------------------------------------
    def mark(
        self,
        match_id: str,
        action: str,
        *,
        outcome: str | None = None,
        odds: float | None = None,
        stake: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Stores the decision in the ledger and refreshes `my_bets` in state.json without
        rerunning the model. Raises paper.MarkError (Ukrainian message) on bad input."""
        with self.lock:
            ledger = self.ledger()
            state = self.current_state() or {}
            match = next(
                (m for m in state.get("upcoming") or [] if m.get("match_id") == match_id), None
            )
            entry = ledger.mark(
                match_id, action, outcome=outcome, odds=odds, stake=stake, match=match, now=now
            )
            ledger.save()
            if state:
                self._state = self._with_my_bets(state, ledger)
                write_state(self._state, self.state_path)
            return entry

    @staticmethod
    def _with_my_bets(state: dict[str, Any], ledger: Ledger) -> dict[str, Any]:
        state = dict(state)
        block = my_bets_block(ledger)
        if block is None:
            state.pop("my_bets", None)
            return state
        state["my_bets"] = block
        teams = dict(state.get("teams") or {})
        missing = {b[k] for b in block["bets"] for k in ("home", "away")} - set(teams)
        if missing:
            teams.update(teams_for(missing, load_teams()))
            state["teams"] = teams
        return state

    # --- texts ---------------------------------------------------------------------------
    def picks_text(self) -> str:
        return texts.picks_text(self.current_state())

    def bank_text(self) -> str:
        with self.lock:
            return texts.bank_text(self.ledger())

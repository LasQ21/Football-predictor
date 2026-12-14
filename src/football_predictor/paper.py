"""Paper-trading ledger: the exporter's suggested bets, recorded and settled with VIRTUAL money.

Nothing here touches a bookmaker. A pick is recorded once (keyed by match_id) at the odds and
stake the Mini App showed; when the result appears in the downloaded results it is settled at
those recorded odds. The bankroll starts at `betting.initial_bankroll` and only moves by the
settled bets' pnl.

Storage: `<paths.data>/paper_ledger.json` (human-readable, written atomically):

    {"version": 1, "initial_bankroll": 1000, "created_at": "...Z",
     "bets": [{"match_id", "league", "season", "kickoff", "home", "away", "outcome",
               "p_model", "odds", "edge", "stake", "recorded_at", "status", ...settlement}]}

`status` is "pending", "won", "lost" or "void". Settlement adds home_goals, away_goals,
closing_odds, clv, pnl, settled_at; `bankroll_after` is recomputed for all settled bets in
kick-off order on every settle, so the ledger is the same whatever order results arrive in.

Postponed matches: football-data re-dates a rescheduled match, which changes its match_id.
A pending bet whose exact match_id never appears is settled against the same league/season/
home/away within 2 days of the recorded kick-off date (time-zone shifts), else, once the results
run at least 3 days past its kick-off, it is voided (stake refunded), as bookmakers do.

The user's own decisions ("Поставив" / "Пропустив" in the Mini App, sent through the relay)
live in a separate list, `my_bets`, so real stakes never mix with the virtual bankroll:

    "my_bets": [{"match_id", "league", "season", "kickoff", "home", "away",
                 "action": "placed" | "skipped", "outcome", "odds", "stake",
                 "status": "pending" | "skipped" | "won" | "lost" | "void",
                 "marked_at", "pick": {outcome, odds, stake} | null, ...settlement}]

A placed bet carries the user's real odds and stake and is settled like a paper bet (same
rescheduling and void rules) but has no bankroll chain: the app does not know the user's real
balance. A ledger file without `my_bets` (older format) loads with an empty list."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from football_predictor.config import Settings
from football_predictor.data.fixtures import iso_utc, kyiv_date
from football_predictor.log import get_logger
from football_predictor.model.market import SHARP_SOURCES

log = get_logger(__name__)

LEDGER_FILE = "paper_ledger.json"
SETTLED = ("won", "lost", "void")
MARK_ACTIONS = ("placed", "skipped", "undo")
MAX_USER_ODDS = 1000.0
MAX_USER_STAKE = 1_000_000.0
VOID_AFTER_DAYS = 3
RESCHEDULE_WINDOW_DAYS = 2


def ledger_path(settings: Settings) -> Path:
    return Path(settings.paths.data) / LEDGER_FILE


def _now_iso() -> str:
    return iso_utc(datetime.now(UTC))


def fair_close_odds(match: Mapping, outcome: str) -> float:
    """1 / de-vigged closing probability (Pinnacle, else Betfair Exchange, else market
    average), as in the backtest."""
    for src in SHARP_SOURCES:
        odds = np.array([match.get(f"close_{src}_{o}", np.nan) for o in "hda"], dtype=float)
        if np.all(np.isfinite(odds)) and np.all(odds > 1.0):
            inv = 1.0 / odds
            return float(inv.sum() / inv["hda".index(outcome)])
    return math.nan


def raw_close_odds(match: Mapping, outcome: str) -> float:
    """The closing price itself (with margin) from the first sharp source that has it."""
    for src in SHARP_SOURCES:
        v = match.get(f"close_{src}_{outcome}", np.nan)
        if v is not None and np.isfinite(v) and v > 1.0:
            return float(v)
    return math.nan


def _num(x: Any) -> float | None:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


class MarkError(ValueError):
    """A user's mark that cannot be stored (unknown match, bad odds, already settled...).
    The message is Ukrainian and is shown to the user."""


@dataclass
class Ledger:
    path: Path
    initial_bankroll: float
    bets: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = field(default_factory=_now_iso)
    my_bets: list[dict[str, Any]] = field(default_factory=list)  # the user's real decisions

    # --- persistence ---------------------------------------------------------------------
    @classmethod
    def load(cls, path: Path, initial_bankroll: float) -> Ledger:
        """Reads the ledger, or starts an empty one (not written until `save`)."""
        path = Path(path)
        if not path.exists():
            return cls(path=path, initial_bankroll=float(initial_bankroll))
        raw = json.loads(path.read_text(encoding="utf-8"))
        stored = float(raw.get("initial_bankroll", initial_bankroll))
        if stored != float(initial_bankroll):
            # The stored start is the truth: changing settings must not rewrite history.
            log.warning("ledger_initial_differs", stored=stored, settings=initial_bankroll)
        return cls(
            path=path,
            initial_bankroll=stored,
            bets=list(raw.get("bets") or []),
            created_at=raw.get("created_at") or _now_iso(),
            my_bets=list(raw.get("my_bets") or []),
        )

    @classmethod
    def for_settings(cls, settings: Settings) -> Ledger:
        return cls.load(ledger_path(settings), settings.betting.initial_bankroll)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {
            "version": 1,
            "note": "Virtual money only (paper trading). Written by football_predictor.paper.",
            "initial_bankroll": self.initial_bankroll,
            "created_at": self.created_at,
            "bets": sorted(self.bets, key=lambda b: (b["kickoff"], b["match_id"])),
        }
        if self.my_bets:
            body["my_bets"] = sorted(self.my_bets, key=lambda b: (b["kickoff"], b["match_id"]))
        tmp = self.path.with_suffix(".json.part")
        tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1, allow_nan=False), "utf-8")
        tmp.replace(self.path)

    # --- views ---------------------------------------------------------------------------
    @property
    def settled(self) -> list[dict[str, Any]]:
        return sorted(
            (b for b in self.bets if b.get("status") in SETTLED),
            key=lambda b: (b["kickoff"], b["match_id"]),
        )

    @property
    def pending(self) -> list[dict[str, Any]]:
        return [b for b in self.bets if b.get("status") == "pending"]

    def get(self, match_id: str) -> dict[str, Any] | None:
        return next((b for b in self.bets if b["match_id"] == match_id), None)

    @property
    def current_bankroll(self) -> float:
        return round(self.initial_bankroll + sum(b.get("pnl") or 0.0 for b in self.settled), 2)

    def curve(self) -> list[dict[str, Any]]:
        """Bankroll history for the app: one point per Kyiv calendar day with settled bets
        (end-of-day bankroll), preceded by the initial bankroll on the ledger's start day."""
        points: dict[str, float] = {}
        for b in self.settled:
            points[kyiv_date(b["kickoff"])] = b["bankroll_after"]
        start = kyiv_date(self.created_at)
        if points:
            start = min(start, min(points))
        out = [{"date": start, "bankroll": self.initial_bankroll}]
        for d in sorted(points):
            if d == start:
                out[0]["bankroll"] = points[d]
            else:
                out.append({"date": d, "bankroll": points[d]})
        return out

    @property
    def peak(self) -> float:
        return max([self.initial_bankroll] + [p["bankroll"] for p in self.curve()])

    # --- writes --------------------------------------------------------------------------
    def record_picks(self, state: Mapping[str, Any], now: datetime | None = None) -> int:
        """Stores every `upcoming[].pick` with a positive stake that is not in the ledger yet
        (idempotent by match_id) and kicks off after `now`. Returns how many were added."""
        now_ts = pd.Timestamp(now or datetime.now(UTC))
        now_ts = now_ts.tz_localize("UTC") if now_ts.tzinfo is None else now_ts
        league = (state.get("league") or {}).get("code")
        added = 0
        for m in state.get("upcoming") or []:
            pick = m.get("pick")
            if not pick or not (_num(pick.get("stake")) or 0) > 0:
                continue
            if self.get(m["match_id"]) is not None:
                continue
            if pd.Timestamp(m["kickoff"]) <= now_ts:
                continue
            o = pick["outcome"]
            self.bets.append(
                {
                    "match_id": m["match_id"],
                    "league": league or m["match_id"].split("-")[0],
                    "season": m["match_id"].split("-")[1],
                    "kickoff": m["kickoff"],
                    "home": m["home"],
                    "away": m["away"],
                    "outcome": o,
                    "p_model": (m.get("p_model") or {}).get(o),
                    "odds": float(pick["odds"]),
                    "edge": pick.get("edge"),
                    "stake": float(pick["stake"]),
                    "recorded_at": iso_utc(now_ts),
                    "status": "pending",
                }
            )
            added += 1
        if added:
            log.info("paper_picks_recorded", n=added)
        return added

    def settle(self, matches: pd.DataFrame, now: datetime | None = None) -> int:
        """Settles pending bets whose result is in `matches` (a Match frame). Returns the
        number newly settled (won/lost/void); recomputes `bankroll_after` for all."""
        if not self.pending:
            self._rechain()
            return 0
        newly = self._settle_items(self.pending, matches, now)
        self._rechain()
        if newly:
            log.info("paper_bets_settled", n=newly, bankroll=self.current_bankroll)
        return newly

    def _settle_items(self, items: list[dict], matches: pd.DataFrame, now) -> int:
        by_id = matches.set_index("match_id", drop=False) if len(matches) else None
        newly = 0
        for b in items:
            row = None
            if by_id is not None and b["match_id"] in by_id.index:
                row = by_id.loc[b["match_id"]]
                if isinstance(row, pd.DataFrame):
                    row = row.iloc[-1]
            elif by_id is not None:
                row = self._rescheduled(matches, b)
            if row is not None:
                self._settle_one(b, row, now)
                newly += 1
            elif self._should_void(matches, b):
                b.update(status="void", pnl=0.0, settled_at=iso_utc(now or datetime.now(UTC)))
                log.warning("paper_bet_void", match_id=b["match_id"])
                newly += 1
        return newly

    def _rescheduled(self, matches: pd.DataFrame, b: Mapping) -> pd.Series | None:
        day = pd.Timestamp(b["kickoff"][:10])
        cand = matches[
            (matches["league"] == b["league"])
            & (matches["home"] == b["home"])
            & (matches["away"] == b["away"])
            & ((matches["date"] - day).abs() <= pd.Timedelta(days=RESCHEDULE_WINDOW_DAYS))
        ]
        return cand.iloc[-1] if len(cand) else None

    def _should_void(self, matches: pd.DataFrame, b: Mapping) -> bool:
        if not len(matches):
            return False
        league = matches[matches["league"] == b["league"]]
        if not len(league):
            return False
        day = pd.Timestamp(b["kickoff"][:10])
        return league["date"].max() >= day + pd.Timedelta(days=VOID_AFTER_DAYS)

    def _settle_one(self, b: dict, row: Mapping, now: datetime | None) -> None:
        hg, ag = int(row["home_goals"]), int(row["away_goals"])
        actual = "h" if hg > ag else ("a" if hg < ag else "d")
        won = actual == b["outcome"]
        stake, odds = float(b["stake"]), float(b["odds"])
        fair = fair_close_odds(row, b["outcome"])
        b.update(
            status="won" if won else "lost",
            home_goals=hg,
            away_goals=ag,
            pnl=round(stake * (odds - 1.0), 2) if won else -stake,
            closing_odds=_num(raw_close_odds(row, b["outcome"])),
            clv=_num(odds / fair - 1.0) if math.isfinite(fair) else None,
            settled_at=iso_utc(now or datetime.now(UTC)),
        )

    def _rechain(self) -> None:
        bank = self.initial_bankroll
        for b in self.settled:
            bank = round(bank + (b.get("pnl") or 0.0), 2)
            b["bankroll_after"] = bank

    # --- the user's real decisions ------------------------------------------------------------
    def get_mine(self, match_id: str) -> dict[str, Any] | None:
        return next((b for b in self.my_bets if b["match_id"] == match_id), None)

    @property
    def my_pending(self) -> list[dict[str, Any]]:
        return [b for b in self.my_bets if b.get("status") == "pending"]

    def mark(
        self,
        match_id: str,
        action: str,
        *,
        outcome: str | None = None,
        odds: float | None = None,
        stake: float | None = None,
        match: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Stores the user's decision on a match: "placed" (a real bet at the user's odds and
        stake), "skipped", or "undo" (forget an unsettled decision). Re-marking replaces an
        unsettled decision; a settled one cannot change.

        `match` is the match's `upcoming[]` item from state.json (teams, kick-off, pick and
        market odds); without it the virtual bet on the same match supplies them. Missing
        outcome/odds/stake of a placed bet default to the virtual pick (odds: the market price
        of the chosen outcome if it differs from the pick's). Returns the stored entry (None
        after undo). Raises MarkError with a Ukrainian message."""
        if action not in MARK_ACTIONS:
            raise MarkError(f"Невідома дія: {action}")
        old = self.get_mine(match_id)
        if old is not None and old.get("status") in SETTLED:
            raise MarkError("Ця ставка вже розрахована, змінити її не можна.")
        if action == "undo":
            if old is not None:
                self.my_bets.remove(old)
                log.info("my_bet_undone", match_id=match_id)
            return None

        virtual = self.get(match_id)
        src = match or old or virtual
        if not src or not all(src.get(k) for k in ("home", "away", "kickoff")):
            raise MarkError("Матч не знайдено серед найближчих. Оновіть дані (/refresh).")
        pick = (match or {}).get("pick") if match else None
        if pick is None and virtual is not None:
            pick = {k: virtual.get(k) for k in ("outcome", "odds", "stake")}
        pick = {k: pick.get(k) for k in ("outcome", "odds", "stake")} if pick else None
        entry: dict[str, Any] = {
            "match_id": match_id,
            "league": src.get("league") or match_id.split("-")[0],
            "season": src.get("season") or match_id.split("-")[1],
            "kickoff": src["kickoff"],
            "home": src["home"],
            "away": src["away"],
            "action": action,
            "marked_at": iso_utc(now or datetime.now(UTC)),
            "pick": pick,
        }
        if action == "skipped":
            entry["status"] = "skipped"
        else:
            o = outcome or (pick or {}).get("outcome")
            if o not in ("h", "d", "a"):
                raise MarkError("Не вказано, на що ставка (П1, Х чи П2).")
            if odds is None:
                if pick and pick.get("outcome") == o:
                    odds = pick.get("odds")
                else:
                    odds = ((match or {}).get("market_odds") or {}).get(o)
            if stake is None and pick and pick.get("outcome") == o:
                stake = pick.get("stake")
            odds, stake = _num(odds), _num(stake)
            if odds is None or not 1.0 < odds <= MAX_USER_ODDS:
                raise MarkError("Коефіцієнт має бути числом більшим за 1.")
            if stake is None or not 0 < stake <= MAX_USER_STAKE:
                raise MarkError("Сума ставки має бути додатним числом.")
            entry.update(
                outcome=o,
                p_model=((match or {}).get("p_model") or {}).get(o),
                odds=round(odds, 3),
                stake=round(stake, 2),
                status="pending",
            )
        if old is not None:
            self.my_bets.remove(old)
        self.my_bets.append(entry)
        log.info("my_bet_marked", match_id=match_id, action=action)
        return entry

    def settle_mine(self, matches: pd.DataFrame, now: datetime | None = None) -> int:
        """Settles the user's placed bets whose result arrived (same rules as `settle`).
        Returns the number newly settled. No bankroll chain: real balances are not known."""
        newly = self._settle_items(self.my_pending, matches, now)
        if newly:
            log.info("my_bets_settled", n=newly)
        return newly

    def my_summary(self) -> dict[str, Any]:
        """Totals of the user's real bets (void bets count as neither staked nor settled)."""
        placed = [b for b in self.my_bets if b.get("action") == "placed"]
        graded = [b for b in placed if b.get("status") in ("won", "lost")]
        pending = [b for b in placed if b.get("status") == "pending"]
        staked = round(sum(float(b["stake"]) for b in graded), 2)
        profit = round(sum(float(b.get("pnl") or 0.0) for b in graded), 2)
        return {
            "n_placed": len(placed),
            "n_skipped": sum(b.get("action") == "skipped" for b in self.my_bets),
            "n_settled": len(graded),
            "n_won": sum(b["status"] == "won" for b in graded),
            "n_lost": sum(b["status"] == "lost" for b in graded),
            "n_void": sum(b.get("status") == "void" for b in placed),
            "n_pending": len(pending),
            "pending_stake": round(sum(float(b["stake"]) for b in pending), 2),
            "staked": staked,
            "profit": profit,
            "roi": round(profit / staked, 4) if staked > 0 else None,
        }


def record_picks(state: Mapping[str, Any], ledger: Ledger, now: datetime | None = None) -> int:
    """Module-level shortcut: `ledger.record_picks(state)` and save."""
    n = ledger.record_picks(state, now)
    ledger.save()
    return n


def settle(matches: pd.DataFrame, ledger: Ledger, now: datetime | None = None) -> int:
    """Module-level shortcut: `ledger.settle(matches)` and save."""
    n = ledger.settle(matches, now)
    ledger.save()
    return n

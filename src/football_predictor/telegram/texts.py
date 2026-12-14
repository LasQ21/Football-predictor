"""Ukrainian message texts for the bot: short, plain, Kyiv times, virtual money labelled."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from football_predictor.data.fixtures import kyiv_time

OUT = {"h": "П1", "d": "Х", "a": "П2"}
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "нд")
VIRTUAL = "віртуальний банк"
NOT_ADVICE = "Це не порада робити ставки."
MAX_LINES = 15


def when(iso: str) -> str:
    """ "сб 20.12 17:00" in Kyiv time."""
    t = kyiv_time(iso)
    return f"{WEEKDAYS[t.weekday()]} {t:%d.%m %H:%M}"


def money(x: Any, sign: bool = False) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return "—"
    text = f"{v:+,.2f}" if sign else f"{v:,.2f}"
    if text.endswith(".00"):
        text = text[:-3]
    return text.replace(",", " ") + " грн"


def pct(x: Any) -> str:
    try:
        return f"{float(x) * 100:+.1f}%"
    except (TypeError, ValueError):
        return "—"


def team(state: Mapping | None, name: str) -> str:
    t = ((state or {}).get("teams") or {}).get(name) or {}
    return t.get("name_uk") or name


def match_name(state: Mapping | None, m: Mapping) -> str:
    return f"{team(state, m['home'])} – {team(state, m['away'])}"


def pick_line(state: Mapping | None, m: Mapping) -> str:
    p = m["pick"]
    edge = f" (перевага {pct(p['edge'])})" if p.get("edge") is not None else ""
    return (
        f"• {when(m['kickoff'])} — {match_name(state, m)}: {OUT[p['outcome']]} "
        f"@ {float(p['odds']):.2f}, {money(p['stake'])}{edge}"
    )


def settled_line(state: Mapping | None, b: Mapping) -> str:
    if b.get("status") == "void":
        return f"• {match_name(state, b)}: матч не відбувся, ставку повернено"
    score = ""
    if b.get("home_goals") is not None:
        score = f" {b['home_goals']}:{b['away_goals']}"
    mark = "✅" if b.get("status") == "won" else "❌"
    return (
        f"{mark} {match_name(state, b)}{score}, {OUT[b['outcome']]} @ {float(b['odds']):.2f}: "
        f"{money(b.get('pnl'), sign=True)}"
    )


def _cap(lines: list[str]) -> list[str]:
    if len(lines) <= MAX_LINES:
        return lines
    return lines[:MAX_LINES] + [f"…і ще {len(lines) - MAX_LINES}"]


def picks_text(state: Mapping | None) -> str:
    if not state:
        return "Даних ще немає. Надішліть /refresh."
    picks = [m for m in state.get("upcoming") or [] if m.get("pick")]
    if not picks:
        n = len(state.get("upcoming") or [])
        return (
            f"Зараз ставок-підказок немає ({n} матчів попереду): модель не бачить переваги "
            "над букмекером."
        )
    picks.sort(key=lambda m: m["kickoff"])
    lines = [f"Ставки-підказки ({VIRTUAL}):", *_cap([pick_line(state, m) for m in picks])]
    lines.append(f"Час київський. {NOT_ADVICE}")
    return "\n".join(lines)


def bank_text(ledger: Any) -> str:
    """Paper bankroll from the ledger (not from state.json, which shows the backtest until the
    first paper bet settles), plus the user's real bets."""
    settled = [b for b in ledger.settled if b["status"] in ("won", "lost")]
    staked = sum(float(b["stake"]) for b in settled)
    profit = sum(float(b.get("pnl") or 0) for b in settled)
    lines = [
        f"Віртуальний банк: {money(ledger.current_bankroll)} (старт "
        f"{money(ledger.initial_bankroll)}, пік {money(ledger.peak)})",
    ]
    if settled:
        won = sum(b["status"] == "won" for b in settled)
        lines.append(
            f"Розраховано: {len(settled)} (виграно {won}), прибуток {money(profit, sign=True)}, "
            f"ROI {pct(profit / staked) if staked else '—'}"
        )
    else:
        lines.append("Розрахованих паперових ставок ще немає.")
    if ledger.pending:
        stake = sum(float(b["stake"]) for b in ledger.pending)
        lines.append(f"Очікують результату: {len(ledger.pending)} ({money(stake)})")
    m = ledger.my_summary()
    if m["n_placed"]:
        lines.append("")
        lines.append(
            f"Мої реальні ставки: {m['n_placed']}, розраховано {m['n_settled']} "
            f"(виграно {m['n_won']}), прибуток {money(m['profit'], sign=True)}, "
            f"ROI {pct(m['roi']) if m['roi'] is not None else '—'}"
        )
        if m["n_pending"]:
            lines.append(f"Очікують: {m['n_pending']} ({money(m['pending_stake'])})")
    elif m["n_skipped"]:
        lines.append("")
        lines.append(f"Мої реальні ставки: немає (пропущено матчів: {m['n_skipped']})")
    return "\n".join(lines)


def update_text(
    state: Mapping | None,
    new_picks: Iterable[Mapping],
    settled: Iterable[Mapping],
    settled_mine: Iterable[Mapping],
    bankroll: float | None = None,
) -> str | None:
    """The message after an update, or None when there is nothing new (no spam)."""
    new_picks, settled, settled_mine = list(new_picks), list(settled), list(settled_mine)
    if not (new_picks or settled or settled_mine):
        return None
    parts = []
    if new_picks:
        lines = [pick_line(state, m) for m in sorted(new_picks, key=lambda m: m["kickoff"])]
        parts.append("\n".join([f"🆕 Нові ставки-підказки ({VIRTUAL}):", *_cap(lines)]))
    if settled:
        lines = [settled_line(state, b) for b in settled]
        tail = f"\nВіртуальний банк: {money(bankroll)}" if bankroll is not None else ""
        parts.append("\n".join([f"Розраховано ({VIRTUAL}):", *_cap(lines)]) + tail)
    if settled_mine:
        lines = [settled_line(state, b) for b in settled_mine]
        parts.append("\n".join(["Мої реальні ставки:", *_cap(lines)]))
    if new_picks:
        parts.append(f"Час київський. {NOT_ADVICE}")
    return "\n\n".join(parts)

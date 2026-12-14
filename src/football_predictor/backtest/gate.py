"""Go/no-go gate for paper trading.

Thresholds are fixed in config before the first backtest; this module only checks them. Every
criterion must hold; a NaN metric (e.g. no bets, no closing odds) counts as a failure, because
"we could not measure it" is not evidence of an edge."""

from __future__ import annotations

import math

from football_predictor.config import GateConfig


def _ok(flag: bool) -> str:
    return "✅" if flag else "❌"


def _num(x) -> float:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return math.nan
    return x


def _pct(x: float) -> str:
    return "н/д" if math.isnan(x) else f"{x:+.2%}"


def check_gate(summary: dict, cfg: GateConfig) -> tuple[bool, list[str]]:
    """Returns (passed, reasons): one human-readable Ukrainian line per criterion."""
    n_raw = _num(summary.get("n_bets", 0))
    n = 0 if math.isnan(n_raw) else int(n_raw)
    roi = _num(summary.get("roi"))
    clv = _num(summary.get("mean_clv"))
    dd = _num(summary.get("max_drawdown"))

    checks = [
        (n >= cfg.min_bets, f"Ставок: {n} (потрібно ≥ {cfg.min_bets})"),
        (
            not math.isnan(roi) and roi > cfg.min_roi,
            f"ROI: {_pct(roi)} (потрібно > {cfg.min_roi:.2%})",
        ),
        (
            not math.isnan(clv) and clv > cfg.min_mean_clv,
            f"Середній CLV: {_pct(clv)} (потрібно > {cfg.min_mean_clv:.2%})",
        ),
        (
            not math.isnan(dd) and dd <= cfg.max_drawdown,
            "Макс. просідання: "
            + ("н/д" if math.isnan(dd) else f"{dd:.2%}")
            + f" (потрібно ≤ {cfg.max_drawdown:.2%})",
        ),
    ]
    reasons = [f"{_ok(flag)} {text}" for flag, text in checks]
    return all(flag for flag, _ in checks), reasons

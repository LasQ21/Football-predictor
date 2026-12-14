"""Markdown backtest report (Ukrainian) plus an equity-curve PNG.

The report records the exact settings used next to the results, so a number in it can always
be traced back to the configuration that produced it."""

from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path

import pandas as pd
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from football_predictor.backtest.engine import BacktestResult

OUTCOME_UA = {"H": "П1", "D": "Х", "A": "П2"}


def _fmt(x, kind: str = "num") -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "н/д"
    if kind == "pct":
        return f"{x:+.2%}"
    if kind == "pct0":
        return f"{x:.2%}"
    if kind == "uah":
        return f"{x:,.0f} грн".replace(",", " ")
    if isinstance(x, float):
        return f"{x:.4f}"
    return str(x)


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


def _metrics_table(model_metrics: dict) -> str:
    """Accepts {row: {metric: value}} (e.g. model/market/base rate x log_loss/brier) or a flat
    {metric: value} dict."""
    if not model_metrics:
        return "_Метрики моделі не передано._"
    if all(isinstance(v, dict) for v in model_metrics.values()):
        cols = list(dict.fromkeys(k for v in model_metrics.values() for k in v))
        rows = [[str(name)] + [_fmt(v.get(c)) for c in cols] for name, v in model_metrics.items()]
        return _table(["Джерело ймовірностей", *cols], rows)
    return _table(["Метрика", "Значення"], [[str(k), _fmt(v)] for k, v in model_metrics.items()])


def _settings_block(settings) -> str:
    dump = settings.model_dump(mode="json") if hasattr(settings, "model_dump") else dict(settings)
    dump.pop("paths", None)  # machine-specific, not part of the experiment
    lines = []
    for section, values in dump.items():
        if isinstance(values, dict):
            lines.append(f"{section}:")
            lines += [f"  {k}: {v}" for k, v in values.items()]
        else:
            lines.append(f"{section}: {values}")
    return "```yaml\n" + "\n".join(lines) + "\n```"


def _bets_table(bets: pd.DataFrame) -> str:
    rows = [
        [
            f"{b.date:%Y-%m-%d}",
            f"{b.home} – {b.away}",
            OUTCOME_UA.get(b.outcome, b.outcome),
            OUTCOME_UA.get(b.result, b.result),
            f"{b.p_model:.3f}",
            f"{b.odds:.2f}",
            _fmt(b.stake, "uah"),
            _fmt(b.pnl, "uah"),
            _fmt(b.clv, "pct"),
        ]
        for b in bets.itertuples()
    ]
    return _table(
        ["Дата", "Матч", "Ставка", "Результат", "p моделі", "Коеф.", "Сума", "P&L", "CLV"], rows
    )


def min_stake_note(s: dict) -> str | None:
    """ "з <date> пропущено N ставок (сезони ...)" when Kelly stakes fell below min_stake."""
    n = int(s.get("min_stake_skipped") or 0)
    if not n:
        return None
    seasons = ", ".join(s.get("min_stake_seasons") or [])
    return f"з {s.get('min_stake_since')} пропущено {n} {_bets_word(n)} (сезони {seasons})"


def _bets_word(n: int) -> str:
    """Ukrainian plural of "ставка": 1 ставку, 2–4 ставки, 5+ ставок (11–14 → ставок)."""
    if n % 10 == 1 and n % 100 != 11:
        return "ставку"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "ставки"
    return "ставок"


def _flat_block(flat: dict | None) -> str:
    if not flat:
        return "_Немає даних._"
    lo, hi = flat.get("roi_ci90", (math.nan, math.nan))
    rows = [
        ["Ставок", str(flat["n_bets"])],
        ["Прибуток, одиниць", _fmt(flat["profit"], "num") if flat["n_bets"] else "н/д"],
        ["ROI", _fmt(flat["roi"], "pct")],
        ["ROI, 90% бутстреп-інтервал", f"{_fmt(lo, 'pct')} … {_fmt(hi, 'pct')}"],
        ["Середній CLV", _fmt(flat["mean_clv"], "pct")],
        ["Частка ставок з CLV > 0", _fmt(flat.get("share_clv_positive"), "pct0")],
    ]
    note = (
        "Кожен вибір стратегії (ті самі фільтри й тижневий ліміт) ставиться на 1 одиницю, без "
        "банку, мінімальної ставки та зупинок: оцінка не залежить від того, чи вистачило банку."
    )
    return note + "\n\n" + _table(["Показник", "Значення"], rows)


def _equity_png(result: BacktestResult, initial: float, path: Path) -> None:
    # Agg canvas on a bare Figure: headless, and no global pyplot/backend state is touched.
    fig = Figure(figsize=(10, 4.5), dpi=110)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot()
    eq = result.equity
    if len(eq):
        ax.plot(eq.index, eq.to_numpy(), color="#1f5fa8", linewidth=1.4, label="Банк")
        ax.plot(
            eq.index,
            eq.cummax().clip(lower=initial),
            color="#999999",
            linewidth=0.8,
            linestyle="--",
            label="Пік",
        )
    ax.axhline(initial, color="#cc3333", linewidth=0.8, linestyle=":", label="Початковий банк")
    ax.set_title("Крива банку (бектест)")
    ax.set_ylabel("грн")
    ax.grid(alpha=0.3)
    ax.legend(loc="best", frameon=False)
    fig.tight_layout()
    fig.savefig(path)


def write_report(
    result: BacktestResult,
    gate_ok: bool,
    gate_reasons: list[str],
    model_metrics: dict,
    settings,
    out_dir: Path,
) -> Path:
    """Writes `backtest_<timestamp>.md` and `.png` into `out_dir`; returns the markdown path."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    stem = f"backtest_{now:%Y-%m-%d_%H%M%S}"
    png = out_dir / f"{stem}.png"
    md = out_dir / f"{stem}.md"

    s = result.summary
    initial = s.get("initial_bankroll", 1000.0)
    _equity_png(result, initial, png)

    lo, hi = s.get("roi_ci90", (math.nan, math.nan))
    summary_rows = [
        ["Ставок", str(s["n_bets"])],
        ["Поставлено", _fmt(s["staked"], "uah")],
        ["Прибуток", _fmt(s["profit"], "uah")],
        ["ROI", _fmt(s["roi"], "pct")],
        ["ROI, 90% бутстреп-інтервал", f"{_fmt(lo, 'pct')} … {_fmt(hi, 'pct')}"],
        ["Середній CLV", _fmt(s["mean_clv"], "pct")],
        ["Частка ставок з CLV > 0", _fmt(s.get("share_clv_positive"), "pct0")],
        ["Макс. просідання", _fmt(s["max_drawdown"], "pct0")],
        ["Початковий банк", _fmt(initial, "uah")],
        ["Кінцевий банк", _fmt(s["final_bankroll"], "uah")],
    ]
    killed = s.get("killed_seasons") or []
    if killed:
        summary_rows.append(["Зупинки через просідання (сезони)", ", ".join(killed)])
    starved = min_stake_note(s)
    if starved:
        summary_rows.append(["Банк замалий для мінімальної ставки", starved])

    by_season = s["by_season"]
    flat = s.get("flat")
    flat_season = flat["by_season"] if flat else None

    def _flat_cells(season) -> list[str]:
        if flat_season is None:
            return []
        if season not in flat_season.index:
            return ["0", "н/д"]
        r = flat_season.loc[season]
        return [str(int(r["n_bets"])), _fmt(r["roi"], "pct")]

    season_rows = [
        [
            str(season),
            str(int(r.n_bets)),
            _fmt(r.staked, "uah"),
            _fmt(r.profit, "uah"),
            _fmt(r.roi, "pct"),
            *_flat_cells(season),
        ]
        for season, r in by_season.iterrows()
    ]
    season_header = ["Сезон", "Ставок", "Поставлено", "Прибуток", "ROI"]
    if flat_season is not None:
        season_header += ["Фікс.: ставок", "Фікс.: ROI"]

    bets = result.bets
    top = bets.nlargest(5, "pnl") if len(bets) else bets
    bottom = bets.nsmallest(5, "pnl") if len(bets) else bets

    verdict = (
        "**✅ ПРОЙДЕНО** — модель варта паперової торгівлі."
        if gate_ok
        else "**❌ НЕ ПРОЙДЕНО** — модель не варта паперової торгівлі."
    )
    parts = [
        "# Звіт бектесту",
        f"Дата: {now:%Y-%m-%d %H:%M}",
        "Усі суми віртуальні (грн). Бектест — історична симуляція, не гарантія майбутнього.",
        "## Вердикт гейту",
        verdict,
        "\n".join(f"- {r}" for r in gate_reasons),
        "## Якість ймовірностей (log-loss, менше — краще)",
        _metrics_table(model_metrics),
        "## Підсумок",
        _table(["Показник", "Значення"], summary_rows),
        f"![Крива банку]({png.name})",
        "## На фіксованих ставках (1 одиниця на кожен вибір)",
        _flat_block(flat),
        "## По сезонах",
        _table(season_header, season_rows) if season_rows else "_Немає сезонів._",
        "## Топ-5 найкращих ставок",
        _bets_table(top) if len(top) else "_Ставок немає._",
        "## Топ-5 найгірших ставок",
        _bets_table(bottom) if len(bottom) else "_Ставок немає._",
        "## Налаштування",
        _settings_block(settings),
    ]
    md.write_text("\n\n".join(parts) + "\n", encoding="utf-8")
    return md

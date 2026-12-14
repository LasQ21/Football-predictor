"""Run the walk-forward backtest and write a report.

Usage: uv run scripts/backtest.py [--model {elo,dixon_coles,blend}] [--bet-odds {avg,max,b365}]
                                  [--demo]

--demo reads synthetic data from data_demo/ (make it with `uv run scripts/make_demo_data.py`)
and writes its report to data_demo/reports/, so demo numbers never mix with real ones."""

from __future__ import annotations

import argparse
import math
import sys

from football_predictor.backtest.report import min_stake_note
from football_predictor.config import ROOT, load_settings
from football_predictor.log import setup_logging
from football_predictor.pipeline import NoDataError, run

DEMO_DIR = ROOT / "data_demo"
MODEL_UA = {
    "elo": "Elo",
    "dixon_coles": "Dixon-Coles",
    "blend": "Бленд (Elo + DC)",
    "market": "Ринок (закриття)",
    "base_rate": "Базова частота",
}


def _pct(x: float) -> str:
    return "н/д" if x is None or math.isnan(x) else f"{x:+.2%}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--model", choices=["elo", "dixon_coles", "blend"], help="override model.use"
    )
    parser.add_argument(
        "--bet-odds", choices=["avg", "max", "b365"], help="override betting.bet_odds"
    )
    parser.add_argument("--demo", action="store_true", help="use synthetic data from data_demo/")
    args = parser.parse_args()

    settings = load_settings()
    if args.model:
        settings.model.use = args.model
    if args.bet_odds:
        settings.betting.bet_odds = args.bet_odds
    if args.demo:
        settings.paths.data = DEMO_DIR
        settings.paths.reports = DEMO_DIR / "reports"
    setup_logging(settings.paths.logs)

    raw_dir = settings.paths.data / "raw"
    if not any(raw_dir.glob("*/*.csv")):
        hint = (
            "uv run scripts/make_demo_data.py" if args.demo else "uv run scripts/download_data.py"
        )
        print(f"Немає даних у {raw_dir}. Спершу запустіть: {hint}", file=sys.stderr)
        return 1
    try:
        result, gate_ok, reasons, metrics, report_path = run(settings)
    except NoDataError:
        print(f"У {raw_dir} не знайдено жодного матчу. Перевірте CSV-файли.", file=sys.stderr)
        return 1

    s = result.summary
    lo, hi = s["roi_ci90"]
    title = "ДЕМО (синтетичні дані)" if args.demo else "Бектест"
    print()
    print(
        f"=== {title}: модель {MODEL_UA[settings.model.use]}, "
        f"коефіцієнти {settings.betting.bet_odds} ==="
    )
    print("Гейт: " + ("✅ ПРОЙДЕНО" if gate_ok else "❌ НЕ ПРОЙДЕНО"))
    for r in reasons:
        print(f"  {r}")
    print()
    print(f"Ставок:            {s['n_bets']}")
    print(f"ROI:               {_pct(s['roi'])}  (90% ДІ {_pct(lo)} … {_pct(hi)})")
    print(f"Середній CLV:      {_pct(s['mean_clv'])}")
    print(f"Макс. просідання:  {s['max_drawdown']:.2%}")
    print(f"Банк:              {s['initial_bankroll']:.0f} → {s['final_bankroll']:.0f} грн")
    if s.get("killed_seasons"):
        print(f"Зупинки (сезони):  {', '.join(s['killed_seasons'])}")
    starved = min_stake_note(s)
    if starved:
        print(f"Банк замалий для мінімальної ставки: {starved}")
    flat = s.get("flat")
    if flat:
        flo, fhi = flat["roi_ci90"]
        print()
        print("На фіксованих ставках (1 одиниця на кожен вибір, без банку й зупинок):")
        print(f"  Ставок:          {flat['n_bets']}")
        print(f"  ROI:             {_pct(flat['roi'])}  (90% ДІ {_pct(flo)} … {_pct(fhi)})")
        print(f"  Середній CLV:    {_pct(flat['mean_clv'])}")
        cells = [
            f"{season} {_pct(r.roi):>8} ({int(r.n_bets):>3})"
            for season, r in flat["by_season"].iterrows()
        ]
        print("  По сезонах (ROI, ставок):")
        for i in range(0, len(cells), 4):
            print("    " + "   ".join(cells[i : i + 4]))
    print()
    n_common = metrics.attrs.get("n_common", 0)
    print(f"Якість ймовірностей на {n_common} спільних матчах (менше — краще):")
    print(f"  {'джерело':<20} {'log-loss':>9} {'Brier':>8}")
    for name, r in metrics.iterrows():
        mark = " ◀" if name == settings.model.use else ""
        print(f"  {MODEL_UA.get(name, name):<20} {r.log_loss:>9.4f} {r.brier:>8.4f}{mark}")
    print()
    print(f"Звіт: {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

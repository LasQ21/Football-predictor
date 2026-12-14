"""Refresh the Mini App's data: results + fixtures -> settle paper bets -> state.json -> new picks.

Usage: uv run scripts/update_webapp.py [--offline] [--demo] [--out PATH] [--no-record]

Steps:
1. download results (configured seasons) and fixtures.csv from football-data.co.uk
   (skipped with --offline: the files already on disk are used);
2. settle pending paper bets (virtual money) and the bets you marked as placed in the app;
3. build state.json (format: webapp/DATA_FORMAT.md) and write it to --out
   (default webapp/data/state.json);
4. record the new suggested picks in the paper ledger (<paths.data>/paper_ledger.json),
   unless --no-record.

--demo uses the synthetic league in data_demo/ (created with make_demo_data.py if missing),
synthesises a fake next round of fixtures, never downloads, and keeps its ledger in data_demo/,
so the whole flow runs offline without touching real data."""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

from football_predictor.config import ROOT, load_settings
from football_predictor.export import STATE_PATH
from football_predictor.log import get_logger, setup_logging
from football_predictor.update import NoDataError, run_update

DEMO_DIR = ROOT / "data_demo"
log = get_logger("update_webapp")


def _make_demo_data(out: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "make_demo_data", ROOT / "scripts" / "make_demo_data.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.write_demo_data(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--offline", action="store_true", help="do not download anything")
    parser.add_argument("--demo", action="store_true", help="synthetic data from data_demo/")
    parser.add_argument("--out", type=Path, default=STATE_PATH, help="where to write state.json")
    parser.add_argument(
        "--no-record", action="store_true", help="do not add new picks to the paper ledger"
    )
    args = parser.parse_args(argv)

    settings = load_settings()
    if args.demo:
        settings.paths.data = DEMO_DIR
        settings.paths.reports = DEMO_DIR / "reports"
    setup_logging(settings.paths.logs)

    if args.demo and not any((DEMO_DIR / "raw").glob("*/*.csv")):
        _make_demo_data(DEMO_DIR)

    try:
        res = run_update(
            settings,
            offline=args.offline,
            demo=args.demo,
            out=args.out,
            record=not args.no_record,
            league_name="Демо-ліга (синтетичні дані)" if args.demo else None,
        )
    except NoDataError as exc:
        hint = "uv run scripts/download_data.py" if not args.demo else "make_demo_data.py"
        print(f"{exc}. Спершу: {hint}", file=sys.stderr)
        return 1
    for w in res.warnings:
        print(f"Увага: {w}", file=sys.stderr)

    state, ledger = res.state, res.ledger
    picks = [m for m in state["upcoming"] if m.get("pick")]
    print(f"state.json: {res.out}")
    print(
        f"Режим: {state['mode']}; матчів попереду: {len(state['upcoming'])}; "
        f"ставок-підказок: {len(picks)} (нових у журналі: {len(res.new_picks)}); "
        f"розраховано зараз: {len(res.settled)}"
    )
    print(
        f"Віртуальний банк (журнал): {ledger.current_bankroll:.2f} грн; "
        f"очікують результату: {len(ledger.pending)}"
    )
    if ledger.my_bets:
        m = ledger.my_summary()
        print(
            f"Мої реальні ставки: {m['n_placed']} (розраховано {m['n_settled']}, "
            f"прибуток {m['profit']:+.2f} грн, очікують {m['n_pending']})"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

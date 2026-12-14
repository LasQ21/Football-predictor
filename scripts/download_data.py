"""Download football-data.co.uk CSVs for the configured leagues/seasons and summarise them.

Usage: uv run python scripts/download_data.py [--force]"""

from __future__ import annotations

import argparse

from football_predictor.config import get_settings
from football_predictor.data.football_data import download, load_matches
from football_predictor.log import setup_logging


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="re-download every season")
    args = parser.parse_args()

    settings = get_settings()
    setup_logging(settings.paths.logs)
    paths = download(settings, force=args.force)
    print(f"{len(paths)} season files on disk")

    matches = load_matches(settings)
    if matches.empty:
        print("no matches parsed")
        return
    odds = ["odds_avg_h", "odds_avg_d", "odds_avg_a"]
    close = ["close_pin_h", "close_pin_d", "close_pin_a"]
    bfe_close = ["close_bfe_h", "close_bfe_d", "close_bfe_a"]
    summary = (
        matches.assign(
            has_avg=matches[odds].notna().all(axis=1),
            has_pin_close=matches[close].notna().all(axis=1),
            has_bfe_close=matches[bfe_close].notna().all(axis=1),
        )
        .groupby(["league", "season"])
        .agg(
            matches=("match_id", "size"),
            avg_odds=("has_avg", "mean"),
            pin_close=("has_pin_close", "mean"),
            bfe_close=("has_bfe_close", "mean"),
        )
    )
    pct = "{:.0%}".format
    print(summary.to_string(formatters={"avg_odds": pct, "pin_close": pct, "bfe_close": pct}))
    print(f"total: {len(matches)} matches")


if __name__ == "__main__":
    main()

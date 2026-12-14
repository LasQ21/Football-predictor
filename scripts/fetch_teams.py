"""Fetch club metadata and crest URLs from football-data.org into config/teams_api.yaml.

Usage: uv run python scripts/fetch_teams.py [--season 2025 ...]

Needs FOOTBALL_DATA_API_KEY in .env (free: https://www.football-data.org/client/register).
Team names are taken from the downloaded CSVs (run scripts/download_data.py first)."""

from __future__ import annotations

import argparse
import sys

from football_predictor.config import get_settings
from football_predictor.data.teams_api import (
    TEAMS_API_PATH,
    MissingApiKeyError,
    get_api_key,
    update_teams_file,
)
from football_predictor.log import setup_logging


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--season",
        type=int,
        action="append",
        metavar="YEAR",
        help="season start year, e.g. 2024 for 2024/25 (repeatable; default: current season)",
    )
    args = parser.parse_args()

    settings = get_settings()
    setup_logging(settings.paths.logs)
    try:
        api_key = get_api_key()
    except MissingApiKeyError as exc:
        print(exc, file=sys.stderr)
        sys.exit(2)

    result = update_teams_file(
        settings.data.leagues,
        TEAMS_API_PATH,
        seasons=args.season or [None],
        data_dir=settings.paths.data,
        api_key=api_key,
    )

    print(f"Записано: {result.path}")
    print(f"Зіставлено: {len(result.matched)}")
    for csv_name, api_name in sorted(result.matched.items()):
        print(f"  {csv_name:<20} -> {api_name}")
    if result.unmatched:
        print(f"Не зіставлено: {len(result.unmatched)} (див. лог; додайте в ALIASES за потреби)")
        for league, csv_name in result.unmatched:
            print(f"  [{league}] {csv_name}")
    if result.failed:
        print(f"Помилка завантаження для ліг: {', '.join(result.failed)}", file=sys.stderr)
    if not result.matched and not result.unmatched:
        print(
            "Немає назв команд з CSV — спершу запустіть: uv run python scripts/download_data.py",
            file=sys.stderr,
        )
    if result.failed:
        sys.exit(1)


if __name__ == "__main__":
    main()

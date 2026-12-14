"""Write a synthetic league as football-data.co.uk-style CSVs, for offline smoke tests.

Usage: uv run scripts/make_demo_data.py [--out data_demo] [--seasons 7] [--teams 20] [--seed N]

Files land in `<out>/raw/E0/{season}.csv` with the raw column names the parser reads (Date as
dd/mm/yyyy, HomeTeam, AwayTeam, FTHG, FTAG, FTR, B365/PS/Max/Avg pre-match and closing odds),
so `scripts/backtest.py --demo` runs the real pipeline end to end without the internet.

The league: goals are Poisson from team attack/defence strengths that drift between seasons;
the bottom 3 are relegated and replaced by weaker newcomers each summer. Closing odds are the
true probabilities plus a margin (sharp market); pre-match odds carry extra log-odds noise, so
a good model has a small, real edge over them. The first season has no closing-odds columns,
like football-data files before 2019/20. Nothing here is real data."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import poisson

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data_demo"

TOWNS = [
    "Ashford", "Blackmoor", "Brookvale", "Castleton", "Dunmore", "Eastwick", "Fairhaven",
    "Glenbrook", "Harrowgate", "Ironbridge", "Kingsport", "Lakeside", "Millbrook", "Northam",
    "Oakridge", "Portwell", "Queensbury", "Redcliffe", "Stonebridge", "Thornbury", "Upton",
    "Westvale", "Whitecross", "Yarmouth", "Ravenhill", "Elmstead", "Foxton", "Greywater",
    "Hollowell", "Larkfield",
]  # fmt: skip

# Individual bookmakers before the match: (log-odds noise sd, margin). Avg/Max are derived
# from them like football-data's market average / best price.
BOOKS = {"B365": (0.12, 0.060), "PS": (0.05, 0.025), "X1": (0.12, 0.065), "X2": (0.12, 0.070)}
# At the close prices have converged to the truth (sharp market); only margins differ.
CLOSE_MARGIN = {"B365C": 0.050, "PSC": 0.020, "X1C": 0.055, "X2C": 0.060}


def true_1x2(lam_h: float, lam_a: float, max_goals: int = 10) -> np.ndarray:
    g = np.arange(max_goals + 1)
    m = np.outer(poisson.pmf(g, lam_h), poisson.pmf(g, lam_a))
    return np.array([np.tril(m, -1).sum(), np.trace(m), np.triu(m, 1).sum()])


def season_codes(first_start_year: int, n: int) -> list[str]:
    years = range(first_start_year, first_start_year + n)
    return [f"{y % 100:02d}{(y + 1) % 100:02d}" for y in years]


def round_robin(n: int, rng: np.random.Generator) -> list[list[tuple[int, int]]]:
    """Double round robin (circle method): 2(n-1) rounds, everyone plays once per round."""
    idx = list(rng.permutation(n))
    rounds = []
    for r in range(n - 1):
        pairs = [(idx[i], idx[n - 1 - i]) for i in range(n // 2)]
        rounds.append([(a, b) if (r + k) % 2 == 0 else (b, a) for k, (a, b) in enumerate(pairs)])
        idx = [idx[0], idx[-1], *idx[1:-1]]
    second = [[(b, a) for a, b in rnd] for rnd in rounds]
    return rounds + second


def _book_odds(p: np.ndarray, noise: float, margin: float, rng: np.random.Generator) -> np.ndarray:
    q = p.copy()
    if noise > 0:
        q = np.exp(np.log(q) + rng.normal(0, noise, 3))
        q /= q.sum()
    return np.round(1.0 / (q * (1.0 + margin)), 2)


def _add_market(row: dict, books: dict[str, np.ndarray], tag: str) -> None:
    """B365 and PS columns, plus Avg (mean) and Max (best) across all books; tag "C" = close."""
    for name in ("B365", "PS"):
        for o, v in zip("HDA", books[name], strict=True):
            row[f"{name}{tag}{o}"] = f"{v:.2f}"
    stack = np.stack(list(books.values()))
    for name, agg in (("Max", stack.max(axis=0)), ("Avg", stack.mean(axis=0))):
        for o, v in zip("HDA", agg, strict=True):
            row[f"{name}{tag}{o}"] = f"{v:.2f}"


def write_demo_data(
    out_dir: Path = DEFAULT_OUT,
    *,
    n_seasons: int = 7,
    n_teams: int = 20,
    first_start_year: int = 2018,
    seed: int = 20261214,
    league: str = "E0",
) -> list[Path]:
    """Writes one CSV per season; returns their paths."""
    if n_teams % 2 or n_teams < 4:
        raise ValueError("n_teams must be even and >= 4")
    rng = np.random.default_rng(seed)
    pool = len(TOWNS)
    attack = rng.normal(0, 0.25, pool)
    defence = rng.normal(0, 0.25, pool)
    in_league = list(range(n_teams))
    home_adv, base = 0.25, 0.15

    paths = []
    for s_idx, season in enumerate(season_codes(first_start_year, n_seasons)):
        has_close = s_idx > 0
        start = pd.Timestamp(first_start_year + s_idx, 8, 10)
        start += pd.Timedelta(days=(5 - start.day_of_week) % 7)  # first Saturday
        points = dict.fromkeys(in_league, 0)
        rows = []
        for r, rnd in enumerate(round_robin(n_teams, rng)):
            for hi, ai in rnd:
                h, a = in_league[hi], in_league[ai]
                date = start + pd.Timedelta(days=7 * r + int(rng.choice([0, 0, 1, 2])))
                lam_h = float(np.exp(base + home_adv + attack[h] + defence[a]))
                lam_a = float(np.exp(base + attack[a] + defence[h]))
                hg, ag = int(rng.poisson(lam_h)), int(rng.poisson(lam_a))
                points[h] += 3 if hg > ag else (1 if hg == ag else 0)
                points[a] += 3 if ag > hg else (1 if hg == ag else 0)
                p = true_1x2(lam_h, lam_a)
                row = {
                    "Div": league,
                    "Date": f"{date:%d/%m/%Y}",
                    "HomeTeam": TOWNS[h],
                    "AwayTeam": TOWNS[a],
                    "FTHG": hg,
                    "FTAG": ag,
                    "FTR": "H" if hg > ag else ("A" if ag > hg else "D"),
                }
                _add_market(row, {b: _book_odds(p, *nm, rng) for b, nm in BOOKS.items()}, "")
                if has_close:
                    close = {b[:-1]: _book_odds(p, 0.0, m, rng) for b, m in CLOSE_MARGIN.items()}
                    _add_market(row, close, "C")
                rows.append(row)

        rows.sort(key=lambda x: (pd.to_datetime(x["Date"], dayfirst=True), x["HomeTeam"]))
        path = Path(out_dir) / "raw" / league / f"{season}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        paths.append(path)

        # Summer: strengths drift; bottom 3 go down, 3 weaker outsiders come up.
        attack += rng.normal(0, 0.05, pool)
        defence += rng.normal(0, 0.05, pool)
        table = sorted(in_league, key=lambda t: points[t])
        relegated = set(table[:3])
        outside = [t for t in range(pool) if t not in in_league]
        promoted = list(rng.choice(outside, size=3, replace=False))
        for t in promoted:
            attack[t] = rng.normal(-0.2, 0.1)
            defence[t] = rng.normal(0.2, 0.1)
        in_league = [t for t in in_league if t not in relegated] + [int(t) for t in promoted]
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output data directory")
    parser.add_argument("--seasons", type=int, default=7)
    parser.add_argument("--teams", type=int, default=20)
    parser.add_argument("--seed", type=int, default=20261214)
    args = parser.parse_args()
    paths = write_demo_data(args.out, n_seasons=args.seasons, n_teams=args.teams, seed=args.seed)
    print(f"Синтетичні дані: {len(paths)} сезонів у {args.out / 'raw'}")
    for p in paths:
        print(f"  {p.relative_to(args.out)}")


if __name__ == "__main__":
    main()

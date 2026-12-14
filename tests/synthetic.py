"""Synthetic league in the Match-frame format of CONTRACT.md, for tests (the real data source
is not reachable from CI-like sandboxes). Goals are Poisson from known team strengths, so models
can be checked against the truth; odds are the true 1X2 probabilities plus a bookmaker margin."""

from __future__ import annotations

import numpy as np
import pandas as pd
from scipy.stats import poisson

OUTCOMES = ("h", "d", "a")


def true_1x2(lam_h: float, lam_a: float, max_goals: int = 10) -> tuple[float, float, float]:
    g = np.arange(max_goals + 1)
    m = np.outer(poisson.pmf(g, lam_h), poisson.pmf(g, lam_a))
    return float(np.tril(m, -1).sum()), float(np.trace(m)), float(np.triu(m, 1).sum())


def make_league(
    n_teams: int = 20,
    seasons: tuple[str, ...] = ("2021", "2122", "2223"),
    home_adv: float = 0.25,
    margin: float = 0.06,
    noise: float = 0.0,
    seed: int = 0,
    league: str = "E0",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Returns (matches, truth). truth has match_id and true p_h, p_d, p_a.

    `noise` > 0 makes the bookmaker's probabilities wrong by that much (log-odds noise), so a
    model that knows the truth has a real edge."""
    rng = np.random.default_rng(seed)
    teams = [f"Team{i:02d}" for i in range(n_teams)]
    attack = rng.normal(0, 0.3, n_teams)
    defence = rng.normal(0, 0.3, n_teams)
    attack -= attack.mean()
    defence -= defence.mean()

    rows, truth = [], []
    for s_idx, season in enumerate(seasons):
        start = pd.Timestamp(2000 + int(season[:2]), 8, 10)
        fixtures = [(h, a) for h in range(n_teams) for a in range(n_teams) if h != a]
        rng.shuffle(fixtures)
        per_week = n_teams // 2
        for i, (h, a) in enumerate(fixtures):
            date = start + pd.Timedelta(days=7 * (i // per_week) + int(rng.integers(0, 3)))
            lam_h = float(np.exp(0.2 + home_adv + attack[h] + defence[a]))
            lam_a = float(np.exp(0.2 + attack[a] + defence[h]))
            hg, ag = int(rng.poisson(lam_h)), int(rng.poisson(lam_a))
            p = np.array(true_1x2(lam_h, lam_a))
            book = p.copy()
            if noise > 0:
                book = np.exp(np.log(book) + rng.normal(0, noise, 3))
                book /= book.sum()
            odds = 1 / (book * (1 + margin))
            close = 1 / (p * (1 + margin / 3))  # sharp close: closer to truth, smaller margin
            mid = f"{league}-{season}-{date:%Y%m%d}-{teams[h]}-{teams[a]}"
            row = {
                "match_id": mid,
                "league": league,
                "season": season,
                "date": date,
                "home": teams[h],
                "away": teams[a],
                "home_goals": hg,
                "away_goals": ag,
                "result": "H" if hg > ag else ("A" if ag > hg else "D"),
            }
            for src in ("avg", "max", "b365", "pin"):
                for j, o in enumerate(OUTCOMES):
                    bump = 1.03 if src == "max" else 1.0
                    row[f"odds_{src}_{o}"] = float(odds[j] * bump)
                    row[f"close_{src}_{o}"] = float(close[j] * bump)
            rows.append(row)
            truth.append({"match_id": mid, "p_h": p[0], "p_d": p[1], "p_a": p[2]})
        del s_idx
    matches = pd.DataFrame(rows).sort_values(["date", "home"]).reset_index(drop=True)
    truth_df = pd.DataFrame(truth).set_index("match_id").loc[matches["match_id"]]
    truth_df.index = matches.index
    return matches, truth_df

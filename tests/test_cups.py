"""ESPN parsing, the cup cache and the Champions League block (no network)."""

from __future__ import annotations

import httpx
import numpy as np
import pandas as pd
import pytest

from football_predictor.cups import cups_block, next_round
from football_predictor.data.espn import (
    cache_path,
    download_cups,
    load_cup_matches,
    parse_scoreboard,
    season_code,
    season_start_year,
)
from football_predictor.export import cup_teams, load_teams

NOW = pd.Timestamp("2026-12-14T12:00:00Z")


def event(
    home,
    away,
    date,
    *,
    state="post",
    completed=True,
    hs=None,
    as_=None,
    stage="league-phase",
    year=2026,
    neutral=False,
):
    def side(name, ha, score):
        return {
            "homeAway": ha,
            "score": None if score is None else str(score),
            "team": {
                "displayName": name,
                "abbreviation": name[:3].upper(),
                "color": "aa0000",
                "logo": f"https://a.espncdn.com/i/teamlogos/soccer/500/{len(name)}.png",
            },
        }

    return {
        "date": date,
        "season": {"year": year, "slug": stage},
        "competitions": [
            {
                "date": date,
                "neutralSite": neutral,
                "status": {"type": {"state": state, "completed": completed}},
                "competitors": [side(home, "home", hs), side(away, "away", as_)],
            }
        ],
    }


def test_season_codes():
    assert season_code(2026) == "2627" and season_code(1999) == "9900"
    assert season_start_year(pd.Timestamp("2026-12-14")) == 2026
    assert season_start_year(pd.Timestamp("2027-03-01")) == 2026
    assert season_start_year(pd.Timestamp("2026-07-01")) == 2026


def test_parse_scoreboard():
    payload = {
        "events": [
            event("Real Betis", "Como", "2026-12-09T17:45Z", hs=0, as_=0),
            event("Arsenal", "Inter Milan", "2027-01-20T20:00Z", state="pre", completed=False),
            event("PSV", "Monaco", "2026-11-05T20:00Z", state="post", completed=False),  # off
            event(
                "Final A", "Final B", "2027-05-29T19:00Z", hs=2, as_=1, neutral=True, stage="final"
            ),  # fmt: skip
            {"competitions": [{"competitors": []}]},
        ]
    }
    df = parse_scoreboard(payload, "UCL")
    assert len(df) == 3
    betis = df.iloc[0]
    assert betis["match_id"] == "UCL-2627-20261209-Real Betis-Como"
    assert betis["finished"] and betis["result"] == "D" and betis["home_goals"] == 0
    assert betis["kickoff"] == pd.Timestamp("2026-12-09T17:45Z")
    assert betis["date"] == pd.Timestamp("2026-12-09")
    nxt = df[df["home"] == "Arsenal"].iloc[0]
    assert not nxt["finished"] and np.isnan(nxt["home_goals"]) and nxt["result"] == ""
    fin = df[df["stage"] == "final"].iloc[0]
    assert fin["neutral"] and fin["result"] == "H"
    assert betis["home_logo"].startswith("https://") and betis["home_color"] == "aa0000"


def _history(n_teams=40, seasons=(2023, 2024, 2025, 2026), seed=1):
    rng = np.random.default_rng(seed)
    teams = [f"Club {i:02d}" for i in range(n_teams)]
    strength = np.linspace(0.6, -0.6, n_teams)
    events = {y: [] for y in seasons}
    for y in seasons:
        start = pd.Timestamp(f"{y}-09-01T19:00Z")
        for k in range(150):
            h, a = rng.choice(n_teams, 2, replace=False)
            when = start + pd.Timedelta(days=2 * k)
            if when >= NOW:
                continue
            hg = rng.poisson(np.exp(0.3 + strength[h] - strength[a] / 2))
            ag = rng.poisson(np.exp(0.1 + strength[a] - strength[h] / 2))
            events[y].append(event(teams[h], teams[a], when.strftime("%Y-%m-%dT%H:%MZ"), hs=hg,
                                   as_=ag, year=y))  # fmt: skip
    # next matchday: Tuesday and Wednesday, plus one a month later (next round)
    for i, day in enumerate(["2027-01-19T20:00Z", "2027-01-20T17:45Z", "2027-02-17T20:00Z"]):
        events[2026].append(event(teams[i], teams[-1 - i], day, state="pre", completed=False))
    return [e for y in seasons for e in events[y]], teams


def _client(events):
    def handler(request: httpx.Request) -> httpx.Response:
        slug = request.url.path.split("/")[-2]
        year = request.url.params["dates"]
        assert len(year) == 4  # ESPN serves one calendar year per request
        if slug != "uefa.champions":
            return httpx.Response(200, json={"events": []})
        return httpx.Response(200, json={"events": [e for e in events if e["date"][:4] == year]})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_download_caches_and_cups_block(tmp_path):
    events, teams = _history()
    legacy = tmp_path / "espn" / "UCL" / "2627.csv"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("match_id\n")
    paths = download_cups(tmp_path, NOW, seasons_back=2, client=_client(events))
    assert cache_path(tmp_path, "UCL", 2026) in paths
    assert cache_path(tmp_path, "UCL", 2027) in paths  # the coming fixtures
    assert cache_path(tmp_path, "UCL", 2024).exists() and not legacy.exists()
    m = load_cup_matches(tmp_path)
    assert m["finished"].sum() > 300 and (~m["finished"]).sum() == 3
    assert str(m["kickoff"].dtype) == "datetime64[ns, UTC]"

    rnd = next_round(m, "UCL", NOW)
    assert len(rnd) == 2  # the February match is a later round

    cups, espn_teams = cups_block(tmp_path, NOW)
    assert [c["code"] for c in cups] == ["UCL"]
    ucl = cups[0]
    assert ucl["name"] == "Ліга чемпіонів" and ucl["season"] == "2627"
    assert len(ucl["upcoming"]) == 2
    top = ucl["upcoming"][0]  # strongest club at home against the weakest
    assert sum(top["p_model"].values()) == pytest.approx(1.0, abs=1e-9)
    assert top["p_model"]["h"] > 0.6
    assert top["stage"] == "Загальний етап"
    assert len(top["score_grid"]) == 6 and top["markets"]["totals"]["2.5"]["over"] > 0
    assert top["exp_goals"]["home"] > top["exp_goals"]["away"]
    assert set(espn_teams) == {teams[0], teams[-1], teams[1], teams[-2]}
    entry = espn_teams[teams[0]]
    assert entry["colors"] == ["#AA0000", "#FFFFFF"] and len(entry["code"]) == 3

    # a later failed download keeps the cache
    def down(request):
        return httpx.Response(503)

    download_cups(tmp_path, NOW, seasons_back=2, client=httpx.Client(
        transport=httpx.MockTransport(down)))  # fmt: skip
    assert len(load_cup_matches(tmp_path)) == len(m)


def test_cups_block_empty_without_data(tmp_path):
    assert cups_block(tmp_path, NOW) == ([], {})


def test_cup_teams_reuse_league_display_data():
    merged = load_teams()
    espn = {
        "Arsenal": {"code": "ARS", "name_uk": "Arsenal", "colors": ["#AA0000", "#FFFFFF"]},
        "Manchester City": {
            "code": "MAN",
            "name_uk": "Manchester City",
            "colors": ["#6CABDD", "#FFFFFF"],
            "crest_url": "https://a.espncdn.com/x.png",
        },  # fmt: skip
        "Galatasaray": {"code": "GAL", "name_uk": "Galatasaray", "colors": ["#FF0000", "#FFFFFF"]},
    }
    out = cup_teams(espn, merged)
    assert out["Arsenal"]["name_uk"] == "Арсенал"
    assert out["Manchester City"]["name_uk"] == "Манчестер Сіті"
    assert out["Galatasaray"]["name_uk"] == "Galatasaray"


def test_add_cups_from_cache_and_failure(tmp_path, monkeypatch):
    from football_predictor import update
    from football_predictor.config import PathsConfig, Settings

    events, teams = _history()
    download_cups(tmp_path, NOW, seasons_back=2, client=_client(events))
    settings = Settings(paths=PathsConfig(data=tmp_path))
    state = {"teams": {teams[0]: {"name_uk": "kept"}}}
    update.add_cups(state, settings, NOW.to_pydatetime(), load_teams(), download=False)
    assert state["cups"][0]["code"] == "UCL"
    assert state["teams"][teams[0]] == {"name_uk": "kept"}  # league data wins
    assert teams[-1] in state["teams"]

    def boom(*args, **kwargs):
        raise RuntimeError("espn down")

    monkeypatch.setattr(update, "cups_block", boom)
    state = {"teams": {}}
    update.add_cups(state, settings, NOW.to_pydatetime(), load_teams(), download=False)
    assert "cups" not in state and state["teams"] == {}

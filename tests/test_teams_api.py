"""football-data.org teams client: parsing, name matching, retries. No real network."""

from __future__ import annotations

import httpx
import pytest
import yaml
from structlog.testing import capture_logs

from football_predictor.data import teams_api
from football_predictor.data.teams_api import (
    MissingApiKeyError,
    Secrets,
    TeamsApiError,
    fetch_competition_teams,
    get_api_key,
    match_team,
    normalise,
    parse_teams,
    update_teams_file,
)


def _team(id_: int, name: str, short: str, tla: str, colors: str = "Red / White") -> dict:
    return {
        "area": {"id": 2072, "name": "England", "code": "ENG"},
        "id": id_,
        "name": name,
        "shortName": short,
        "tla": tla,
        "crest": f"https://example.test/crests/{id_}.png",
        "address": "Somewhere",
        "website": "http://example.test",
        "founded": 1900,
        "clubColors": colors,
        "venue": "Some Stadium",
        "runningCompetitions": [],
        "coach": {"id": 1, "name": "Someone"},
        "squad": [],
        "staff": [],
        "lastUpdated": "2025-08-01T00:00:00Z",
    }


# Same shape as GET /v4/competitions/PL/teams (more clubs than one season, on purpose),
# plus a distractor that shares a word with a CSV name.
PL_TEAMS = [
    _team(57, "Arsenal FC", "Arsenal", "ARS"),
    _team(58, "Aston Villa FC", "Aston Villa", "AVL", "Claret / Sky Blue"),
    _team(61, "Chelsea FC", "Chelsea", "CHE", "Royal Blue / White"),
    _team(62, "Everton FC", "Everton", "EVE", "Blue / White"),
    _team(63, "Fulham FC", "Fulham", "FUL", "White / Black"),
    _team(64, "Liverpool FC", "Liverpool", "LIV"),
    _team(65, "Manchester City FC", "Man City", "MCI", "Sky Blue / White"),
    _team(66, "Manchester United FC", "Man United", "MUN"),
    _team(67, "Newcastle United FC", "Newcastle", "NEW", "Black / White"),
    _team(71, "Sunderland AFC", "Sunderland", "SUN"),
    _team(73, "Tottenham Hotspur FC", "Tottenham", "TOT", "Navy Blue / White"),
    _team(76, "Wolverhampton Wanderers FC", "Wolverhampton", "WOL", "Black / Gold"),
    _team(328, "Burnley FC", "Burnley", "BUR", "Claret / Sky Blue"),
    _team(338, "Leicester City FC", "Leicester City", "LEI", "Blue / White"),
    _team(340, "Southampton FC", "Southampton", "SOU"),
    _team(341, "Leeds United FC", "Leeds United", "LEE", "White"),
    _team(345, "Sheffield Wednesday FC", "Sheffield Wed", "SHW", "Blue / White"),
    _team(349, "Ipswich Town FC", "Ipswich Town", "IPS", "Blue / White"),
    _team(351, "Nottingham Forest FC", "Nottingham", "NOT", "Red / White"),
    _team(354, "Crystal Palace FC", "Crystal Palace", "CRY", "Red / Blue"),
    _team(356, "Sheffield United FC", "Sheffield Utd", "SHE", "Red / White / Black"),
    _team(389, "Luton Town FC", "Luton Town", "LUT", "Orange / White"),
    _team(397, "Brighton & Hove Albion FC", "Brighton Hove", "BHA", "Blue / White"),
    _team(402, "Brentford FC", "Brentford", "BRE", "Red / White / Black"),
    _team(563, "West Ham United FC", "West Ham", "WHU", "Claret / Sky Blue"),
    _team(1044, "AFC Bournemouth", "Bournemouth", "BOU", "Red / Black"),
]
PL_PAYLOAD = {
    "count": len(PL_TEAMS),
    "filters": {"season": "2025"},
    "competition": {"id": 2021, "name": "Premier League", "code": "PL", "type": "LEAGUE"},
    "season": {"id": 2403, "startDate": "2025-08-15", "endDate": "2026-05-24"},
    "teams": PL_TEAMS,
}

EXPECTED = {
    "Man United": 66,
    "Man City": 65,
    "Nott'm Forest": 351,
    "Wolves": 76,
    "Newcastle": 67,
    "Tottenham": 73,
    "Brighton": 397,
    "West Ham": 563,
    "Sheffield United": 356,
    "Luton": 389,
    "Leicester": 338,
    "Ipswich": 349,
    "Leeds": 341,
    "Burnley": 328,
    "Sunderland": 71,
    "Bournemouth": 1044,
    "Brentford": 402,
    "Fulham": 63,
    "Crystal Palace": 354,
    "Everton": 62,
    "Aston Villa": 58,
    "Arsenal": 57,
    "Chelsea": 61,
    "Liverpool": 64,
    "Southampton": 340,
}


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


class _Sleeps(list):
    def __call__(self, seconds: float) -> None:
        self.append(seconds)


# --- parsing / fetching ------------------------------------------------------------------


def test_parse_teams_keeps_only_used_fields():
    teams = parse_teams(PL_PAYLOAD)
    assert len(teams) == len(PL_TEAMS)
    assert teams[0] == {
        "id": 57,
        "name": "Arsenal FC",
        "shortName": "Arsenal",
        "tla": "ARS",
        "crest": "https://example.test/crests/57.png",
        "clubColors": "Red / White",
    }
    assert parse_teams({"teams": [{"id": None, "name": "x"}, {"id": 1}]}) == []
    assert parse_teams({}) == []


def test_fetch_sends_key_path_and_season():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=PL_PAYLOAD)

    with _client(handler) as client:
        teams = fetch_competition_teams("PL", 2025, client, api_key="k123")
    assert len(teams) == len(PL_TEAMS)
    req = seen[0]
    assert req.url.host == "api.football-data.org"
    assert req.url.path == "/v4/competitions/PL/teams"
    assert req.url.params["season"] == "2025"
    assert req.headers["X-Auth-Token"] == "k123"

    with _client(handler) as client:
        fetch_competition_teams("PD", None, client, api_key="k123")
    assert "season" not in seen[1].url.params
    assert seen[1].url.path == "/v4/competitions/PD/teams"


@pytest.mark.parametrize(
    ("headers", "expected_wait"),
    [({"Retry-After": "7"}, 8.0), ({"X-RequestCounter-Reset": "12"}, 13.0), ({}, 60.0)],
)
def test_fetch_retries_once_on_429(headers, expected_wait):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers=headers, json={"message": "slow down"})
        return httpx.Response(200, json=PL_PAYLOAD)

    sleeps = _Sleeps()
    with _client(handler) as client:
        teams = fetch_competition_teams("PL", client=client, api_key="k", sleep=sleeps)
    assert len(calls) == 2
    assert sleeps == [expected_wait]
    assert len(teams) == len(PL_TEAMS)


def test_fetch_gives_up_after_second_429_and_on_client_errors():
    def always_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "1"}, json={"message": "limit"})

    with _client(always_429) as client, pytest.raises(TeamsApiError, match="429"):
        fetch_competition_teams("PL", client=client, api_key="k", sleep=_Sleeps())

    calls = []

    def forbidden(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(403, json={"message": "restricted resource"})

    with _client(forbidden) as client, pytest.raises(TeamsApiError, match="restricted"):
        fetch_competition_teams("CL", client=client, api_key="k", sleep=_Sleeps())
    assert len(calls) == 1  # 4xx other than 429 is not retried


# --- key ---------------------------------------------------------------------------------


def test_missing_key_error_explains_where_to_get_one(monkeypatch):
    monkeypatch.delenv("FOOTBALL_DATA_API_KEY", raising=False)
    with pytest.raises(MissingApiKeyError) as exc:
        get_api_key(Secrets(_env_file=None))
    msg = str(exc.value)
    assert "football-data.org/client/register" in msg
    assert "FOOTBALL_DATA_API_KEY" in msg
    assert ".env" in msg

    monkeypatch.setenv("FOOTBALL_DATA_API_KEY", "")
    with pytest.raises(MissingApiKeyError):
        get_api_key(Secrets(_env_file=None))


def test_key_from_env_and_dotenv(monkeypatch, tmp_path):
    monkeypatch.setenv("FOOTBALL_DATA_API_KEY", " abc ")
    assert get_api_key(Secrets(_env_file=None)) == "abc"

    monkeypatch.delenv("FOOTBALL_DATA_API_KEY")
    env = tmp_path / ".env"
    env.write_text("# comment\nFOOTBALL_DATA_API_KEY=fromfile\n", encoding="utf-8")
    assert get_api_key(Secrets(_env_file=env)) == "fromfile"


def test_update_without_key_fails_before_any_request(monkeypatch, tmp_path):
    monkeypatch.setattr(teams_api, "Secrets", lambda: Secrets(_env_file=None))
    monkeypatch.delenv("FOOTBALL_DATA_API_KEY", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request expected")

    with _client(handler) as client, pytest.raises(MissingApiKeyError):
        update_teams_file(["E0"], tmp_path / "t.yaml", names={"E0": ["Arsenal"]}, client=client)
    assert not (tmp_path / "t.yaml").exists()


# --- matching ----------------------------------------------------------------------------


def test_normalise():
    assert normalise("Brighton & Hove Albion FC") == "brighton and hove albion"
    assert normalise("AFC Bournemouth") == "bournemouth"
    assert normalise("1. FC Köln") == "koln"
    assert normalise("Nott'm Forest") == "nott m forest"


@pytest.mark.parametrize(("csv_name", "api_id"), sorted(EXPECTED.items()))
def test_all_known_csv_names_match(csv_name, api_id):
    m = match_team(csv_name, parse_teams(PL_PAYLOAD))
    assert m.team is not None, csv_name
    assert m.team["id"] == api_id


def test_fuzzy_match_and_threshold():
    teams = parse_teams(PL_PAYLOAD)
    m = match_team("Crystal Palce", teams)  # typo, not in the alias table
    assert m.method == "fuzzy" and m.team["id"] == 354
    # Ambiguous: both Sheffield clubs start with the word -> no guess.
    assert match_team("Sheffield", teams).team is None
    # Nothing close.
    m = match_team("Atlantis Rovers", teams)
    assert m.team is None and m.score < teams_api.MATCH_THRESHOLD
    # Alias known but club absent from this payload (relegated): not fuzzy-guessed.
    assert match_team("Hull", teams).team is None


# --- teams_api.yaml ----------------------------------------------------------------------


def test_update_teams_file_writes_merges_and_logs_unmatched(tmp_path):
    path = tmp_path / "config" / "teams_api.yaml"
    path.parent.mkdir()
    old_hull = {
        "api_id": 322,
        "api_name": "Hull City AFC",
        "tla": "HUL",
        "crest_url": "https://example.test/crests/322.png",
        "club_colors": "Amber / Black",
    }
    path.write_text(
        yaml.safe_dump({"teams": {"Hull": old_hull, "Arsenal": {"api_id": 0}}}), encoding="utf-8"
    )

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/PL/teams"):
            return httpx.Response(200, json=PL_PAYLOAD)
        return httpx.Response(
            200, json={"teams": [_team(86, "Real Madrid CF", "Real Madrid", "RMA")]}
        )

    names = {"E0": [*EXPECTED, "Hull", "Atlantis Rovers"], "SP1": ["Real Madrid"]}
    sleeps = _Sleeps()
    with capture_logs() as logs, _client(handler) as client:
        result = update_teams_file(
            ["E0", "SP1", "XX"], path, names=names, client=client, api_key="k", sleep=sleeps
        )

    assert [r.url.path for r in requests] == [
        "/v4/competitions/PL/teams",
        "/v4/competitions/PD/teams",
    ]
    assert sleeps == [teams_api.REQUEST_PAUSE]  # paced between requests, not before the first
    assert set(result.matched) == {*EXPECTED, "Real Madrid"}
    assert result.unmatched == [("E0", "Hull"), ("E0", "Atlantis Rovers")]
    assert result.failed == ["XX"]

    unmatched_logs = [e for e in logs if e["event"] == "team_unmatched"]
    assert {e["name"] for e in unmatched_logs} == {"Hull", "Atlantis Rovers"}
    assert all(e["log_level"] == "warning" for e in unmatched_logs)
    assert any(e["event"] == "league_not_supported" and e["league"] == "XX" for e in logs)

    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Written by scripts/fetch_teams.py")
    teams = yaml.safe_load(text)["teams"]
    assert teams["Man United"] == {
        "api_id": 66,
        "api_name": "Manchester United FC",
        "tla": "MUN",
        "crest_url": "https://example.test/crests/66.png",
        "club_colors": "Red / White",
    }
    assert teams["Arsenal"]["api_id"] == 57  # stale entry refreshed
    assert teams["Hull"] == old_hull  # unmatched now, earlier data kept
    assert teams["Real Madrid"]["api_id"] == 86
    assert "Atlantis Rovers" not in teams
    assert not list(path.parent.glob("*.part"))


def test_update_teams_file_survives_failed_league(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/PD/teams"):
            return httpx.Response(403, json={"message": "restricted"})
        return httpx.Response(200, json=PL_PAYLOAD)

    names = {"E0": ["Arsenal"], "SP1": ["Barcelona"]}
    with _client(handler) as client:
        result = update_teams_file(
            ["SP1", "E0"],
            tmp_path / "t.yaml",
            names=names,
            client=client,
            api_key="k",
            sleep=_Sleeps(),
        )
    assert result.failed == ["SP1"]
    assert result.matched == {"Arsenal": "Arsenal FC"}
    assert list(yaml.safe_load((tmp_path / "t.yaml").read_text())["teams"]) == ["Arsenal"]


def test_update_reads_names_from_csvs_and_merges_seasons(tmp_path):
    league_dir = tmp_path / "data" / "raw" / "E0"
    league_dir.mkdir(parents=True)
    header = "Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n"
    (league_dir / "2324.csv").write_text(header + "E0,12/08/2023,Luton,Burnley,1,2,A\n")
    (league_dir / "2425.csv").write_text(header + "E0,17/08/2024,Ipswich,Liverpool,0,2,A\n")

    by_season = {"2023": PL_TEAMS[:10] + [t for t in PL_TEAMS if t["id"] in (389, 328)]}

    def handler(request: httpx.Request) -> httpx.Response:
        season = request.url.params.get("season")
        teams = by_season.get(season, PL_TEAMS)
        return httpx.Response(200, json={"teams": teams})

    with _client(handler) as client:
        latest = update_teams_file(
            ["E0"], tmp_path / "a.yaml", data_dir=tmp_path / "data", client=client, api_key="k"
        )
        both = update_teams_file(
            ["E0"],
            tmp_path / "b.yaml",
            seasons=[2023, 2024],
            data_dir=tmp_path / "data",
            client=client,
            api_key="k",
            sleep=_Sleeps(),
        )
    assert set(latest.matched) == {"Ipswich", "Liverpool"}  # latest CSV only
    assert set(both.matched) == {"Luton", "Burnley", "Ipswich", "Liverpool"}

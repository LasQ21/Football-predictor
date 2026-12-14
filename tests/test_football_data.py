"""Data layer: football-data.co.uk CSV quirks -> Match frame (CONTRACT.md). No real network."""

from __future__ import annotations

import io
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

from football_predictor.config import DataConfig, PathsConfig, Settings
from football_predictor.data.football_data import (
    CLOSE_COLUMNS,
    COLUMNS,
    ODDS_COLUMNS,
    csv_url,
    download,
    load_matches,
    parse_csv,
    raw_path,
    seasons_between,
)

# 2012/13-style: Betbrain aggregates, Pinnacle pre-match only, two-digit years, latin-1.
OLD_CSV = (
    "Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,B365H,B365D,B365A,PSH,PSD,PSA,"
    "BbAvH,BbAvD,BbAvA,BbMxH,BbMxD,BbMxA\n"
    "SP1,19/08/12,Celta,Málaga,0,1,A,2.10,3.30,3.60,2.15,3.40,3.70,2.05,3.25,3.50,2.20,3.50,3.80\n"
    "SP1,18/08/12,Mallorca,Espanol,2,1,H,abc,3.30,1.00,2.00,3.20,4.00,1.95,3.10,3.90,2.10,3.40,4.20\n"
    "SP1,18/08/12,Barcelona,Real Sociedad,5,1,H,1.20,6.00,13.0,1.22,6.50,14.0,1.19,6.10,12.5,"
    "1.25,7.00,15.0\n"
    "SP1,20/08/12,Sevilla,Getafe,,,,1.80,3.50,4.50,1.85,3.60,4.70,1.78,3.45,4.40,1.90,3.70,4.90\n"
).encode("latin-1")

# 2024/25-style: Avg/Max, closing odds, four-digit years, utf-8 with BOM, trailing empty
# columns in header and rows, a whitespace-padded name and a trailing all-empty row.
NEW_CSV = (
    "\ufeffDiv,Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,FTR,B365H,B365D,B365A,PSH,PSD,PSA,"
    "MaxH,MaxD,MaxA,AvgH,AvgD,AvgA,B365CH,B365CD,B365CA,PSCH,PSCD,PSCA,"
    "MaxCH,MaxCD,MaxCA,AvgCH,AvgCD,AvgCA,,\n"
    "E0,16/08/2024,20:00,Man United,Fulham,1,0,H,1.60,4.20,5.25,1.62,4.38,5.50,1.66,4.50,5.70,"
    "1.60,4.21,5.29,1.65,4.00,5.00,1.67,4.20,5.20,1.70,4.40,5.60,1.64,4.10,5.10,,\n"
    "E0,17/08/2024,12:30, Ipswich ,Liverpool,0,2,A,7.00,4.75,1.42,7.40,5.00,1.45,7.60,5.10,1.47,"
    "7.10,4.80,1.43,8.00,5.00,1.38,8.10,5.20,1.40,8.50,5.40,1.42,7.90,5.00,1.39,,\n"
    "E0,17/08/2024,15:00,Arsenal,Wolves,2,0,H,1.25,6.50,11.0,1.26,6.70,12.0,1.28,7.00,13.0,"
    "1.25,6.40,11.5,1.22,7.00,13.0,1.23,7.20,13.5,1.25,7.50,14.0,1.22,6.90,12.8,,\n"
    "E0,17/08/2024,15:00,Everton,Brighton,0,3,A,2.75,3.30,2.55,2.80,3.40,2.62,2.90,3.50,2.70,"
    "2.74,3.32,2.56,,,,,,,,,,,,,,\n"
    ",,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,\n"
).encode()


def _settings(tmp_path: Path, **data) -> Settings:
    return Settings(
        paths=PathsConfig(data=tmp_path, reports=tmp_path / "r", logs=tmp_path / "l"),
        data=DataConfig(base_url="https://example.test/mmz4281", **data),
    )


def _check_contract(df: pd.DataFrame) -> None:
    assert list(df.columns) == COLUMNS
    for c in ("match_id", "league", "season", "home", "away", "result"):
        assert pd.api.types.is_string_dtype(df[c]), c
    assert df["date"].dtype == "datetime64[ns]"
    assert (df["date"] == df["date"].dt.normalize()).all()
    assert df["home_goals"].dtype == "int64" and df["away_goals"].dtype == "int64"
    for c in ODDS_COLUMNS + CLOSE_COLUMNS:
        assert df[c].dtype == "float64", c
        assert not (df[c] <= 1).any(), c
    assert set(df["result"]) <= {"H", "D", "A"}
    expected = np.where(
        df["home_goals"] > df["away_goals"],
        "H",
        np.where(df["home_goals"] < df["away_goals"], "A", "D"),
    )
    assert (df["result"] == expected).all()
    assert df.index.equals(pd.RangeIndex(len(df)))
    keys = list(zip(df["date"], df["home"], strict=True))
    assert keys == sorted(keys)
    assert df["match_id"].is_unique
    ids = (
        df["league"]
        + "-"
        + df["season"]
        + "-"
        + df["date"].dt.strftime("%Y%m%d")
        + "-"
        + df["home"]
        + "-"
        + df["away"]
    )
    assert (df["match_id"] == ids).all()


# --- seasons and URLs ---------------------------------------------------------------------


def test_seasons_between():
    assert seasons_between("1213", "1516") == ["1213", "1314", "1415", "1516"]
    assert seasons_between("2526", "2526") == ["2526"]
    assert seasons_between("9899", "0102") == ["9899", "9900", "0001", "0102"]
    full = seasons_between("1213", "2526")
    assert len(full) == 14 and full[0] == "1213" and full[-1] == "2526"
    with pytest.raises(ValueError):
        seasons_between("1215", "1516")
    with pytest.raises(ValueError):
        seasons_between("1516", "1213")


def test_csv_url():
    base = "https://www.football-data.co.uk/mmz4281"
    assert csv_url(base, "2425", "E0") == f"{base}/2425/E0.csv"
    assert csv_url(base + "/", "1213", "SP1") == f"{base}/1213/SP1.csv"


# --- parsing ------------------------------------------------------------------------------


def test_parse_old_format():
    df = parse_csv(OLD_CSV, "SP1", "1213")
    _check_contract(df)
    assert len(df) == 3  # Sevilla-Getafe has no goals
    assert list(df["home"]) == ["Barcelona", "Mallorca", "Celta"]  # by date, then home
    assert df["date"].tolist() == [pd.Timestamp("2012-08-18")] * 2 + [pd.Timestamp("2012-08-19")]

    celta = df.iloc[2]
    assert celta["away"] == "Málaga"
    assert celta["match_id"] == "SP1-1213-20120819-Celta-Málaga"
    assert celta["result"] == "A"
    assert celta["odds_avg_h"] == 2.05 and celta["odds_max_a"] == 3.80
    assert celta["odds_pin_d"] == 3.40 and celta["odds_b365_h"] == 2.10

    mallorca = df.iloc[1]
    assert np.isnan(mallorca["odds_b365_h"])  # "abc"
    assert np.isnan(mallorca["odds_b365_a"])  # 1.00 is not a real price
    assert mallorca["odds_b365_d"] == 3.30

    assert df[CLOSE_COLUMNS].isna().all().all()  # no closing odds before 2019/20


def test_parse_new_format():
    df = parse_csv(io.BytesIO(NEW_CSV), "E0", "2425")
    _check_contract(df)
    assert len(df) == 4
    assert list(df["home"]) == ["Man United", "Arsenal", "Everton", "Ipswich"]
    ipswich = df[df["home"] == "Ipswich"].iloc[0]
    assert ipswich["match_id"] == "E0-2425-20240817-Ipswich-Liverpool"
    assert ipswich["date"] == pd.Timestamp("2024-08-17")
    assert ipswich["odds_avg_h"] == 7.10 and ipswich["close_avg_a"] == 1.39
    assert ipswich["close_pin_h"] == 8.10 and ipswich["close_max_d"] == 5.40
    assert ipswich["close_b365_a"] == 1.38 and ipswich["odds_pin_a"] == 1.45
    everton = df[df["home"] == "Everton"].iloc[0]
    assert everton["odds_avg_h"] == 2.74
    assert everton[CLOSE_COLUMNS].isna().all()


def test_parse_legacy_names_and_ragged_rows():
    text = (
        "Div,Date,HomeTeam,AwayTeam,HG,AG,Res,PH,PD,PA\n"
        "E0,10/08/2013,Arsenal,Aston Villa,1,3,A,1.30,5.50,11.0,extra,,\n"
        "E0,10/08/2013,Liverpool,Stoke,1,1,D,1.40,4.80,9.00\n"
    )
    df = parse_csv(text.encode(), "E0", "1314")
    _check_contract(df)
    assert list(df["result"]) == ["A", "D"]
    assert df["odds_pin_h"].tolist() == [1.30, 1.40]
    assert df["odds_avg_h"].isna().all()


def test_parse_unknown_layout_raises():
    with pytest.raises(ValueError):
        parse_csv(b"a,b,c\n1,2,3\n", "E0", "1213")


def test_load_matches(tmp_path):
    settings = _settings(tmp_path)
    p_old = raw_path(tmp_path, "SP1", "1213")
    p_new = raw_path(tmp_path, "E0", "2425")
    for p, body in ((p_old, OLD_CSV), (p_new, NEW_CSV)):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    # A fixture listed twice must appear once.
    dup_line = NEW_CSV.decode("utf-8").splitlines()[1]
    p_new.write_bytes(NEW_CSV + (dup_line + "\n").encode())

    df = load_matches(settings)
    _check_contract(df)
    assert len(df) == 7
    assert set(df["league"]) == {"SP1", "E0"}
    assert df["date"].iloc[0] == pd.Timestamp("2012-08-18")


def test_load_matches_empty(tmp_path):
    df = load_matches(_settings(tmp_path))
    assert df.empty and list(df.columns) == COLUMNS


# --- download -----------------------------------------------------------------------------


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_download_skips_existing_refreshes_last_and_tolerates_404(tmp_path):
    settings = _settings(tmp_path, leagues=["E0"], first_season="2223", last_season="2425")
    raw_path(tmp_path, "E0", "2223").parent.mkdir(parents=True)
    raw_path(tmp_path, "E0", "2223").write_bytes(b"old")
    raw_path(tmp_path, "E0", "2425").write_bytes(b"stale")

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if "/2324/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=NEW_CSV)

    paths = download(settings, client=_client(handler), pause=0)
    assert seen == ["/mmz4281/2324/E0.csv", "/mmz4281/2425/E0.csv"]
    assert paths == [raw_path(tmp_path, "E0", "2223"), raw_path(tmp_path, "E0", "2425")]
    assert raw_path(tmp_path, "E0", "2223").read_bytes() == b"old"
    assert raw_path(tmp_path, "E0", "2425").read_bytes() == NEW_CSV
    assert not raw_path(tmp_path, "E0", "2324").exists()


def test_download_force_and_retry(tmp_path):
    settings = _settings(tmp_path, leagues=["E0", "SP1"], first_season="2324", last_season="2324")
    raw_path(tmp_path, "E0", "2324").parent.mkdir(parents=True)
    raw_path(tmp_path, "E0", "2324").write_bytes(b"old")
    calls: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls[path] = calls.get(path, 0) + 1
        if "SP1" in path and calls[path] == 1:
            return httpx.Response(503)  # transient: retried once
        if "SP1" in path:
            raise httpx.ConnectError("unreachable")  # would be a 2nd failure
        return httpx.Response(200, content=OLD_CSV)

    # SP1: first 503, then ConnectError -> both attempts used, skipped, not fatal.
    paths = download(settings, force=True, client=_client(handler), pause=0)
    assert calls == {"/mmz4281/2324/E0.csv": 1, "/mmz4281/2324/SP1.csv": 2}
    assert paths == [raw_path(tmp_path, "E0", "2324")]
    assert raw_path(tmp_path, "E0", "2324").read_bytes() == OLD_CSV


def test_download_retry_succeeds(tmp_path):
    settings = _settings(tmp_path, leagues=["E0"], first_season="2425", last_season="2425")
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, content=NEW_CSV)

    paths = download(settings, client=_client(handler), pause=0)
    assert len(attempts) == 2
    assert paths == [raw_path(tmp_path, "E0", "2425")]
    assert len(load_matches(settings)) == 4

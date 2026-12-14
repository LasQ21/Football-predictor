"""Builds `webapp/data/state.json` for the Telegram Mini App (format: webapp/DATA_FORMAT.md).

Pieces:
- upcoming fixtures: the configured model (Dixon-Coles fitted on every finished match of the
  league up to today, Elo run over the full history, or their blend) gives p_model; Dixon-Coles
  also gives expected goals and the 6x6 exact-score grid; the market block is the de-vigged
  pre-match price (Pinnacle, else Betfair Exchange, else market average); the pick is
  `staking.pick_bet` + `kelly_stake` on the paper ledger's bankroll, with the backtest's
  weekly cap and cash limit;
- teams: config/teams.yaml (hand-written) merged with config/teams_api.yaml (machine-written,
  crest URLs) by CSV team name; clubs in neither get a generated entry and a log warning;
- bankroll / summary / bets: the paper ledger once it has settled bets (`mode: "paper"`),
  otherwise the walk-forward backtest (`mode: "backtest"`);
- gate / model: always the walk-forward backtest (out of sample), cached on disk between runs.

Nothing here downloads images: crest_url is only ever a URL copied from the YAML files."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from football_predictor.backtest.engine import run_backtest
from football_predictor.backtest.gate import check_gate
from football_predictor.betting.staking import OUTCOMES, kelly_stake, pick_bet
from football_predictor.config import ROOT, Settings
from football_predictor.data.fixtures import iso_utc, kyiv_date, season_of, uk_to_utc
from football_predictor.log import get_logger
from football_predictor.model.dixon_coles import DixonColes
from football_predictor.model.elo import elo_probabilities
from football_predictor.model.evaluate import calibration_table
from football_predictor.model.market import devig_first_available
from football_predictor.model.markets import devig_two_way, market_probs
from football_predictor.model.walk_forward import blend
from football_predictor.paper import Ledger, raw_close_odds
from football_predictor.pipeline import PROB_COLS, common_index, evaluate_all, predict_all

log = get_logger(__name__)

SCHEMA_VERSION = 1
STATE_PATH = ROOT / "webapp" / "data" / "state.json"
TEAMS_PATH = ROOT / "config" / "teams.yaml"
TEAMS_API_PATH = ROOT / "config" / "teams_api.yaml"
BACKTEST_CACHE = "backtest_cache.json"
GRID_SIZE = 6  # score_grid is 0..5 goals each way
MAX_BACKTEST_BETS = 500  # most recent backtest bets listed in `bets` (summary covers all)

LEAGUE_NAMES = {
    "E0": "Прем'єр-ліга",
    "E1": "Чемпіоншип",
    "SP1": "Ла Ліга",
    "D1": "Бундесліга",
    "I1": "Серія A",
    "F1": "Ліга 1",
}
MODEL_NAMES = {"dixon_coles": "Діксон–Коулз", "elo": "Elo", "blend": "Elo + Діксон–Коулз"}
NEUTRAL_COLORS = ["#8A8F98", "#FFFFFF"]
_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
# football-data.org clubColors words -> hex, for clubs missing from teams.yaml.
_COLOUR_WORDS = {
    "red": "#C8102E",
    "white": "#FFFFFF",
    "black": "#000000",
    "blue": "#1C4FA1",
    "royal blue": "#1C4FA1",
    "navy blue": "#1D2C5B",
    "navy": "#1D2C5B",
    "sky blue": "#6CABDD",
    "light blue": "#6CABDD",
    "claret": "#7A263A",
    "maroon": "#7A263A",
    "yellow": "#FDD116",
    "gold": "#C9A227",
    "amber": "#F5A12D",
    "orange": "#F78F1E",
    "green": "#00843D",
    "purple": "#5B2C83",
    "grey": "#8A8F98",
    "gray": "#8A8F98",
    "silver": "#C0C0C0",
}


# --- small helpers -----------------------------------------------------------------------


def season_label(code: str) -> str:
    """football-data season code -> "2025/26" ("9900" -> "1999/00")."""
    yy = int(code[:2])
    start = 1900 + yy if yy >= 90 else 2000 + yy
    return f"{start}/{code[2:]}"


def period_label(seasons: Iterable[str]) -> str | None:
    seasons = list(seasons)
    if not seasons:
        return None
    first, last = season_label(seasons[0]), season_label(seasons[-1])
    return first if first == last else f"{first}–{last}"


def _num(x: Any, nd: int | None = None) -> float | None:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    return round(x, nd) if nd is not None else x


def _money(x: Any) -> float | int | None:
    v = _num(x, 2)
    if v is None:
        return None
    return int(v) if v == int(v) else v


def round_probs(p: Iterable[float], nd: int = 4) -> list[float]:
    """Rounded probabilities that still sum to exactly 1 (residual goes to the largest)."""
    arr = np.asarray(list(p), dtype=float)
    arr = arr / arr.sum()
    r = np.round(arr, nd)
    r[int(np.argmax(r))] += round(1.0 - float(r.sum()), nd)
    return [round(float(v), nd) for v in r]


def sanitize(obj: Any) -> Any:
    """JSON-safe copy: numpy scalars -> Python, NaN/inf -> None, tuples -> lists."""
    if isinstance(obj, Mapping):
        return {str(k): sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return [sanitize(v) for v in obj.tolist()]
    if isinstance(obj, (bool, np.bool_)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        return float(obj) if math.isfinite(float(obj)) else None
    if isinstance(obj, (pd.Timestamp, datetime)):
        return iso_utc(obj)
    return obj


# --- teams -------------------------------------------------------------------------------


def _read_teams_yaml(path: Path) -> dict[str, dict[str, Any]]:
    if not Path(path).exists():
        return {}
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return {str(k): dict(v or {}) for k, v in (raw.get("teams") or {}).items()}


def load_teams(
    teams_path: Path = TEAMS_PATH, api_path: Path = TEAMS_API_PATH
) -> dict[str, dict[str, Any]]:
    """Raw merge of both files by CSV name: {"teams_yaml": {...} | None, "api": {...} | None}.

    Use `team_entry` / `teams_for` to turn it into the state.json `teams` map."""
    hand, api = _read_teams_yaml(teams_path), _read_teams_yaml(api_path)
    return {n: {"teams_yaml": hand.get(n), "api": api.get(n)} for n in sorted({*hand, *api})}


def generated_code(name: str) -> str:
    """3-letter badge code from a CSV name: "Ashford" -> "ASH", "Man United" -> "MUN"."""
    words = [re.sub(r"[^A-Za-z]", "", w) for w in name.split()]
    words = [w for w in words if w]
    if not words:
        return "???"
    if len(words) == 1:
        return words[0][:3].upper().ljust(3, "X")
    return (words[0][0] + words[-1][:2]).upper().ljust(3, "X")


def _api_colors(club_colors: str | None) -> list[str] | None:
    if not club_colors:
        return None
    hexes = [
        _COLOUR_WORDS[w.strip().lower()]
        for w in re.split(r"[/,&]| and ", club_colors)
        if w.strip().lower() in _COLOUR_WORDS
    ]
    if not hexes:
        return None
    return (hexes + ["#FFFFFF" if hexes[0] != "#FFFFFF" else "#000000"])[:2]


def _valid_crest(url: Any) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    if url.startswith("https://") or re.match(r"^(\./)?[\w-]+/", url):
        return url
    return None


def team_entry(name: str, merged: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """state.json `teams[name]`: teams.yaml wins on what it sets, teams_api.yaml fills the
    crest URL (and code/colours for clubs teams.yaml lacks), else generated values."""
    rec = merged.get(name) or {}
    hand = rec.get("teams_yaml") or {}
    api = rec.get("api") or {}

    code = hand.get("code") or api.get("tla") or generated_code(name)
    colors = hand.get("colors")
    if not (
        isinstance(colors, list)
        and len(colors) >= 2
        and all(_HEX.match(str(c)) for c in colors[:2])
    ):
        if hand.get("colors") is not None:
            log.warning("team_colors_invalid", team=name, colors=hand.get("colors"))
        colors = _api_colors(api.get("club_colors")) or NEUTRAL_COLORS
    entry: dict[str, Any] = {
        "code": str(code)[:3].upper(),
        "name_uk": hand.get("name_uk") or name,
        "colors": [str(c).upper() for c in colors[:2]],
    }
    crest = _valid_crest(hand.get("crest_url")) or _valid_crest(api.get("crest_url"))
    if crest:
        entry["crest_url"] = crest
    return entry


def teams_for(names: Iterable[str], merged: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """state.json `teams` for exactly these CSV names; one warning lists the clubs missing
    from config/teams.yaml (they get generated display data)."""
    names = sorted(set(names))
    missing = [n for n in names if not (merged.get(n) or {}).get("teams_yaml")]
    if missing:
        log.warning("teams_missing_from_teams_yaml", n=len(missing), teams=missing)
    return {n: team_entry(n, merged) for n in names}


def _plain(name: str) -> str:
    """ "Arsenal FC" / "AFC Bournemouth" -> "arsenal" / "bournemouth", for matching names
    between sources."""
    words = [w for w in re.sub(r"[^\w ]", " ", name.lower()).split() if w not in {"fc", "afc"}]
    return " ".join(words)


def cup_teams(
    espn: Mapping[str, Mapping[str, Any]], merged: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """state.json `teams` entries for cup clubs (keyed by their ESPN names). A club we
    already know from the league files (same name, or the football-data.org name of
    teams_api.yaml without "FC") gets its Ukrainian name and colours from there; any other
    club keeps the ESPN display data (`cups.cup_team_entry`)."""
    known = {}
    for csv_name, rec in merged.items():
        known.setdefault(_plain(csv_name), csv_name)
        api_name = (rec.get("api") or {}).get("api_name")
        if api_name:
            known.setdefault(_plain(str(api_name)), csv_name)
    out = {}
    for name, entry in espn.items():
        csv_name = known.get(_plain(name))
        out[name] = team_entry(csv_name, merged) if csv_name else dict(entry)
        if csv_name and "crest_url" not in out[name] and entry.get("crest_url"):
            out[name]["crest_url"] = entry["crest_url"]
    return out


# --- model on upcoming fixtures -----------------------------------------------------------


def elo_upcoming(history: pd.DataFrame, fixtures: pd.DataFrame, k: float, home_adv: float):
    """Elo p_h/p_d/p_a for fixtures from ratings after ALL of `history` (one league).

    The fixtures are appended as one extra match day after the last result (dummy 0-0 goals,
    which only update ratings after that day's predictions are made, so they never matter)."""
    hist = history.reset_index(drop=True)
    fut = pd.DataFrame(
        {
            "league": fixtures["league"].to_numpy(),
            "season": fixtures["season"].to_numpy(),
            "home": fixtures["home"].to_numpy(),
            "away": fixtures["away"].to_numpy(),
            "home_goals": 0,
            "away_goals": 0,
            "date": hist["date"].max() + pd.Timedelta(days=1),
        },
        index=pd.RangeIndex(len(hist), len(hist) + len(fixtures)),
    )
    cols = ["league", "season", "home", "away", "home_goals", "away_goals", "date"]
    both = pd.concat([hist[cols], fut[cols]], ignore_index=False)
    probs = elo_probabilities(both, k=k, home_adv=home_adv).loc[fut.index, PROB_COLS]
    probs.index = fixtures.index
    return probs


def predict_upcoming(
    settings: Settings, matches: pd.DataFrame, fixtures: pd.DataFrame, as_of: pd.Timestamp
) -> tuple[pd.DataFrame, dict[Any, dict[str, Any]]]:
    """(probs, extras) for the fixtures. probs: p_h, p_d, p_a of the configured model, indexed
    like `fixtures` (rows without history are absent). extras: fixture index -> {"lam_home",
    "lam_away", "grid" (6x6 list)} from Dixon-Coles, only when DC drives p_model (dixon_coles
    or blend) and could be fitted on at least `dc_min_train_matches` matches."""
    cfg = settings.model
    parts: list[pd.DataFrame] = []
    extras: dict[Any, dict[str, Any]] = {}
    for league, fx in fixtures.groupby("league", sort=False):
        hist = matches[(matches["league"] == league) & (matches["date"] < as_of)]
        if hist.empty:
            log.warning("no_history_for_league", league=league)
            continue
        use = cfg.use
        dc_probs = None
        if use != "elo" and len(hist) >= cfg.dc_min_train_matches:
            dc = DixonColes(cfg.dc_half_life_days, cfg.dc_max_goals).fit(hist, as_of=as_of)
            dc_probs = dc.predict(fx)
            xg = dc.expected_goals(fx)
            for idx, h, a in zip(fx.index, fx["home"], fx["away"], strict=True):
                mat = dc.score_matrix(h, a)
                extras[idx] = {
                    "lam_home": float(xg.at[idx, "lam_home"]),
                    "lam_away": float(xg.at[idx, "lam_away"]),
                    "grid": mat[:GRID_SIZE, :GRID_SIZE].tolist(),
                    "markets": market_probs(mat),
                }
        elif use != "elo":
            log.warning("model_fallback_to_elo", league=league, configured=use, n=len(hist))
            use = "elo"
        if use == "dixon_coles":
            probs = dc_probs
        else:
            elo = elo_upcoming(hist, fx, cfg.elo_k, cfg.elo_home_adv)
            probs = elo if use == "elo" else blend(elo, dc_probs)
        parts.append(probs[PROB_COLS])
    if not parts:
        return pd.DataFrame(columns=PROB_COLS, dtype=float), {}
    return pd.concat(parts), extras


def market_pre_match(rows: pd.DataFrame) -> pd.DataFrame:
    """De-vigged PRE-MATCH odds: Pinnacle where all three prices exist, else Betfair
    Exchange, else market average (`model.market.SHARP_SOURCES`)."""
    return devig_first_available(rows, "odds")


# --- picks -------------------------------------------------------------------------------


def _iso_week(date: pd.Timestamp) -> tuple[int, int]:
    iso = pd.Timestamp(date).isocalendar()
    return (iso[0], iso[1])


def _season(match_id: str) -> str:
    return match_id.split("-")[1]


def paper_paused_seasons(ledger: Ledger, drawdown_kill: float) -> set[str] | None:
    """Seasons the paper drawdown pause covers, or None if betting is on.

    Same rule as the backtest (`run_backtest`): when the end-of-day bankroll is
    `drawdown_kill` below the kill-line peak, betting stops for every season seen so far; the
    first bets of a newer season reset the kill-line peak to the bankroll at that moment, so
    a new season gets a fresh line instead of staying paused forever."""
    if not drawdown_kill:
        return None
    bankroll = peak = float(ledger.initial_bankroll)
    paused: set[str] | None = None
    seen: set[str] = set()
    by_day: dict[str, list[dict[str, Any]]] = {}
    for b in ledger.settled:
        by_day.setdefault(kyiv_date(b["kickoff"]), []).append(b)
    for day in sorted(by_day):
        bets = by_day[day]
        seasons = {_season(b["match_id"]) for b in bets}
        if paused is not None and seasons - paused:
            peak, paused = bankroll, None  # new season after a pause: fresh line
        seen |= seasons
        bankroll = float(bets[-1]["bankroll_after"])
        peak = max(peak, bankroll)
        if paused is None and bankroll <= peak * (1.0 - drawdown_kill):
            paused = set(seen)
    return paused


def select_picks(
    rows: pd.DataFrame, probs: pd.DataFrame, ledger: Ledger, settings: Settings
) -> dict[str, dict[str, Any]]:
    """match_id -> pick for the upcoming rows, applying the backtest's rules to the paper
    bankroll: one outcome per match (`pick_bet`), stake `kelly_stake` on the ledger's settled
    bankroll, largest edge first, at most `max_bets_per_round` per ISO week (bets already in
    the ledger count), never more in play than the cash not already staked on pending bets,
    and no new bets in a season paused by the drawdown rule (`paper_paused_seasons`).

    Matches already in the ledger keep their recorded pick (odds and stake do not drift)."""
    cfg = settings.betting
    out: dict[str, dict[str, Any]] = {}
    for _, r in rows.iterrows():
        rec = ledger.get(r["match_id"])
        if rec is not None and rec.get("status") == "pending":
            out[r["match_id"]] = {
                "outcome": rec["outcome"],
                "odds": rec["odds"],
                "edge": rec.get("edge"),
                "stake": _money(rec["stake"]),
            }

    bankroll = ledger.current_bankroll
    paused = paper_paused_seasons(ledger, cfg.drawdown_kill)
    if paused is not None:
        log.warning("paper_paused_drawdown", bankroll=bankroll, seasons=sorted(paused))
    cash = bankroll - sum(float(b["stake"]) for b in ledger.pending)
    weeks = Counter(
        _iso_week(pd.Timestamp(b["match_id"].split("-")[2]))
        for b in ledger.bets
        if b.get("status") != "void"
    )

    cands = []
    for idx, r in rows.iterrows():
        if r["match_id"] in out or ledger.get(r["match_id"]) is not None or idx not in probs.index:
            continue
        if paused is not None and _season(r["match_id"]) in paused:
            continue
        odds_row = {o: r[f"odds_{cfg.bet_odds}_{o}"] for o in OUTCOMES}
        pick = pick_bet(probs.loc[idx], odds_row, cfg)
        if pick is not None:
            cands.append((pick, r))
    cands.sort(key=lambda c: (-c[0].edge, c[1]["match_id"]))
    for pick, r in cands:
        week = _iso_week(r["date"])
        if weeks[week] >= cfg.max_bets_per_round:
            continue
        stake = kelly_stake(pick.p, pick.odds, bankroll, cfg)
        stake = float(min(stake, math.floor(max(cash, 0.0))))
        if stake <= 0 or stake < cfg.min_stake:
            continue
        cash -= stake
        weeks[week] += 1
        out[r["match_id"]] = {
            "outcome": pick.outcome,
            "odds": round(float(pick.odds), 2),
            "edge": round(float(pick.edge), 4),
            "stake": _money(stake),
        }
    return out


def upcoming_block(
    settings: Settings,
    matches: pd.DataFrame,
    fixtures: pd.DataFrame,
    ledger: Ledger,
    now: pd.Timestamp,
) -> list[dict[str, Any]]:
    finished = set(matches["match_id"])
    rows = fixtures[(fixtures["kickoff"] > now) & ~fixtures["match_id"].isin(finished)]
    if rows.empty:
        return []
    as_of = pd.Timestamp(now.tz_convert("UTC").date())
    probs, extras = predict_upcoming(settings, matches, rows, as_of)
    market = market_pre_match(rows)
    picks = select_picks(rows, probs, ledger, settings)
    bet_src = settings.betting.bet_odds

    out = []
    for idx, r in rows.iterrows():
        if (
            idx not in probs.index
            or not np.isfinite(probs.loc[idx, PROB_COLS].to_numpy(float)).all()
        ):
            log.warning("fixture_without_model", match_id=r["match_id"])
            continue
        p = probs.loc[idx]
        item: dict[str, Any] = {
            "match_id": r["match_id"],
            "kickoff": iso_utc(r["kickoff"]),
            "home": r["home"],
            "away": r["away"],
            "p_model": dict(zip(OUTCOMES, round_probs(p[PROB_COLS]), strict=True)),
        }
        mk = market.loc[idx]
        if mk.notna().all():
            item["p_market"] = dict(zip(OUTCOMES, round_probs(mk[PROB_COLS]), strict=True))
        odds = [r[f"odds_{bet_src}_{o}"] for o in OUTCOMES]
        if all(np.isfinite(odds)):
            item["market_odds"] = {
                o: round(float(v), 2) for o, v in zip(OUTCOMES, odds, strict=True)
            }
        ex = extras.get(idx)
        if ex is not None:
            item["exp_goals"] = {"home": round(ex["lam_home"], 2), "away": round(ex["lam_away"], 2)}
            item["score_grid"] = [[round(float(c), 4) for c in row] for row in ex["grid"]]
            item["markets"] = ex["markets"]
            ou = devig_two_way(r.get("odds_avg_over25"), r.get("odds_avg_under25"))
            if ou is not None:
                item["market_totals"] = {
                    "line": 2.5,
                    "over": round(ou[0], 4),
                    "under": round(ou[1], 4),
                    "odds_over": round(float(r["odds_avg_over25"]), 2),
                    "odds_under": round(float(r["odds_avg_under25"]), 2),
                }
        item["pick"] = picks.get(r["match_id"])
        out.append(item)
    return out


# --- backtest (fresh start) and paper (settled ledger) blocks -----------------------------


def _cache_key(settings: Settings, matches: pd.DataFrame) -> str:
    payload = {
        "model": settings.model.model_dump(mode="json"),
        "betting": settings.betting.model_dump(mode="json"),
        "gate": settings.gate.model_dump(mode="json"),
        "n": len(matches),
        "ids": hashlib.sha256("|".join(matches["match_id"]).encode()).hexdigest(),
        "goals": int(matches["home_goals"].sum() * 7 + matches["away_goals"].sum()),
        "v": 2,  # 2: gate.flat / gate.min_stake_stop, DC promoted-team prior
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def gate_block(summary: Mapping[str, Any], settings: Settings, period: str | None) -> dict:
    """One check per `gate:` key, in the app's format; `passed` from `check_gate`. Adds the
    optional `flat` (1-unit evaluation) and `min_stake_stop` blocks when the summary has them."""
    g = settings.gate
    n = int(_num(summary.get("n_bets")) or 0)
    roi, clv, dd = (_num(summary.get(k)) for k in ("roi", "mean_clv", "max_drawdown"))
    checks = [
        ("min_bets", "Ставок у бектесті", n, g.min_bets, ">=", "count", n >= g.min_bets),
        ("min_roi", "ROI", roi, g.min_roi, ">", "pct", roi is not None and roi > g.min_roi),
        (
            "min_mean_clv",
            "Середній CLV",
            clv,
            g.min_mean_clv,
            ">",
            "pct",
            clv is not None and clv > g.min_mean_clv,
        ),
        (
            "max_drawdown",
            "Макс. просадка",
            dd,
            g.max_drawdown,
            "<=",
            "pct",
            dd is not None and dd <= g.max_drawdown,
        ),
    ]
    passed, _ = check_gate(dict(summary), g)
    out: dict[str, Any] = {
        "passed": bool(passed),
        "period": period,
        "checks": [
            {
                "key": k,
                "label": label,
                "value": round(v, 4) if isinstance(v, float) else v,
                "threshold": t,
                "op": op,
                "unit": unit,
                "ok": bool(ok),
            }
            for k, label, v, t, op, unit, ok in checks
        ],
    }
    flat = summary.get("flat")
    if flat:
        lo, hi = flat.get("roi_ci90") or (None, None)
        out["flat"] = {
            "n_bets": int(flat.get("n_bets") or 0),
            "roi": _num(flat.get("roi"), 4),
            "roi_ci90": [_num(lo, 4), _num(hi, 4)],
            "mean_clv": _num(flat.get("mean_clv"), 4),
        }
    if summary.get("min_stake_skipped"):
        out["min_stake_stop"] = {
            "since": summary.get("min_stake_since"),
            "skipped": int(summary["min_stake_skipped"]),
        }
    return out


def _approx_kickoff(date: pd.Timestamp) -> str:
    """Results files carry no time in the Match frame: 15:00 UK on the match date."""
    return iso_utc(uk_to_utc(date, None))


def _equity_history(dates: list[str], values: list[float], initial: float, start: str) -> list:
    hist = [{"date": start, "bankroll": _money(initial)}]
    for d, v in zip(dates, values, strict=True):
        if hist[-1]["bankroll"] == _money(v):
            continue  # flat stretches add nothing to the line
        if hist[-1]["date"] == d:
            hist[-1]["bankroll"] = _money(v)
        else:
            hist.append({"date": d, "bankroll": _money(v)})
    if dates and hist[-1]["date"] != dates[-1]:
        hist.append({"date": dates[-1], "bankroll": _money(values[-1])})
    return hist


def backtest_block(
    settings: Settings, matches: pd.DataFrame, *, use_cache: bool = True
) -> dict[str, Any]:
    """Walk-forward backtest of the configured model (same steps as `pipeline.run`, without
    writing a report): {"summary", "bankroll", "bets", "gate", "model"} in state.json format.

    Cached in `<paths.data>/backtest_cache.json`, keyed by the settings and the match data,
    so it reruns only when new results arrive or the configuration changes."""
    cache = Path(settings.paths.data) / BACKTEST_CACHE
    key = _cache_key(settings, matches)
    if use_cache and cache.exists():
        try:
            stored = json.loads(cache.read_text(encoding="utf-8"))
            if stored.get("key") == key:
                return stored["block"]
        except (ValueError, KeyError):
            pass

    preds = predict_all(matches, settings.model)
    metrics = evaluate_all(matches, preds)
    probs = preds[settings.model.use]
    result = run_backtest(matches, probs, settings.betting)
    s = result.summary
    cfg = settings.betting

    sim = matches.loc[matches.index.isin(probs.dropna().index)].sort_values("date")
    seasons = list(dict.fromkeys(sim["season"]))
    period = period_label(seasons)

    bets_df = result.bets
    by_id = matches.set_index("match_id")
    bets = []
    for b in bets_df.itertuples():
        m = by_id.loc[b.match_id]
        o = b.outcome.lower()
        bets.append(
            {
                "match_id": b.match_id,
                "kickoff": _approx_kickoff(b.date),
                "home": b.home,
                "away": b.away,
                "outcome": o,
                "p_model": _num(b.p_model, 4),
                "odds": _num(b.odds, 2),
                "stake": _money(b.stake),
                "closing_odds": _num(raw_close_odds(m, o), 2),
                "clv": _num(b.clv, 4),
                "home_goals": int(m["home_goals"]),
                "away_goals": int(m["away_goals"]),
                "result": "won" if b.outcome == b.result else "lost",
                "pnl": _money(b.pnl),
                "bankroll_after": _money(b.bankroll_after),
            }
        )
    if len(bets) > MAX_BACKTEST_BETS:
        bets = bets[-MAX_BACKTEST_BETS:]

    equity = result.equity
    dates = [f"{d:%Y-%m-%d}" for d in equity.index]
    start = (f"{sim['date'].min() - pd.Timedelta(days=1):%Y-%m-%d}" if len(sim) else None) or (
        dates[0] if dates else f"{datetime.now(UTC):%Y-%m-%d}"
    )
    history = _equity_history(dates, list(equity.to_numpy(float)), cfg.initial_bankroll, start)
    curve = [cfg.initial_bankroll, *equity.to_numpy(float)]

    idx = common_index(preds)
    common = matches.loc[idx]
    model: dict[str, Any] = {}
    if len(idx):
        cal = calibration_table(probs.loc[idx], common["result"], bins=10)
        model = {
            "n_matches": len(idx),
            "period": period_label(dict.fromkeys(common.sort_values("date")["season"])),
            "log_loss": {
                "model": _num(metrics.loc[settings.model.use, "log_loss"], 4),
                "market": _num(metrics.loc["market", "log_loss"], 4),
                "base_rate": _num(metrics.loc["base_rate", "log_loss"], 4),
            },
            "brier": {
                "model": _num(metrics.loc[settings.model.use, "brier"], 4),
                "market": _num(metrics.loc["market", "brier"], 4),
                "base_rate": _num(metrics.loc["base_rate", "brier"], 4),
            },
            "calibration": [
                {"p": round(float(r.p_mean), 3), "freq": round(float(r.obs_freq), 3), "n": int(r.n)}
                for r in cal.itertuples()
            ],
        }

    block = sanitize(
        {
            "summary": {
                "n_bets": int(s["n_bets"]),
                "n_won": int((bets_df["outcome"] == bets_df["result"]).sum()),
                "n_lost": int((bets_df["outcome"] != bets_df["result"]).sum()),
                "staked": _money(s["staked"]),
                "profit": _money(s["profit"]),
                "roi": _num(s["roi"], 4),
                "mean_clv": _num(s["mean_clv"], 4),
                "max_drawdown": _num(s["max_drawdown"], 4),
            },
            "bankroll": {
                "initial": _money(cfg.initial_bankroll),
                "current": _money(s["final_bankroll"]),
                "peak": _money(max(curve)),
                "history": history,
            },
            "bets": bets,
            "gate": gate_block(s, settings, period),
            "model": model,
        }
    )
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"key": key, "block": block}, ensure_ascii=False), "utf-8")
    except OSError as exc:
        log.warning("backtest_cache_write_failed", error=str(exc))
    log.info("backtest_block", n_bets=block["summary"]["n_bets"], gate=block["gate"]["passed"])
    return block


def paper_block(ledger: Ledger) -> dict[str, Any]:
    """summary / bankroll / bets from the settled paper bets."""
    settled = ledger.settled
    graded = [b for b in settled if b["status"] in ("won", "lost")]
    staked = sum(float(b["stake"]) for b in graded)
    profit = sum(float(b.get("pnl") or 0.0) for b in settled)
    clvs = [b["clv"] for b in graded if _num(b.get("clv")) is not None]
    history = ledger.curve()
    curve = [p["bankroll"] for p in history]
    peaks = np.maximum.accumulate(curve)
    max_dd = float(np.max(1.0 - np.asarray(curve) / peaks)) if curve else 0.0
    bets = [
        {
            "match_id": b["match_id"],
            "kickoff": b["kickoff"],
            "home": b["home"],
            "away": b["away"],
            "outcome": b["outcome"],
            "p_model": _num(b.get("p_model"), 4),
            "odds": _num(b["odds"], 2),
            "stake": _money(b["stake"]),
            "closing_odds": _num(b.get("closing_odds"), 2),
            "clv": _num(b.get("clv"), 4),
            "home_goals": b.get("home_goals"),
            "away_goals": b.get("away_goals"),
            "result": b["status"],
            "pnl": _money(b.get("pnl")),
            "bankroll_after": _money(b.get("bankroll_after")),
        }
        for b in settled
    ]
    return {
        "summary": {
            "n_bets": len(graded),
            "n_won": sum(b["status"] == "won" for b in graded),
            "n_lost": sum(b["status"] == "lost" for b in graded),
            "staked": _money(staked),
            "profit": _money(profit),
            "roi": _num(profit / staked, 4) if staked > 0 else None,
            "mean_clv": _num(np.mean(clvs), 4) if clvs else None,
            "max_drawdown": round(max_dd, 4),
        },
        "bankroll": {
            "initial": _money(ledger.initial_bankroll),
            "current": _money(ledger.current_bankroll),
            "peak": _money(ledger.peak),
            "history": [{"date": p["date"], "bankroll": _money(p["bankroll"])} for p in history],
        },
        "bets": bets,
    }


def my_bets_block(ledger: Ledger) -> dict[str, Any] | None:
    """state.json `my_bets`: the user's real decisions from the Mini App (None if there are
    none). Real money, kept apart from the virtual bankroll; see webapp/DATA_FORMAT.md."""
    if not ledger.my_bets:
        return None
    bets = []
    for b in sorted(ledger.my_bets, key=lambda b: (b["kickoff"], b["match_id"])):
        item: dict[str, Any] = {
            "match_id": b["match_id"],
            "kickoff": b["kickoff"],
            "home": b["home"],
            "away": b["away"],
            "action": b["action"],
            "result": b.get("status"),
            "marked_at": b.get("marked_at"),
            "pick": b.get("pick"),
        }
        if b["action"] == "placed":
            item.update(
                outcome=b.get("outcome"),
                odds=_num(b.get("odds"), 3),
                stake=_money(b.get("stake")),
                pnl=_money(b.get("pnl")),
                home_goals=b.get("home_goals"),
                away_goals=b.get("away_goals"),
                closing_odds=_num(b.get("closing_odds"), 2),
                clv=_num(b.get("clv"), 4),
            )
        bets.append(item)
    return sanitize({"summary": ledger.my_summary(), "bets": bets})


# --- the whole state ---------------------------------------------------------------------


def build_state(
    settings: Settings,
    matches: pd.DataFrame,
    fixtures: pd.DataFrame,
    teams: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    ledger: Ledger | None = None,
    backtest: Mapping[str, Any] | None = None,
    now: datetime | pd.Timestamp | None = None,
    league: str | None = None,
    league_name: str | None = None,
) -> dict[str, Any]:
    """The full state.json dict for one league (default: the first configured).

    `teams` is `load_teams()` (read from config/ if None); `ledger` the paper ledger (loaded
    from `<paths.data>` if None; not modified here); `backtest` a precomputed
    `backtest_block` (computed, with its disk cache, if None); `now` defaults to the clock."""
    now_ts = pd.Timestamp(now or datetime.now(UTC))
    now_ts = now_ts.tz_localize("UTC") if now_ts.tzinfo is None else now_ts.tz_convert("UTC")
    league = league or settings.data.leagues[0]
    if len(settings.data.leagues) > 1:
        log.info("exporting_one_league", league=league, configured=settings.data.leagues)
    teams = load_teams() if teams is None else teams
    ledger = ledger or Ledger.for_settings(settings)

    lm = matches[matches["league"] == league]
    fx = fixtures[fixtures["league"] == league]
    upcoming = upcoming_block(settings, lm, fx, ledger, now_ts)

    bt = backtest if backtest is not None else (backtest_block(settings, lm) if len(lm) else {})
    mode = "paper" if ledger.settled else "backtest"
    if mode == "paper":
        stats = paper_block(ledger)
    else:
        stats = {k: bt.get(k) for k in ("summary", "bankroll", "bets")}
        if not stats["bankroll"]:
            stats = paper_block(ledger)  # no history at all: an empty, honest paper block

    if upcoming:
        season = upcoming[0]["match_id"].split("-")[1]
    elif len(lm):
        season = lm.sort_values("date")["season"].iloc[-1]
    else:
        season = season_of(now_ts.tz_localize(None))

    mine = my_bets_block(ledger)
    names = {m[k] for m in upcoming for k in ("home", "away")}
    names |= {b[k] for b in stats["bets"] for k in ("home", "away")}
    names |= {b[k] for b in (mine or {}).get("bets", []) for k in ("home", "away")}
    state: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": iso_utc(now_ts),
        "league": {
            "code": league,
            "name": league_name or LEAGUE_NAMES.get(league, league),
            "season": season,
        },
        "mode": mode,
        "model_name": MODEL_NAMES.get(settings.model.use, settings.model.use),
        "betting": settings.betting.model_dump(mode="json"),
        "bankroll": stats["bankroll"],
        "summary": stats["summary"],
        "teams": teams_for(names, teams),
        "upcoming": upcoming,
        "bets": stats["bets"],
    }
    if bt.get("gate"):
        state["gate"] = bt["gate"]
    if bt.get("model"):
        state["model"] = bt["model"]
    if mine:
        state["my_bets"] = mine
    log.info(
        "state_built",
        mode=mode,
        upcoming=len(upcoming),
        picks=sum(1 for m in upcoming if m.get("pick")),
        bets=len(state["bets"]),
        kyiv_days=sorted({kyiv_date(m["kickoff"]) for m in upcoming}),
    )
    return sanitize(state)


def write_state(state: Mapping[str, Any], path: Path = STATE_PATH) -> Path:
    """Writes state.json atomically (UTF-8, no NaN/Infinity)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(sanitize(state), ensure_ascii=False, indent=1, allow_nan=False)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(body + "\n", encoding="utf-8")
    tmp.replace(path)
    log.info("state_written", path=str(path), bytes=len(body.encode("utf-8")))
    return path

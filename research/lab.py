"""Research harness (branch claude/research only, never merged): runs on a Vercel preview,
because the development container cannot reach football-data.co.uk. Returns aggregates only.

Protocol, fixed before the first run (2026-12-14):
- development seasons 1314..1920 choose among the pre-listed strategies;
- holdout seasons 2021..2627 are looked at once, for the chosen strategy only.
"""

from __future__ import annotations

import json
import math
import os
import pickle
import time
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.stats import poisson

from football_predictor.config import load_settings
from football_predictor.data.football_data import (
    _odds,
    _read_raw,
    download,
    load_matches,
    raw_path,
)
from football_predictor.model.dixon_coles import DixonColes, _tau_correct
from football_predictor.model.market import devig, devig_first_available

TMP = Path("/tmp/fp-lab")
DEV = {"1314", "1415", "1516", "1617", "1718", "1819", "1920"}
HOLD = {"2021", "2122", "2223", "2324", "2425", "2526", "2627"}


def settings_for(leagues):
    s = load_settings()
    s.paths.data = TMP / "data"
    s.data.leagues = list(leagues)
    return s


def ensure_data(leagues):
    s = settings_for(leagues)
    download(s, pause=0.2)
    return s


# --- extra markets from the raw files ----------------------------------------------------

OU = {  # name -> (over prefixes, under prefixes)
    "avg": (("Avg>2.5", "BbAv>2.5"), ("Avg<2.5", "BbAv<2.5")),
    "max": (("Max>2.5", "BbMx>2.5"), ("Max<2.5", "BbMx<2.5")),
    "b365": (("B365>2.5",), ("B365<2.5",)),
    "pin": (("P>2.5",), ("P<2.5",)),
    "bfe": (("BFE>2.5",), ("BFE<2.5",)),
}
OU_C = {
    "avg": (("AvgC>2.5",), ("AvgC<2.5",)),
    "max": (("MaxC>2.5",), ("MaxC<2.5",)),
    "b365": (("B365C>2.5",), ("B365C<2.5",)),
    "pin": (("PC>2.5",), ("PC<2.5",)),
    "bfe": (("BFEC>2.5",), ("BFEC<2.5",)),
}
AH = {
    "avg": (("AvgAHH", "BbAvAHH"), ("AvgAHA", "BbAvAHA")),
    "max": (("MaxAHH", "BbMxAHH"), ("MaxAHA", "BbMxAHA")),
    "b365": (("B365AHH",), ("B365AHA",)),
    "pin": (("PAHH",), ("PAHA",)),
    "bfe": (("BFEAHH",), ("BFEAHA",)),
}
AH_C = {
    "avg": (("AvgCAHH",), ("AvgCAHA",)),
    "max": (("MaxCAHH",), ("MaxCAHA",)),
    "b365": (("B365CAHH",), ("B365CAHA",)),
    "pin": (("PCAHH",), ("PCAHA",)),
    "bfe": (("BFECAHH",), ("BFECAHA",)),
}


def extra_columns(settings, matches):
    frames = []
    for league in settings.data.leagues:
        for path in sorted((Path(settings.paths.data) / "raw" / league).glob("*.csv")):
            season = path.stem
            raw = _read_raw(path)
            if raw.empty:
                continue
            m = matches[(matches.league == league) & (matches.season == season)]
            if m.empty:
                continue
            raw = raw[pd.to_numeric(raw.get("FTHG", raw.get("HG")), errors="coerce").notna()]
            raw = raw[raw["HomeTeam"].astype(str).str.strip() != ""]
            if len(raw) != len(m):
                continue  # alignment unsure: skip the season's extras
            df = pd.DataFrame(index=m.index)
            raw = raw.reset_index(drop=True)
            # Order of raw rows = file order; match frame is sorted by date/home: align by key.
            key_raw = raw["HomeTeam"].str.strip() + "|" + raw["AwayTeam"].str.strip()
            key_m = m["home"] + "|" + m["away"]
            pos = pd.Series(range(len(raw)), index=key_raw.values)
            if pos.index.duplicated().any():
                continue
            idx = pos.reindex(key_m.values).to_numpy()
            if np.isnan(idx.astype(float)).any():
                continue
            raw = raw.iloc[idx.astype(int)].set_index(m.index)
            for src, (o, u) in OU.items():
                df[f"ou_{src}_o"] = _odds(raw, o)
                df[f"ou_{src}_u"] = _odds(raw, u)
            for src, (o, u) in OU_C.items():
                df[f"ouc_{src}_o"] = _odds(raw, o)
                df[f"ouc_{src}_u"] = _odds(raw, u)
            for src, (h, a) in AH.items():
                df[f"ah_{src}_h"] = _odds(raw, h)
                df[f"ah_{src}_a"] = _odds(raw, a)
            for src, (h, a) in AH_C.items():
                df[f"ahc_{src}_h"] = _odds(raw, h)
                df[f"ahc_{src}_a"] = _odds(raw, a)
            for name, cands in (("ah_line", ("AHh", "BbAHh")), ("ahc_line", ("AHCh",))):
                v = pd.Series(np.nan, index=raw.index)
                for c in cands:
                    if c in raw.columns:
                        v = v.fillna(pd.to_numeric(raw[c], errors="coerce"))
                df[name] = v
            frames.append(df)
    return pd.concat(frames) if frames else pd.DataFrame(index=matches.index)


# --- walk-forward DC with lambdas ----------------------------------------------------------


def dc_walk_forward_lambdas(matches, half_life=365.0, refit_days=7, min_train=380, **kw):
    out = []
    for _, g in matches.groupby("league", sort=False):
        g = g.sort_values("date", kind="stable")
        dates = pd.to_datetime(g["date"]).to_numpy()
        ud, first = np.unique(dates, return_index=True)
        bounds = np.r_[first, len(g)]
        model = DixonColes(half_life, 10, **kw)
        last = None
        for j, d in enumerate(ud):
            nb = bounds[j]
            if nb < min_train:
                continue
            if last is None or (d - last) >= np.timedelta64(refit_days, "D"):
                model.fit(g.iloc[:nb], as_of=pd.Timestamp(d))
                last = d
            rows = g.iloc[nb : bounds[j + 1]]
            eg = model.expected_goals(rows)
            eg["rho"] = model.rho
            out.append(eg)
    return pd.concat(out)


def grids(lam, mu, rho, G=10):
    g = np.arange(G + 1)
    ph = poisson.pmf(g[None, :], lam[:, None])
    pa = poisson.pmf(g[None, :], mu[:, None])
    mat = ph[:, :, None] * pa[:, None, :]
    out = np.empty_like(mat)
    for r in np.unique(rho):
        sel = rho == r
        out[sel] = _tau_correct(mat[sel].copy(), lam[sel], mu[sel], float(r))
    return out


def market_probs(mat):
    G = mat.shape[1]
    i, j = np.meshgrid(np.arange(G), np.arange(G), indexing="ij")
    tot = i + j
    return {
        "p_h": (mat * (i > j)).sum(axis=(1, 2)),
        "p_d": (mat * (i == j)).sum(axis=(1, 2)),
        "p_a": (mat * (i < j)).sum(axis=(1, 2)),
        "p_over": (mat * (tot > 2.5)).sum(axis=(1, 2)),
        "p_btts": (mat * ((i > 0) & (j > 0))).sum(axis=(1, 2)),
    }


def margin_dist(mat):
    """P(home - away = d) for d in -G..G."""
    G = mat.shape[1] - 1
    out = np.zeros((mat.shape[0], 2 * G + 1))
    for i in range(G + 1):
        for j in range(G + 1):
            out[:, i - j + G] += mat[:, i, j]
    return out, G


def ah_ev(md, G, line, odds, side):
    """Expected profit per unit of an AH bet. side 'h': home with `line`; 'a': away with
    -line. Quarter lines split in two half stakes."""
    line = np.asarray(line, float)
    odds = np.asarray(odds, float)
    d = np.arange(-G, G + 1)

    def half(L):
        # adjusted margin for the side backed
        adj = (d[None, :] + L[:, None]) if side == "h" else (-d[None, :] - L[:, None])
        win = (md * (adj > 0)).sum(1)
        lose = (md * (adj < 0)).sum(1)
        return win * (odds - 1) - lose

    frac = np.abs(line * 4) % 2  # 1 for quarter lines
    q = np.isclose(frac, 1)
    ev = half(line)
    if q.any():
        ev = np.where(q, 0.5 * half(line - 0.25) + 0.5 * half(line + 0.25), ev)
    return ev


def ah_pnl(margin, line, odds, side):
    margin = np.asarray(margin, float)
    line = np.asarray(line, float)
    odds = np.asarray(odds, float)

    def half(L):
        adj = margin + L if side == "h" else -margin - L
        return np.where(adj > 0, odds - 1, np.where(adj < 0, -1.0, 0.0))

    q = np.isclose(np.abs(line * 4) % 2, 1)
    return np.where(q, 0.5 * half(line - 0.25) + 0.5 * half(line + 0.25), half(line))


def devig2(a, b):
    ia, ib = 1 / np.asarray(a, float), 1 / np.asarray(b, float)
    s = ia + ib
    return ia / s, ib / s


# --- strategies ----------------------------------------------------------------------------


def summarize(df):
    """df: rows with pnl (units), clv, season. Returns dev/hold/all summaries."""
    out = {}
    for name, sel in (
        ("dev", df.season.isin(DEV)),
        ("hold", df.season.isin(HOLD)),
        ("all", pd.Series(True, index=df.index)),
    ):
        d = df[sel]
        n = len(d)
        clv = d["clv"].dropna()
        out[name] = {
            "n": n,
            "roi": round(float(d.pnl.sum() / n), 4) if n else None,
            "clv": round(float(clv.mean()), 4) if len(clv) else None,
            "clv_n": int(len(clv)),
            "clv_pos": round(float((clv > 0).mean()), 3) if len(clv) else None,
        }
    return out


def weekly_cap(df, cap=5, key="edge"):
    df = df.sort_values(["date", key], ascending=[True, False])
    wk = pd.to_datetime(df.date).dt.isocalendar()
    grp = wk.year.astype(str) + "-" + wk.week.astype(str)
    return df[df.groupby(grp.values).cumcount() < cap]


def bets_1x2(rows, P, odds_src="avg", min_edge=0.05, max_edge=0.25, max_odds=5.0, cap=5):
    recs = []
    fair = devig_first_available(rows, "close")
    for o in ("h", "d", "a"):
        od = rows[f"odds_{odds_src}_{o}"]
        e = P[f"p_{o}"] * od - 1
        recs.append(pd.DataFrame({"o": o, "odds": od, "edge": e, "p": P[f"p_{o}"],
                                  "fair_p": fair[f"p_{o}"]}))
    allr = pd.concat(recs)
    priced = allr[(allr.odds > 1) & (allr.odds <= max_odds)]
    bad = priced[priced.edge > max_edge].index.unique()
    cand = priced[(priced.edge >= min_edge) & (priced.edge <= max_edge)]
    cand = cand[~cand.index.isin(bad)]
    cand = cand.sort_values("edge", ascending=False)
    cand = cand[~cand.index.duplicated()]
    cand = cand.join(rows[["date", "season", "result"]])
    cand = weekly_cap(cand, cap)
    won = cand.result.str.lower() == cand.o
    cand["pnl"] = np.where(won, cand.odds - 1, -1.0)
    cand["clv"] = cand.odds * cand.fair_p - 1
    return cand


def bets_ou(rows, X, pover, odds_src="avg", min_edge=0.05, max_edge=0.25, cap=5):
    po = pover
    oo, ou = X[f"ou_{odds_src}_o"], X[f"ou_{odds_src}_u"]
    eo, eu = po * oo - 1, (1 - po) * ou - 1
    # sharp close for CLV
    fo = pd.Series(np.nan, index=X.index)
    for src in ("pin", "bfe", "avg"):
        a, b = X[f"ouc_{src}_o"], X[f"ouc_{src}_u"]
        p, _ = devig2(a, b)
        fo = fo.fillna(pd.Series(p, index=X.index))
    side_over = eo >= eu
    edge = np.where(side_over, eo, eu)
    odds = np.where(side_over, oo, ou)
    fair = np.where(side_over, fo, 1 - fo)
    d = pd.DataFrame({"over": side_over, "edge": edge, "odds": odds, "fair_p": fair},
                     index=X.index).join(rows[["date", "season", "home_goals", "away_goals"]])
    d = d[(d.edge >= min_edge) & (d.edge <= max_edge) & d.odds.notna()]
    d = weekly_cap(d, cap)
    went_over = (d.home_goals + d.away_goals) > 2.5
    won = went_over == d.over
    d["pnl"] = np.where(won, d.odds - 1, -1.0)
    d["clv"] = d.odds * d.fair_p - 1
    return d


def bets_ah(rows, X, md, G, odds_src="avg", min_edge=0.05, max_edge=0.25, cap=5):
    line = X["ah_line"].to_numpy()
    oh, oa = X[f"ah_{odds_src}_h"].to_numpy(), X[f"ah_{odds_src}_a"].to_numpy()
    ok = np.isfinite(line) & np.isfinite(oh) & np.isfinite(oa)
    eh = np.full(len(X), np.nan)
    ea = np.full(len(X), np.nan)
    eh[ok] = ah_ev(md[ok], G, line[ok], oh[ok], "h")
    ea[ok] = ah_ev(md[ok], G, line[ok], oa[ok], "a")
    side_h = np.nan_to_num(eh, nan=-9) >= np.nan_to_num(ea, nan=-9)
    edge = np.where(side_h, eh, ea)
    odds = np.where(side_h, oh, oa)
    # CLV only when the closing line equals the opening line
    fh = np.full(len(X), np.nan)
    same = np.isclose(X["ahc_line"].to_numpy(), line)
    for src in ("pin", "bfe", "avg"):
        p, _ = devig2(X[f"ahc_{src}_h"], X[f"ahc_{src}_a"])
        fh = np.where(np.isnan(fh), p, fh)
    fh = np.where(same, fh, np.nan)
    fair = np.where(side_h, fh, 1 - fh)
    d = pd.DataFrame({"side_h": side_h, "edge": edge, "odds": odds, "fair_p": fair,
                      "line": line}, index=X.index)
    d = d.join(rows[["date", "season", "home_goals", "away_goals"]])
    d = d[(d.edge >= min_edge) & (d.edge <= max_edge) & np.isfinite(d.odds)]
    d = weekly_cap(d, cap)
    margin = (d.home_goals - d.away_goals).to_numpy()
    d["pnl"] = np.where(d.side_h, ah_pnl(margin, d.line, d.odds, "h"),
                        ah_pnl(margin, d.line, d.odds, "a"))
    d["clv"] = d.odds * d.fair_p - 1  # for AH a push makes this approximate
    return d


# --- stacking: multinomial logit on model + market log-odds, fitted on earlier seasons -----


def _mnl_fit(X, y, l2=1e-3):
    n, k = X.shape
    Y = np.eye(3)[y]

    def f(w):
        W = w.reshape(k, 3)
        Z = X @ W
        Z -= Z.max(1, keepdims=True)
        P = np.exp(Z)
        P /= P.sum(1, keepdims=True)
        ll = -(Y * np.log(P + 1e-15)).sum() / n + l2 * (w @ w)
        g = X.T @ (P - Y) / n + 2 * l2 * W
        return ll, g.ravel()

    res = minimize(f, np.zeros(k * 3), jac=True, method="L-BFGS-B")
    return res.x.reshape(k, 3)


def _mnl_pred(X, W):
    Z = X @ W
    Z -= Z.max(1, keepdims=True)
    P = np.exp(Z)
    return P / P.sum(1, keepdims=True)


def stack_feats(pm, pk):
    eps = 1e-9
    return np.column_stack([
        np.ones(len(pm)),
        np.log(pm[:, 0] + eps) - np.log(pm[:, 2] + eps),
        np.log(pm[:, 1] + eps) - np.log(pm[:, 2] + eps),
        np.log(pk[:, 0] + eps) - np.log(pk[:, 2] + eps),
        np.log(pk[:, 1] + eps) - np.log(pk[:, 2] + eps),
    ])


def stacked(rows, P_model, P_mkt):
    """Season-by-season expanding refit: season s predicted with weights fitted on seasons
    strictly before s (all leagues pooled). Returns probs + fitted weights per season."""
    order = rows.groupby("season")["date"].min().sort_values().index.tolist()
    ok = P_model.notna().all(1) & P_mkt.notna().all(1)
    pm = P_model[["p_h", "p_d", "p_a"]].to_numpy()
    pk = P_mkt[["p_h", "p_d", "p_a"]].to_numpy()
    y = rows["result"].map({"H": 0, "D": 1, "A": 2}).to_numpy()
    X = stack_feats(pm, pk)
    out = pd.DataFrame(np.nan, index=rows.index, columns=["p_h", "p_d", "p_a"])
    weights = {}
    for i, s in enumerate(order[1:], 1):
        tr = ok & rows.season.isin(order[:i])
        te = ok & (rows.season == s)
        if tr.sum() < 300 or te.sum() == 0:
            continue
        W = _mnl_fit(X[tr.to_numpy()], y[tr.to_numpy()])
        out.loc[te] = _mnl_pred(X[te.to_numpy()], W)
        weights[s] = np.round(W, 3).tolist()
    return out, weights


def logloss(P, res):
    if len(P) == 0:
        return float("nan")
    pos = res.map({"H": 0, "D": 1, "A": 2}).to_numpy().astype(int)
    p = P[["p_h", "p_d", "p_a"]].to_numpy()[np.arange(len(P)), pos]
    return float(-np.log(np.clip(p, 1e-15, 1)).mean())


# --- cached pipeline -----------------------------------------------------------------------


def prepared(leagues, kw=None):
    kw = kw or {}
    tag = "-".join(leagues) + json.dumps(kw, sort_keys=True)
    cache = TMP / f"prep-{abs(hash(tag))}.pkl"
    if cache.exists():
        return pickle.loads(cache.read_bytes())
    s = ensure_data(leagues)
    m = load_matches(s)
    X = extra_columns(s, m)
    lam = dc_walk_forward_lambdas(m, **kw)
    out = (m, X, lam)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(pickle.dumps(out))
    return out


def exp_probe(q):
    leagues = q.get("leagues", "E0").split(",")
    s = ensure_data(leagues)
    res = {}
    for lg in leagues:
        for p in sorted((Path(s.paths.data) / "raw" / lg).glob("*.csv")):
            raw = _read_raw(p)
            cols = [c for c in raw.columns if (">2.5" in c or "<2.5" in c or "AH" in c
                    or c.startswith("BFE") or c.startswith("PS") or c.startswith("P"))]
            nn = {c: round(float(pd.to_numeric(raw[c], errors="coerce").notna().mean()), 2)
                  for c in cols}
            res[f"{lg}/{p.stem}"] = nn
    return res


def exp_sources(q):
    """What the candidate data sources for UCL/UPL return (shapes only)."""
    out = {}
    c = httpx.Client(timeout=20, follow_redirects=True,
                     headers={"User-Agent": "football-predictor/0.1 (research; low-volume)"})
    tests = {
        "clubelo_fixtures": "http://api.clubelo.com/Fixtures",
        "espn_upl": "https://site.api.espn.com/apis/site/v2/sports/soccer/ukr.1/scoreboard",
        "espn_ucl": "https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.champions/scoreboard",
        "fdorg_cl_nokey": "https://api.football-data.org/v4/competitions/CL/matches",
        "fd_fixtures": "https://www.football-data.co.uk/fixtures.csv",
    }
    for name, url in tests.items():
        try:
            r = c.get(url)
            body = r.text
            info = {"status": r.status_code, "len": len(body)}
            if name.startswith("clubelo") and r.status_code == 200:
                lines = body.splitlines()
                info["header"] = lines[0][:600] if lines else ""
                countries = {}
                for ln in lines[1:]:
                    parts = ln.split(",")
                    if len(parts) > 2:
                        countries[parts[1]] = countries.get(parts[1], 0) + 1
                info["countries"] = countries
                info["sample"] = lines[1:4]
            if name.startswith("espn") and r.status_code == 200:
                js = r.json()
                ev = js.get("events", [])
                info["n_events"] = len(ev)
                info["leagues"] = [lg.get("name") for lg in js.get("leagues", [])]
                if ev:
                    comp = ev[0].get("competitions", [{}])[0]
                    info["first"] = ev[0].get("name"), ev[0].get("date")
                    info["has_odds"] = bool(comp.get("odds"))
                    info["odds_sample"] = comp.get("odds", [])[:1]
                    info["comp_keys"] = list(comp.keys())
                cal = js.get("leagues", [{}])[0].get("calendar", []) if js.get("leagues") else []
                info["calendar_len"] = len(cal)
            if name == "fd_fixtures" and r.status_code == 200:
                lines = body.splitlines()
                info["header"] = lines[0][:2000]
                info["divs"] = sorted({ln.split(",")[0] for ln in lines[1:] if ln})
            out[name] = info
        except Exception as exc:  # noqa: BLE001
            out[name] = {"error": type(exc).__name__, "msg": str(exc)[:200]}
    if q.get("espn_hist"):
        for lg in ("ukr.1", "uefa.champions"):
            try:
                r = c.get(f"https://site.api.espn.com/apis/site/v2/sports/soccer/{lg}/scoreboard",
                          params={"dates": q["espn_hist"], "limit": 1000})
                js = r.json()
                ev = js.get("events", [])
                done = [e for e in ev if e.get("status", {}).get("type", {}).get("completed")]
                withodds = sum(1 for e in ev if e.get("competitions", [{}])[0].get("odds"))
                out[f"hist_{lg}"] = {"status": r.status_code, "n": len(ev), "done": len(done),
                                     "with_odds": withodds,
                                     "first": ev[0].get("date") if ev else None,
                                     "last": ev[-1].get("date") if ev else None}
            except Exception as exc:  # noqa: BLE001
                out[f"hist_{lg}"] = {"error": str(exc)[:200]}
    return out


def exp_diag(q):
    leagues = q.get("leagues", "E0").split(",")
    m, X, lam = prepared(leagues)
    rows = m.loc[lam.index]
    mat = grids(lam.lam_home.to_numpy(), lam.lam_away.to_numpy(), lam.rho.to_numpy())
    mp = market_probs(mat)
    P = pd.DataFrame({k: mp[k] for k in ("p_h", "p_d", "p_a")}, index=rows.index)
    pre_pin = devig_first_available(rows, "odds", ("pin",))
    pre_avg = devig_first_available(rows, "odds", ("avg",))
    close = devig_first_available(rows, "close")
    res = {}
    for name, sel in (("dev", rows.season.isin(DEV)), ("hold", rows.season.isin(HOLD))):
        ok = sel & pre_avg.notna().all(1) & pre_pin.notna().all(1)
        res[f"logloss_{name}"] = {
            "n": int(ok.sum()),
            "dc": round(logloss(P[ok], rows.result[ok]), 4),
            "avg_pre": round(logloss(pre_avg[ok], rows.result[ok]), 4),
            "pin_pre": round(logloss(pre_pin[ok], rows.result[ok]), 4),
        }
        okc = sel & close.notna().all(1)
        res[f"logloss_close_{name}"] = {
            "n": int(okc.sum()),
            "dc": round(logloss(P[okc], rows.result[okc]), 4),
            "close": round(logloss(close[okc], rows.result[okc]), 4),
        }
    b = bets_1x2(rows, P)
    res["baseline_1x2_flat"] = summarize(b)
    b["edge_bin"] = pd.cut(b.edge, [0.05, 0.08, 0.12, 0.18, 0.25])
    res["baseline_by_edge"] = {
        str(k): {"n": len(g), "roi": round(float(g.pnl.mean()), 3),
                 "clv": round(float(g.clv.mean()), 3)}
        for k, g in b.groupby("edge_bin", observed=True)
    }
    res["baseline_by_outcome"] = {
        k: {"n": len(g), "roi": round(float(g.pnl.mean()), 3), "clv": round(float(g.clv.mean()), 3)}
        for k, g in b.groupby("o")
    }
    # margins
    ovr = {}
    for src in ("avg", "max", "b365", "pin", "bfe"):
        inv = sum(1 / rows[f"odds_{src}_{o}"] for o in ("h", "d", "a"))
        ovr[src] = round(float((inv - 1).mean()), 4)
    res["overround_1x2"] = ovr
    # O/U and AH availability + margins
    Xr = X.reindex(rows.index)
    res["ou_avail"] = {c: round(float(Xr[c].notna().mean()), 2) for c in Xr.columns
                       if c.startswith(("ou_", "ah_line", "ahc_line"))}
    # calibration of the model vs close (dev+hold)
    return res


def exp_strats(q):
    leagues = q.get("leagues", "E0").split(",")
    m, X, lam = prepared(leagues)
    rows = m.loc[lam.index]
    Xr = X.reindex(rows.index)
    mat = grids(lam.lam_home.to_numpy(), lam.lam_away.to_numpy(), lam.rho.to_numpy())
    mp = market_probs(mat)
    P = pd.DataFrame({k: mp[k] for k in ("p_h", "p_d", "p_a")}, index=rows.index)
    pre_avg = devig_first_available(rows, "odds", ("avg",))
    pre_pin = devig_first_available(rows, "odds", ("pin",))
    out = {}
    out["A_dc_avg_5"] = summarize(bets_1x2(rows, P))
    Pst, W = stacked(rows, P, pre_avg)
    ok = Pst.notna().all(1)
    out["B_stack_avg_3"] = summarize(bets_1x2(rows[ok], Pst[ok], min_edge=0.03))
    out["B_stack_weights_last"] = list(W.items())[-1] if W else None
    # log-loss of stacked vs market on the same rows
    ok2 = ok & pre_avg.notna().all(1)
    out["B_logloss"] = {n: {"stack": round(logloss(Pst[ok2 & rows.season.isin(S)],
                                                     rows.result[ok2 & rows.season.isin(S)]), 4),
                            "avg_pre": round(logloss(pre_avg[ok2 & rows.season.isin(S)],
                                                     rows.result[ok2 & rows.season.isin(S)]), 4)}
                        for n, S in (("dev", DEV), ("hold", HOLD))}
    okp = pre_pin.notna().all(1)
    out["C_pinpre_vs_avg_2"] = summarize(bets_1x2(rows[okp], pre_pin[okp], min_edge=0.02))
    out["C_pinpre_vs_b365_2"] = summarize(bets_1x2(rows[okp], pre_pin[okp], odds_src="b365",
                                                   min_edge=0.02))
    out["C_pinpre_vs_max_2_ref"] = summarize(bets_1x2(rows[okp], pre_pin[okp], odds_src="max",
                                                      min_edge=0.02))
    pover = pd.Series(mp["p_over"], index=rows.index)
    out["D_dc_ou_avg_5"] = summarize(bets_ou(rows, Xr, pover))
    md, G = margin_dist(mat)
    out["F_dc_ah_avg_5"] = summarize(bets_ah(rows, Xr, md, G))
    # market-anchored totals: shrink the model's P(over) toward the avg-implied one
    po_avg, _ = devig2(Xr["ou_avg_o"], Xr["ou_avg_u"])
    po_avg = pd.Series(po_avg, index=rows.index)
    for w in (0.5,):
        blendp = (w * pover + (1 - w) * po_avg).fillna(pover)
        out[f"E_ou_blend{w}_avg_3"] = summarize(bets_ou(rows, Xr, blendp, min_edge=0.03))
    out["ou_logloss"] = {}
    over = ((rows.home_goals + rows.away_goals) > 2.5).astype(float)
    for n, S in (("dev", DEV), ("hold", HOLD)):
        sel = rows.season.isin(S) & po_avg.notna()
        def ll(p, sel=sel):
            p = np.clip(p[sel], 1e-9, 1 - 1e-9)
            y = over[sel]
            return round(float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean()), 4)
        out["ou_logloss"][n] = {"dc": ll(pover), "avg_pre": ll(po_avg), "n": int(sel.sum())}
    return out


def exp_get(q):
    """Fetch a few candidate source URLs; report status, size and a short head."""
    c = httpx.Client(timeout=float(q.get("timeout", 25)), follow_redirects=True,
                     headers={"User-Agent": "Mozilla/5.0 (football-predictor research)"})
    out = {}
    for i, url in enumerate(q.get("urls", "").split("|")):
        if not url:
            continue
        try:
            r = c.get(url)
            out[url] = {"status": r.status_code, "len": len(r.text),
                        "ctype": r.headers.get("content-type"),
                        "head": r.text[: int(q.get("head", 600))]}
        except Exception as exc:  # noqa: BLE001
            out[url] = {"error": type(exc).__name__, "msg": str(exc)[:200]}
    return out


def exp_variants(q):
    """Pre-listed DC variants and simple rules, dev seasons only (holdout untouched)."""
    from football_predictor.model.elo import elo_probabilities

    leagues = q.get("leagues", "E0").split(",")
    out = {}
    variants = {
        "hl365": {},
        "hl180": {"half_life": 180.0},
        "hl270": {"half_life": 270.0},
        "hl540": {"half_life": 540.0},
        "noprior": {"prior_weight": 0.0},
    }
    m = None
    for name, kw in variants.items():
        m, X, lam = prepared(leagues, kw)
        rows = m.loc[lam.index]
        mat = grids(lam.lam_home.to_numpy(), lam.lam_away.to_numpy(), lam.rho.to_numpy())
        mp = market_probs(mat)
        P = pd.DataFrame({k: mp[k] for k in ("p_h", "p_d", "p_a")}, index=rows.index)
        pre = devig_first_available(rows, "odds", ("avg",))
        dev = rows.season.isin(DEV) & pre.notna().all(1)
        r = {"ll": round(logloss(P[dev], rows.result[dev]), 4),
             "ll_mkt": round(logloss(pre[dev], rows.result[dev]), 4)}
        b = bets_1x2(rows, P)
        r["bets_dev"] = summarize(b)["dev"]
        if name == "hl365":
            elo = elo_probabilities(m, k=20, home_adv=60)[["p_h", "p_d", "p_a"]].reindex(rows.index)
            bl = (P + elo) / 2
            r["elo_ll"] = round(logloss(elo[dev], rows.result[dev]), 4)
            r["blend_ll"] = round(logloss(bl[dev], rows.result[dev]), 4)
            r["blend_bets_dev"] = summarize(bets_1x2(rows, bl))["dev"]
            for me in (0.08, 0.12):
                r[f"min_edge_{me}"] = summarize(bets_1x2(rows, P, min_edge=me))["dev"]
            nod = P.copy()
            nod["p_d"] = 0.0  # never bet draws (draw prob only used for edge)
            r["no_draws"] = summarize(bets_1x2(rows, P.assign(p_d=P.p_d * 0)))["dev"]
            bfe = devig_first_available(rows, "odds", ("bfe",))
            okb = bfe.notna().all(1)
            r["bfe_rows"] = int(okb.sum())
            r["bfe_vs_avg_2"] = summarize(bets_1x2(rows[okb], bfe[okb], min_edge=0.02))
            r["bfe_vs_b365_2"] = summarize(bets_1x2(rows[okb], bfe[okb], odds_src="b365",
                                                    min_edge=0.02))
            r["bfe_vs_max_2"] = summarize(bets_1x2(rows[okb], bfe[okb], odds_src="max",
                                                   min_edge=0.02))
        out[name] = r
    return out


def exp_ucl(q):
    """Champions League: ESPN data check and walk-forward log-loss of the cup model."""
    from football_predictor.cups import fit_cup_model
    from football_predictor.data.espn import download_cups, load_cup_matches

    d = Path("/tmp/fp-lab")
    download_cups(d, pd.Timestamp("2026-12-14"), seasons_back=int(q.get("back", 5)))
    m = load_cup_matches(d)
    if q.get("counts"):
        g = m.groupby(["league", "season"])
        return {
            "n": {f"{k[0]}-{k[1]}": [int(len(v)), int(v.finished.sum()),
                                     int(len(set(v.home) | set(v.away)))] for k, v in g},
            "stages": m[m.league == "UCL"].groupby("stage").size().to_dict(),
            "upcoming_ucl": m[(m.league == "UCL") & ~m.finished].head(5)[
                ["kickoff", "home", "away", "stage"]].astype(str).to_dict("records"),
            "neutral": int(m.neutral.sum()),
        }
    hl, pw = float(q.get("hl", 730)), float(q.get("pw", 0))
    years = float(q.get("years", 4))
    seasons = q.get("seasons", "2324,2425").split(",")
    ucl = m[(m.league == "UCL") & m.finished & m.season.isin(seasons)]
    parts = []
    for _, g in ucl.groupby(ucl.date.dt.to_period("W")):
        as_of = g.date.min()
        tr = m[m.finished & (m.date < as_of) & (m.date >= as_of - pd.Timedelta(days=365 * years))]
        model = fit_cup_model(tr, as_of, half_life_days=hl, prior_weight=pw)
        p = model.predict(g)
        p["newh"] = [model.n_matches.get(t, 0.0) < 3 for t in g.home]
        p["newa"] = [model.n_matches.get(t, 0.0) < 3 for t in g.away]
        parts.append(p)
    P = pd.concat(parts)
    rows = ucl.loc[P.index]
    out = {}
    for season in seasons:
        sel = rows.season == season
        prior = m[(m.league == "UCL") & m.finished & (m.season < season)].result
        shares = prior.value_counts(normalize=True).reindex(["H", "D", "A"]).to_numpy(float)
        base = pd.DataFrame(np.tile(shares, (int(sel.sum()), 1)), index=rows.index[sel],
                            columns=["p_h", "p_d", "p_a"])
        main = sel & ~rows.stage.str.contains("qual")
        out[season] = {
            "n": int(sel.sum()), "ll": round(logloss(P.loc[sel, ["p_h", "p_d", "p_a"]],
                                                     rows.result[sel]), 4),
            "ll_base": round(logloss(base, rows.result[sel]), 4),
            "n_main": int(main.sum()),
            "ll_main": round(logloss(P.loc[main, ["p_h", "p_d", "p_a"]], rows.result[main]), 4),
            "n_new": int((P.newh | P.newa)[sel].sum()),
        }
    sel = rows.index
    out["all"] = {"ll": round(logloss(P[["p_h", "p_d", "p_a"]], rows.result), 4), "n": len(sel)}
    return out


EXPERIMENTS = {"ucl": exp_ucl, "variants": exp_variants, "get": exp_get, "probe": exp_probe, "sources": exp_sources, "diag": exp_diag,
               "strats": exp_strats}


def run(query: dict) -> dict:
    t0 = time.time()
    if os.environ.get("VERCEL_ENV") == "production":
        return {"error": "not in production"}
    exp = query.get("exp", "diag")
    try:
        result = EXPERIMENTS[exp](query)
    except Exception as exc:  # noqa: BLE001
        import traceback

        return {"error": repr(exc), "tb": traceback.format_exc()[-3000:]}
    return {"exp": exp, "seconds": round(time.time() - t0, 1), "result": result}


def _jsonable(o):
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    return o

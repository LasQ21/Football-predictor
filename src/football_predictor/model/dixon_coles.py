"""Dixon-Coles (1997) bivariate-Poisson-ish score model with time-decayed match weights.

    log lam_home = mu + home + att[h] + def[a]
    log lam_away = mu        + att[a] + def[h]

`def` is "goals conceded" strength (higher = worse defence). Identifiability: att and def are
each constrained to sum to zero by reparameterisation (the last team's value is minus the sum
of the others), so mu is the league-average log scoring rate.

Prior (penalty) on the team strengths, per team i with weighted match count
n_i = sum of the weights of i's training matches:

    penalty = 1/2 * sum_i [ ridge * (att_i^2 + def_i^2)
                            + k_i * ((att_i - P_att)^2 + (def_i - P_def)^2) ]
    k_i     = prior_weight * exp(-n_i / prior_fade)

i.e. a ridge toward a per-team prior mean: precision lam_i = ridge + k_i, mean
(k_i / lam_i) * (P_att, P_def). (P_att, P_def) is the *promoted-team prior*: the mean att/def of
the `n_weak` weakest (by att - def) *established* teams, those recently active with
n_i >= prior_fade, taken from a first fit with the plain ridge only. The second, final fit adds
the k_i term. So a newly promoted side (n_i ~ 0) starts at the strength of the weakest
established clubs rather than at league average, and its own results take over as it plays:
with the defaults (prior_weight 20, prior_fade 20) k_i is 20 at n_i = 0, ~10 after 14 matches,
~3 after a full season and negligible after two. Units: the penalty is on the same scale as the
weighted log-likelihood, where one match carries ~1.4 units of information about a team's
attack (its expected goals), so k_i = 20 is worth roughly 15 matches; equivalently a prior SD of
~0.22 around (P_att, P_def), about the spread of promoted teams' strengths. These values were
chosen from that reasoning, before looking at backtest results (strategy v2, 2026-12-14).
The weak `ridge` (default 1) toward league average keeps rarely-seen old teams finite.
When every team has a similar n_i (e.g. only one season of data), the k_i term is just an extra
uniform ridge: with sum-to-zero, sum_i k (x_i - P)^2 = k sum_i x_i^2 + const.

rho is the Dixon-Coles correction for the 0-0, 1-0, 0-1, 1-1 cells, which a pure independent
Poisson model gets wrong (mainly too few low-scoring draws).

Match weight = exp(-ln2 * age_days / half_life_days), age measured from `as_of`; matches whose
weight falls below `min_weight` are dropped before fitting (speed, negligible effect). The kept
weights are then rescaled so the most recent training match weighs 1 (so n_i and the penalties
mean the same whether `as_of` is the day after the last match or a year later).

The weighted log-likelihood is maximised with L-BFGS-B and an analytic gradient; one fit on a
few thousand matches takes milliseconds. Consecutive fits warm-start from the previous solution
(teams already known keep their values, new teams start at 0), which matters in walk-forward
use where the model is refitted hundreds of times.

Unknown teams at prediction time (typically promoted sides before they have played) get the
promoted-team prior (P_att, P_def) itself: promoted teams are usually among the weakest, so
"league average" would overrate them systematically.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.stats import poisson

LN2 = math.log(2.0)


def _tau_correct(mat: np.ndarray, lam: np.ndarray, mu: np.ndarray, rho: float) -> np.ndarray:
    """Apply the low-score correction in place to (n, G+1, G+1) score matrices, renormalise."""
    mat[:, 0, 0] *= 1.0 - lam * mu * rho
    mat[:, 0, 1] *= 1.0 + lam * rho
    mat[:, 1, 0] *= 1.0 + mu * rho
    mat[:, 1, 1] *= 1.0 - rho
    np.clip(mat, 0.0, None, out=mat)
    mat /= mat.sum(axis=(1, 2), keepdims=True)
    return mat


class DixonColes:
    """Fit/predict wrapper; see module docstring for the model and its conventions."""

    def __init__(
        self,
        half_life_days: float = 365.0,
        max_goals: int = 10,
        *,
        ridge: float = 1.0,
        prior_weight: float = 20.0,
        prior_fade: float = 20.0,
        rho_bounds: tuple[float, float] = (-0.2, 0.2),
        min_weight: float = 0.01,
        n_weak: int = 3,
    ) -> None:
        self.half_life_days = float(half_life_days)
        self.max_goals = int(max_goals)
        self.ridge = float(ridge)
        self.prior_weight = float(prior_weight)
        self.prior_fade = float(prior_fade)
        self.rho_bounds = rho_bounds
        self.min_weight = float(min_weight)
        self.n_weak = int(n_weak)
        self.teams: list[str] = []
        self.attack: dict[str, float] = {}
        self.defence: dict[str, float] = {}
        self.mu = 0.0
        self.home = 0.0
        self.rho = 0.0
        self.weak_attack = 0.0
        self.weak_defence = 0.0
        self.n_matches: dict[str, float] = {}
        self.as_of: pd.Timestamp | None = None
        self.n_iter = 0
        self._fitted = False

    # ------------------------------------------------------------------ fitting
    def fit(self, train: pd.DataFrame, as_of: pd.Timestamp) -> DixonColes:
        """Fit on `train` (Match frame rows) with weights decaying from `as_of`.

        The caller is responsible for passing only matches played before `as_of`; matches dated
        after it are not dropped but get weight 1 (age clipped at 0)."""
        as_of = pd.Timestamp(as_of)
        age = (as_of - pd.to_datetime(train["date"])).dt.days.to_numpy(dtype=float)
        w = np.exp(-LN2 * np.clip(age, 0.0, None) / self.half_life_days)
        keep = w >= self.min_weight
        tr = train.loc[keep]
        w = w[keep]
        if len(tr) == 0:
            raise ValueError("no training matches with non-negligible weight")
        # Rescale so the most recent training match weighs 1: only relative weights matter to
        # the likelihood, and this keeps the penalties' strength (in matches' worth) the same
        # however long after the last match `as_of` lies.
        w = w / w.max()

        teams = sorted(set(tr["home"]).union(tr["away"]))
        n = len(teams)
        if n < 2:
            raise ValueError("need at least two teams to fit")
        pos = {t: i for i, t in enumerate(teams)}
        hi = tr["home"].map(pos).to_numpy(dtype=np.intp)
        ai = tr["away"].map(pos).to_numpy(dtype=np.intp)
        x = tr["home_goals"].to_numpy(dtype=float)
        y = tr["away_goals"].to_numpy(dtype=float)
        last_date = pd.to_datetime(tr["date"]).to_numpy()

        n_w = np.bincount(hi, w, n) + np.bincount(ai, w, n)  # weighted matches per team
        days = last_date.astype("datetime64[D]").astype(np.int64)
        last = np.full(n, np.iinfo(np.int64).min)
        np.maximum.at(last, hi, days)
        np.maximum.at(last, ai, days)
        recent = last >= days.max() - 180  # played in the current/last season

        bounds = [(None, None), (None, None), self.rho_bounds] + [(None, None)] * (2 * (n - 1))
        theta = self._initial_theta(teams, x, y, w)
        # Stage 1: plain ridge toward league average -> strengths of the established teams.
        theta, nit = self._minimize(_make_objective(hi, ai, x, y, w, n, self.ridge), theta, bounds)
        _, _, _, att, de = _unpack(theta, n)
        p_att, p_def = self._promoted_prior(att, de, n_w, recent)
        # Stage 2: add the promoted-team prior, strongest for teams with few weighted matches.
        kappa = self.prior_weight * np.exp(-n_w / self.prior_fade)
        if self.prior_weight > 0:
            objective = _make_objective(
                hi, ai, x, y, w, n, self.ridge, kappa=kappa, prior=(p_att, p_def)
            )
            theta, nit2 = self._minimize(objective, theta, bounds)
            nit += nit2
        mu, home, rho, att, de = _unpack(theta, n)

        self.teams = teams
        self.attack = dict(zip(teams, att.tolist(), strict=True))
        self.defence = dict(zip(teams, de.tolist(), strict=True))
        self.n_matches = dict(zip(teams, n_w.tolist(), strict=True))
        self.mu, self.home, self.rho = float(mu), float(home), float(rho)
        self.weak_attack, self.weak_defence = p_att, p_def
        self.as_of = as_of
        self.n_iter = int(nit)
        self._fitted = True
        return self

    @staticmethod
    def _minimize(objective, theta0: np.ndarray, bounds) -> tuple[np.ndarray, int]:
        res = minimize(
            objective,
            theta0,
            jac=True,
            method="L-BFGS-B",
            bounds=bounds,
            options={"maxiter": 1000, "ftol": 1e-12, "gtol": 1e-7},
        )
        return res.x, int(res.nit)

    def _promoted_prior(self, att, de, n_w, recent) -> tuple[float, float]:
        """Mean att/def of the `n_weak` weakest (att - def) established teams: recently active
        with at least `prior_fade` weighted matches; falls back to all recent teams, then to
        all teams, when fewer than `n_weak` qualify."""
        for mask in (recent & (n_w >= self.prior_fade), recent, np.ones_like(recent)):
            cand = np.flatnonzero(mask)
            if cand.size >= min(self.n_weak, len(att)):
                break
        weakest = cand[np.argsort((att - de)[cand], kind="stable")[: self.n_weak]]
        return float(att[weakest].mean()), float(de[weakest].mean())

    def _initial_theta(self, teams: list[str], x: np.ndarray, y: np.ndarray, w: np.ndarray):
        """Warm start from the previous fit where possible, else from mean scoring rates."""
        n = len(teams)
        if self._fitted:
            att = np.array([self.attack.get(t, 0.0) for t in teams])
            de = np.array([self.defence.get(t, 0.0) for t in teams])
            att -= att.mean()
            de -= de.mean()
            mu, home = self.mu, self.home
            rho = float(np.clip(self.rho, *self.rho_bounds))
        else:
            att = np.zeros(n)
            de = np.zeros(n)
            mean_h = max(np.average(x, weights=w), 0.1)
            mean_a = max(np.average(y, weights=w), 0.1)
            mu = math.log(mean_a)
            home = math.log(mean_h / mean_a)
            rho = 0.0
        return np.concatenate([[mu, home, rho], att[:-1], de[:-1]])

    # --------------------------------------------------------------- prediction
    def _strengths(self, names) -> tuple[np.ndarray, np.ndarray]:
        att = np.array([self.attack.get(t, self.weak_attack) for t in names], dtype=float)
        de = np.array([self.defence.get(t, self.weak_defence) for t in names], dtype=float)
        return att, de

    def _lambdas(self, home: pd.Series | list, away: pd.Series | list):
        if not self._fitted:
            raise RuntimeError("DixonColes.predict called before fit")
        att_h, def_h = self._strengths(home)
        att_a, def_a = self._strengths(away)
        lam = np.exp(self.mu + self.home + att_h + def_a)
        mu = np.exp(self.mu + att_a + def_h)
        return lam, mu

    def expected_goals(self, rows: pd.DataFrame) -> pd.DataFrame:
        """Expected home and away goals (lam_home, lam_away) before the rho correction."""
        lam, mu = self._lambdas(rows["home"], rows["away"])
        return pd.DataFrame({"lam_home": lam, "lam_away": mu}, index=rows.index)

    def _score_matrices(self, lam: np.ndarray, mu: np.ndarray) -> np.ndarray:
        g = np.arange(self.max_goals + 1)
        ph = poisson.pmf(g[None, :], lam[:, None])
        pa = poisson.pmf(g[None, :], mu[:, None])
        mat = ph[:, :, None] * pa[:, None, :]
        return _tau_correct(mat, lam, mu, self.rho)

    def score_matrix(self, home: str, away: str) -> np.ndarray:
        """P(home goals = i, away goals = j) for i, j in 0..max_goals (rows = home goals)."""
        lam, mu = self._lambdas([home], [away])
        return self._score_matrices(lam, mu)[0]

    def predict(self, rows: pd.DataFrame) -> pd.DataFrame:
        """1X2 probabilities p_h, p_d, p_a for rows with `home`/`away` columns."""
        if len(rows) == 0:
            return pd.DataFrame(columns=["p_h", "p_d", "p_a"], index=rows.index, dtype=float)
        lam, mu = self._lambdas(rows["home"], rows["away"])
        mat = self._score_matrices(lam, mu)
        p_h = np.tril(mat, -1).sum(axis=(1, 2))
        p_d = np.trace(mat, axis1=1, axis2=2)
        p_a = np.triu(mat, 1).sum(axis=(1, 2))
        return pd.DataFrame({"p_h": p_h, "p_d": p_d, "p_a": p_a}, index=rows.index)


def _unpack(theta: np.ndarray, n: int):
    """Parameter vector [mu, home, rho, att_1..att_{n-1}, def_1..def_{n-1}] -> full vectors."""
    mu, home, rho = theta[0], theta[1], theta[2]
    af = theta[3 : 3 + n - 1]
    df = theta[3 + n - 1 :]
    att = np.append(af, -af.sum())
    de = np.append(df, -df.sum())
    return mu, home, rho, att, de


def _make_objective(
    hi,
    ai,
    x,
    y,
    w,
    n: int,
    ridge: float,
    *,
    kappa: np.ndarray | None = None,
    prior: tuple[float, float] = (0.0, 0.0),
):
    """Normalised negative penalised log-likelihood and its analytic gradient.

    Penalty: ridge/2 * |att|^2+|def|^2, plus, if `kappa` (one value per team) is given,
    sum_i kappa_i/2 * ((att_i - prior[0])^2 + (def_i - prior[1])^2). See the module docstring."""
    kap = np.zeros(n) if kappa is None else np.asarray(kappa, dtype=float)
    p_att, p_def = float(prior[0]), float(prior[1])
    m00 = np.flatnonzero((x == 0) & (y == 0))
    m01 = np.flatnonzero((x == 0) & (y == 1))
    m10 = np.flatnonzero((x == 1) & (y == 0))
    m11 = np.flatnonzero((x == 1) & (y == 1))
    w_total = w.sum()

    def f(theta: np.ndarray) -> tuple[float, np.ndarray]:
        mu, home, rho, att, de = _unpack(theta, n)
        eta_h = mu + home + att[hi] + de[ai]
        eta_a = mu + att[ai] + de[hi]
        lam = np.exp(eta_h)
        mub = np.exp(eta_a)
        # Poisson part (log-factorials dropped: constant in theta).
        ll = x * eta_h - lam + y * eta_a - mub
        g_h = x - lam  # d ll / d eta_h
        g_a = y - mub
        g_rho = np.zeros_like(lam)

        t = np.maximum(1.0 - lam[m00] * mub[m00] * rho, 1e-10)
        ll[m00] += np.log(t)
        c = lam[m00] * mub[m00] / t
        g_h[m00] -= c * rho
        g_a[m00] -= c * rho
        g_rho[m00] = -c

        t = np.maximum(1.0 + lam[m01] * rho, 1e-10)
        ll[m01] += np.log(t)
        g_h[m01] += lam[m01] * rho / t
        g_rho[m01] = lam[m01] / t

        t = np.maximum(1.0 + mub[m10] * rho, 1e-10)
        ll[m10] += np.log(t)
        g_a[m10] += mub[m10] * rho / t
        g_rho[m10] = mub[m10] / t

        t = max(1.0 - rho, 1e-10)
        ll[m11] += math.log(t)
        g_rho[m11] = -1.0 / t

        wg_h = w * g_h
        wg_a = w * g_a
        da, dd = att - p_att, de - p_def
        value = (
            -(w @ ll)
            + 0.5 * ridge * (att @ att + de @ de)
            + 0.5 * (kap @ (da * da) + kap @ (dd * dd))
        )
        d_att = np.bincount(hi, wg_h, n) + np.bincount(ai, wg_a, n)
        d_def = np.bincount(ai, wg_h, n) + np.bincount(hi, wg_a, n)
        g_att = -d_att + ridge * att + kap * da
        g_def = -d_def + ridge * de + kap * dd
        grad = np.empty_like(theta)
        grad[0] = -(wg_h.sum() + wg_a.sum())
        grad[1] = -wg_h.sum()
        grad[2] = -(w @ g_rho)
        grad[3 : 3 + n - 1] = g_att[:-1] - g_att[-1]  # chain rule through att_n = -sum(free)
        grad[3 + n - 1 :] = g_def[:-1] - g_def[-1]
        return value / w_total, grad / w_total

    return f

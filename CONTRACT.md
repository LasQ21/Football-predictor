# Internal interfaces (stage 1)

Shared by all modules. Change only by agreement; keep signatures exact.

## Match frame (output of `football_predictor.data.football_data.load_matches`)
A `pandas.DataFrame`, one row per finished match, sorted by `date` then `home`, index reset.

| column | type | meaning |
|---|---|---|
| `match_id` | str | `f"{league}-{season}-{date:%Y%m%d}-{home}-{away}"` |
| `league` | str | e.g. `E0` |
| `season` | str | e.g. `2425` |
| `date` | datetime64[ns] (naive, date only) | kick-off date |
| `home`, `away` | str | team names as in the CSV |
| `home_goals`, `away_goals` | int | full-time goals |
| `result` | str | `H`, `D` or `A` |
| `odds_{src}_{o}` | float, NaN if missing | pre-match odds, `src` in `avg, max, b365, pin, bfe` (`bfe` = Betfair Exchange), `o` in `h, d, a` |
| `close_{src}_{o}` | float, NaN if missing | closing odds, same `src`/`o` |

Rows with missing goals are dropped. Odds columns always exist (all-NaN if the season lacks them).

## Probabilities
Every model outputs a DataFrame indexed like the input rows it predicts, with columns
`p_h, p_d, p_a` (floats summing to 1 per row).

- `football_predictor.model.elo.elo_probabilities(matches, k, home_adv) -> DataFrame`
  Sequential, strictly pre-match: the row for a match uses only matches on earlier dates.
  Also adds columns `elo_home`, `elo_away` (pre-match ratings).
- `football_predictor.model.dixon_coles.DixonColes(half_life_days, max_goals)` with
  `.fit(train: DataFrame, as_of: pd.Timestamp) -> self` (weights decay from `as_of`)
  and `.predict(rows: DataFrame) -> DataFrame` (unknown teams -> the promoted-team prior = mean strengths of the 3 weakest established recent teams; teams with few weighted matches are shrunk toward it, see the module docstring).
- `football_predictor.model.walk_forward.dixon_coles_walk_forward(matches, half_life_days,
  max_goals, refit_days, min_train_matches) -> DataFrame` — predictions for every match after
  the first `min_train_matches`, each from a model fitted only on matches with earlier dates
  (refit every `refit_days`). Rows without enough history are omitted.
- `football_predictor.model.market.devig(odds_h, odds_d, odds_a) -> DataFrame[p_h,p_d,p_a]`
  proportional normalisation of 1/odds (NaN-safe).
- `football_predictor.model.market.devig_first_available(rows, kind="close"|"odds")` — per row,
  `devig` of the first of `SHARP_SOURCES = ("pin", "bfe", "avg")` with all three prices. Every
  "sharp reference" (closing market probabilities, CLV fair close, upcoming market probabilities)
  uses this order.
- `football_predictor.model.evaluate.log_loss(probs, result) / brier(probs, result)`.

## Betting
- `football_predictor.betting.staking.kelly_stake(p, odds, bankroll, cfg: BettingConfig) -> float`
  (0 if no bet; also 0 if the edge is outside `[min_edge, max_edge]`).
- `football_predictor.betting.staking.pick_bet(p_row, odds_row, cfg) -> Pick | None`: one outcome
  per match; None if any bettable outcome's edge exceeds `max_edge` (model error).
- `football_predictor.backtest.engine.run_backtest(matches, probs, cfg: BettingConfig)
  -> BacktestResult` with `.bets` DataFrame (one row per bet: match_id, date, season, outcome,
  p_model, odds, stake, pnl, bankroll_after, clv) and `.summary` dict
  (n_bets, staked, profit, roi, roi_ci90, mean_clv, share_clv_positive, max_drawdown,
  final_bankroll, initial_bankroll, by_season, killed_seasons, min_stake_skipped,
  min_stake_since, min_stake_seasons, flat). `flat` = 1-unit evaluation of every pick
  (n_bets, profit, roi, roi_ci90, mean_clv, share_clv_positive, by_season); its bets are in
  `.flat_bets`. `probs` must keep the
  original row index of `matches`.
- `football_predictor.backtest.gate.check_gate(summary, cfg: GateConfig) -> (bool, list[str])`.

String columns use pandas' `str` dtype: check with `is_string_dtype`, not `== object`.

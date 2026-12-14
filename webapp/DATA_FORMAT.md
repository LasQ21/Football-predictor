# `webapp/data/state.json` — format, version 1

The Mini App reads one JSON document in this format. In a plain browser (local preview) it is
the file `data/state.json` (or the file named by the `?data=` query parameter); inside Telegram
the same document comes from `GET /api/state` on Vercel, pushed there by the Mac (see "Remote
mode" at the end). A Python exporter writes it; the shipped file is demo data for Premier
League 2026/27.

General rules:

- UTF-8, `ensure_ascii=False` is fine. No `NaN`/`Infinity`: write `null` instead.
- Probabilities and percentages are **fractions** (`0.053` = 5.3 %). Money is UAH, a number.
- Timestamps are ISO 8601 in **UTC** with `Z` (`"2026-12-19T15:00:00Z"`). The app shows them in
  Kyiv time. Plain dates (`"2026-12-13"`) are calendar days, no time zone.
- Outcomes are always `"h"` (home win, П1), `"d"` (draw, Х), `"a"` (away win, П2).
- Team names everywhere are the football-data.co.uk CSV names (`"Man United"`,
  `"Nott'm Forest"`); display data comes from the `teams` map.
- Unknown extra keys are ignored. Any optional block may be missing: the app shows an empty state.

## Top level

| key | type | required | meaning |
|---|---|---|---|
| `schema_version` | int | yes | `1` |
| `generated_at` | ISO UTC | yes | when the exporter ran; shown as "Дані на …", flagged after 3 days |
| `league` | object | yes | `{ "code": "E0", "name": "Прем'єр-ліга", "season": "2627" }` (season as football-data writes it) |
| `mode` | string | yes | `"paper"` (settled paper bets exist; badge "Режим: паперовий (віртуальні гроші)") or `"backtest"` (no settled paper bets yet: `bankroll`/`summary`/`bets` are the historical backtest; badge "Режим: історичний бектест (паперовий банк ще не стартував)", the calculator sizes stakes on `betting.initial_bankroll` and applies no drawdown pause); there is no live mode |
| `model_name` | string | no | e.g. `"Діксон–Коулз"`, shown in the footer |
| `betting` | object | yes | staking parameters, see below |
| `bankroll` | object | yes | virtual bankroll, see below |
| `summary` | object | yes | stats of the settled paper bets |
| `gate` | object | no | result of `backtest.gate.check_gate` |
| `teams` | object | yes | team name → display data; must cover every team referenced below |
| `upcoming` | array | yes | upcoming matches (can be empty) |
| `cups` | array | no | European cup forecasts (model only, no odds), see "`cups[]`" |
| `bets` | array | yes | settled paper bets (can be empty) |
| `model` | object | no | out-of-sample model quality |
| `my_bets` | object | no | the user's real decisions sent from the app ("Поставив"/"Пропустив"), see below |
| `last_command`, `commands_done` | object, array | no | added by the Mac's relay to what it pushes to Vercel, see "Remote mode" |
| `pending_commands`, `agent_seen` | array, int/null | no | added by Vercel's `/api/state`, see "Remote mode" |

## `betting`

Copy of `betting:` from `config/settings.yaml`. The match screen's "Мій коефіцієнт"
calculator uses these values; nothing is hard-coded in the app (defaults in brackets apply only
if a key is missing).

| key | type | meaning |
|---|---|---|
| `initial_bankroll` | number | UAH [1000] |
| `min_edge` | fraction | bet only if `p * odds - 1 >= min_edge` [0.05] |
| `max_edge` | fraction | sanity filter: an edge above it (on a price `<= max_odds`) is treated as a model error: that outcome shows "Підозріло велика перевага — модель, ймовірно, помиляється" and nothing on the match is bet [0.25] |
| `max_odds` | number | never bet above these odds [5.0] |
| `kelly_fraction` | fraction | 0.25 = quarter Kelly [0.25] |
| `max_stake_pct` | fraction | stake cap as a share of the bankroll [0.03] |
| `min_stake` | number | UAH; a smaller Kelly stake means no bet [10] |
| `drawdown_kill` | fraction or null | betting pauses once the bankroll is this far below its peak [null] |
| `bet_odds`, `max_bets_per_round` | | shown nowhere yet; pass through |

Stake = `floor(min((p*odds-1)/(odds-1) * kelly_fraction, max_stake_pct) * B)`, then 0 if below
`min_stake` or if the edge is outside `[min_edge, max_edge]` — the same as
`betting.staking.kelly_stake`. `B` is `bankroll.current` in paper mode and
`betting.initial_bankroll` in backtest mode (the paper bankroll has not started yet).

## `bankroll`

```json
{ "initial": 1000, "current": 1053.3, "peak": 1053.3,
  "history": [ { "date": "2026-08-14", "bankroll": 1000 }, { "date": "2026-08-16", "bankroll": 1012.5 } ] }
```

`history` is sorted by date, oldest first, any number of points (the demo has 60). The equity
chart draws it with a dashed line at `initial`. In paper mode `current` is used for stakes and
`peak` (or the history maximum) for the drawdown pause; in backtest mode this block is the
historical simulation (labelled "Бектест на історії") and is not used for stakes or the pause.

## `summary`

```json
{ "n_bets": 25, "n_won": 10, "n_lost": 15, "staked": 392, "profit": 53.3,
  "roi": 0.136, "mean_clv": 0.0169, "max_drawdown": 0.0657 }
```

`roi` = profit / staked. `mean_clv` = mean of (bet odds / Pinnacle closing fair odds − 1);
where football-data has no Pinnacle close (from mid-2025/26), Betfair Exchange, else the market
average, stands in.
`max_drawdown` is a positive fraction (0.0657 = −6.6 % from the peak).

## `gate`

```json
{ "passed": false, "period": "2013/14–2025/26",
  "checks": [
    { "key": "min_bets", "label": "Ставок у бектесті", "value": 412, "threshold": 300, "op": ">=", "unit": "count", "ok": true },
    { "key": "min_mean_clv", "label": "Середній CLV", "value": -0.0042, "threshold": 0.0, "op": ">", "unit": "pct", "ok": false }
  ] }
```

One check per `gate:` key in `settings.yaml`. `label` is Ukrainian text shown as is; `unit` is
`"count"` or `"pct"` (value and threshold are then fractions); `op` is one of `>=`, `>`, `<=`, `<`.
Values are from the walk-forward backtest, not from the paper bets.

Optional, also from the backtest, never part of the pass/fail decision:

```json
"flat": { "n_bets": 1210, "roi": -0.031, "roi_ci90": [-0.072, 0.012], "mean_clv": -0.004 },
"min_stake_stop": { "since": "2019-03-02", "skipped": 412 }
```

- `flat`: every value pick of the strategy (same filters and weekly cap) settled at 1 unit, with
  no bankroll, no minimum stake and no drawdown stop, so it covers every season even when the
  Kelly bankroll ran dry. `roi` = profit per unit staked, `roi_ci90` a 90 % bootstrap interval,
  `mean_clv` as in `summary`. The Модель tab shows it as one line ("На фіксованих ставках: …").
- `min_stake_stop`: present when Kelly stakes fell below `min_stake` and picks were skipped
  ("банк замалий для мінімальної ставки"): first such date and the number of skipped picks.

## `teams`

```json
{ "Man United": { "code": "MUN", "name_uk": "Манчестер Юнайтед", "colors": ["#DA291C", "#FBE122"], "crest_url": null } }
```

Written from `config/teams.yaml`. `colors` = `[primary, secondary]` as `#RRGGBB`; the app draws
a generated shield/disc badge from them and colours the probability bars. `crest_url` is
optional: an `https://` URL or a path relative to `webapp/` of an image you have the right to
use; if it fails to load, the generated badge is shown. A team missing from the map still
renders (grey badge, first three letters, CSV name).

## `upcoming[]`

```json
{
  "match_id": "E0-2627-20261219-Brentford-Ipswich",
  "kickoff": "2026-12-19T15:00:00Z",
  "home": "Brentford", "away": "Ipswich",
  "p_model":  { "h": 0.656, "d": 0.185, "a": 0.159 },
  "p_market": { "h": 0.578, "d": 0.217, "a": 0.205 },
  "market_odds": { "h": 1.64, "d": 4.38, "a": 4.62 },
  "exp_goals": { "home": 2.22, "away": 1.16 },
  "score_grid": [[0.03, 0.03, 0.02, 0.01, 0.0, 0.0], ["… 6 rows of 6"]],
  "pick": { "outcome": "h", "odds": 1.64, "edge": 0.0749, "stake": 30 }
}
```

| key | required | meaning |
|---|---|---|
| `match_id` | yes | same format as the match frame (`CONTRACT.md`); also the key for the user's local notes |
| `kickoff` | yes | UTC; cards are grouped by Kyiv calendar day |
| `p_model` | yes | model probabilities, sum to 1 |
| `p_market` | no | de-vigged market probabilities (`model.market.devig`) |
| `market_odds` | no | the odds the stake was sized on (`betting.bet_odds`, e.g. market average); shown as the placeholder in "Мій коефіцієнт" and used when the user types nothing |
| `exp_goals` | no | Dixon–Coles expected goals, home and away |
| `score_grid` | no | `score_grid[i][j]` = P(home scores i, away scores j), i, j = 0…5 (exact scores; the rest of the mass is 6+ goals and is simply not shown). The app shows the grid and the top 5 cells |
| `markets` | no | other markets from the same Dixon–Coles score matrix, see below |
| `market_totals` | no | over/under 2.5 from the CSV average odds: `{ "line": 2.5, "over", "under" }` (de-vigged probabilities) and `odds_over`, `odds_under`; only when both prices exist |
| `pick` | no | `null` or the exporter's value bet (`staking.pick_bet` + `kelly_stake`): `outcome`, `odds`, `edge` (fraction), `stake` (UAH). Shown as the "Ставка: …" slip |

### `upcoming[].markets`

Built by `model/markets.py` from the full score matrix (up to 10 goals), so every number is the
same model as `p_model`. Probabilities, 4 decimals.

| key | shape |
|---|---|
| `totals` | `{ "0.5": {"over", "under"}, "1.5": …, "2.5": …, "3.5": …, "4.5": … }` (total goals) |
| `btts` | `{ "yes", "no" }` (both teams score) |
| `double_chance` | `{ "1x", "12", "x2" }` |
| `handicap` | list of `{ "line", "win", "push", "lose" }` for the home side, lines −2.5 … +2.5 (Asian handicap; `push` = stake back on whole lines). Fair odds = `(1 − push) / win` |
| `team_totals` | `{ "home": {"0.5", "1.5", "2.5"}, "away": … }` = P(team scores over the line) |
| `clean_sheet` | `{ "home", "away" }` = P(that team concedes nothing) |
| `margin` | `{ "home_2plus", "home_1", "draw", "away_1", "away_2plus" }` |

The app shows these under "Інші ринки" as probabilities and fair odds. No staking is done on
them: the research in `HANDOFF.md` found no edge on totals or handicaps either.

## `cups[]` (optional)

```json
{
  "code": "UCL", "name": "Ліга чемпіонів", "season": "2627",
  "upcoming": [
    { "match_id": "UCL-2627-20261209-Arsenal-Club Brugge", "kickoff": "2026-12-09T20:00:00Z",
      "home": "Arsenal", "away": "Club Brugge", "stage": "Загальний етап",
      "p_model": {"h": 0.71, "d": 0.17, "a": 0.12}, "exp_goals": {"home": 2.3, "away": 0.8},
      "score_grid": [["6 x 6"]], "markets": {"…": "as above"}, "new_in_europe": [] }
  ]
}
```

Only the next round (first future kickoff + 4 days). Results come from ESPN's public
scoreboard (`data/espn.py`, cached by calendar year in `data/espn/UCL/{year}.csv`); the model is a
Dixon–Coles fit on all UEFA club competitions, half-life 730 days, no promoted-team prior
(`cups.py`). There are no free odds for these matches, so there is no `p_market`, `pick` or
calculator. `new_in_europe` lists the sides (`"home"`, `"away"`) with fewer than 3 weighted
European matches: their strength is close to the average and the forecast is rough. Cup clubs
are added to `teams` (league display data wins when the club is already there, else ESPN's
abbreviation, colours and crest).

## `bets[]` (settled paper bets)

```json
{
  "match_id": "E0-2627-20261213-Fulham-Crystal Palace",
  "kickoff": "2026-12-13T14:00:00Z",
  "home": "Fulham", "away": "Crystal Palace",
  "outcome": "h", "p_model": 0.43, "odds": 2.56, "stake": 19,
  "closing_odds": 2.45, "clv": 0.065,
  "home_goals": 2, "away_goals": 1,
  "result": "won", "pnl": 29.64, "bankroll_after": 1053.3
}
```

`result` is `"won"`, `"lost"` or `"void"` (refund, `pnl` 0). `pnl` is net (+stake×(odds−1) or
−stake). `clv` as in `summary`. Order does not matter; the app sorts by `kickoff`, newest first.

## `model`

```json
{
  "n_matches": 4180, "period": "2014/15–2025/26",
  "log_loss": { "model": 0.9786, "market": 0.9712, "base_rate": 1.0621 },
  "brier":    { "model": 0.5803, "market": 0.5761, "base_rate": 0.6447 },
  "calibration": [ { "p": 0.15, "freq": 0.142, "n": 1630 } ]
}
```

All out of sample (walk-forward). `base_rate` = always predicting the historical H/D/A
frequencies. `calibration`: bins of predicted probability over all three outcomes pooled; `p` =
mean predicted probability in the bin, `freq` = observed frequency, `n` = number of
(match, outcome) pairs. `brier` and `calibration` are optional.

## `my_bets` (optional)

The user's own decisions, sent from the app with the `mark` command (see "Remote mode") and
stored by the Mac in the paper ledger, apart from the virtual bankroll: these are **real**
stakes at the user's real odds. Present only once at least one decision exists.

```json
"my_bets": {
  "summary": { "n_placed": 3, "n_skipped": 2, "n_settled": 2, "n_won": 1, "n_lost": 1,
               "n_void": 0, "n_pending": 1, "pending_stake": 100,
               "staked": 300, "profit": 45.5, "roi": 0.1517 },
  "bets": [
    { "match_id": "E0-2627-20261219-Brentford-Ipswich", "kickoff": "2026-12-19T15:00:00Z",
      "home": "Brentford", "away": "Ipswich",
      "action": "placed", "result": "won", "marked_at": "2026-12-18T09:12:00Z",
      "pick": { "outcome": "h", "odds": 1.64, "stake": 30 },
      "outcome": "h", "odds": 1.7, "stake": 200, "pnl": 140,
      "home_goals": 2, "away_goals": 0, "closing_odds": 1.6, "clv": 0.0312 },
    { "match_id": "E0-2627-20261219-Fulham-Everton", "kickoff": "2026-12-19T17:30:00Z",
      "home": "Fulham", "away": "Everton",
      "action": "skipped", "result": "skipped", "marked_at": "2026-12-18T09:13:00Z", "pick": null }
  ]
}
```

| key | meaning |
|---|---|
| `summary.staked`, `profit`, `roi` | over settled won/lost placed bets only (void and pending excluded); `roi` null when nothing is settled |
| `summary.pending_stake` | UAH on placed bets still waiting for a result |
| `bets[].action` | `"placed"` or `"skipped"` (an "undo" removes the entry) |
| `bets[].result` | `"pending"`, `"won"`, `"lost"`, `"void"` (refund) for placed bets; `"skipped"` for skipped ones |
| `bets[].pick` | the model's virtual pick on that match when the user marked it, or `null` |
| `outcome`, `odds`, `stake`, `pnl`, goals, `closing_odds`, `clv` | placed bets only; same meaning as in `bets[]`; `pnl` null until settled |

Sorted by `kickoff`, oldest first. There is no bankroll chain: the app does not know the user's
real balance. Every team referenced here is in `teams`.

## Remote mode (Telegram, via Vercel)

Inside Telegram the app does not read the static file: `remote.js` fetches `GET /api/state`
(the last state the Mac pushed, owner-only) and sends commands with `POST /api/command`.
Outside Telegram it falls back to `data/state.json` and commands are unavailable.

Commands (the Mac picks them up within about a minute while it is awake):

```json
{ "cmd": "mark", "match_id": "E0-2627-20261219-Brentford-Ipswich",
  "action": "placed", "outcome": "h", "odds": 1.7, "stake": 200 }
{ "cmd": "mark", "match_id": "…", "action": "skipped" }
{ "cmd": "mark", "match_id": "…", "action": "undo" }
{ "cmd": "refresh" }
```

For `placed`, `outcome`/`odds`/`stake` are optional and default to the virtual pick (odds of
another outcome: its `market_odds`). Validation: `odds` 1.01–1000, `stake` 0.01–1 000 000, numbers
not strings. The response is `202 {"ok": true, "queued": {"id", "ts", "by", …}}`; errors are
`{"error": "<Ukrainian text>"}` with 400 (bad command), 401 (not the owner / expired session:
reopen the app), 413, 429 (queue full) or 500.

A command not picked up in time is dropped: `refresh` after 10 minutes, `mark` after 12 hours
(the Mac then sends a Telegram message asking to mark again).

Extra keys in the `/api/state` response:

| key | meaning |
|---|---|
| `last_command` | `{ "id", "cmd", "status", "at", "match_id"?, "action"?, "error"? }` — the last command the Mac handled; `status` is `"done"`, `"failed"` (`error` is a Ukrainian reason), `"expired"`, `"invalid"` or briefly `"running"` |
| `commands_done` | the last 20 handled commands, `{ "id", "cmd", "status", "match_id", "error" }`, oldest first |
| `pending_commands` | queued commands the Mac has not reported yet (`{ "id", "ts", "cmd", … }`): show them as "чекає на Mac" |
| `agent_seen` | unix seconds of the Mac's last poll (null if unknown); older than a few minutes means the Mac is asleep or offline |

## Stored on the phone, not in this file

The app keeps the user's typed odds and "Поставив" / "Пропустив" marks in `localStorage`
(key `fp:mini:v1`, keyed by `match_id`). In remote mode the same marks are also sent as `mark`
commands and come back in `my_bets`, which is the source of truth across devices; if storage
is blocked the local copy lasts until the page closes.

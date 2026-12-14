# Стан проєкту (14.12.2026) — для продовження в новій сесії

## Готово
- Дані football-data.co.uk (АПЛ 2012/13–2026/27), моделі Elo + Dixon-Coles (з пріором для команд, що піднялися в лігу), walk-forward бектест, ставки за Келлі + оцінка на фіксованих ставках, звіти.
- Паперовий журнал ставок, експорт `state.json`, Telegram Mini App (`webapp/`), бот для Mac (`src/football_predictor/telegram`), relay Mac → Vercel (підпис Ed25519), API на Vercel з перевіркою Telegram initData.
- Емблеми: `config/teams_api.yaml` (посилання з football-data.org, файли не копіюються).
- Тести: pytest + `node --test tests/js/*.test.mjs`.

## Чесний результат бектесту
Модель не обігрує ринок: log-loss DC 0.974 проти ринку 0.958; на фіксованих ставках ROI −6.4% (90% ДІ −11.8% … −0.6%), CLV −5.5%. Гейт не пройдено → тільки паперовий режим.

## Залишилось
1. Рев'ю закрито (14.12.2026, друга сесія): пауза паперового банку тепер знімається з новим сезоном, як у бектесті (`export.paper_paused_seasons`); черга команд у Redis — атомарний `RPUSH` у транзакції (`_lib.js` `pushCommand`/`readQueue`); `min_stake_skipped` рахує в межах тижневого ліміту; DEPLOY.md описує `KV_REST_API_URL`/`KV_REST_API_TOKEN`; `install_bot.sh` чекає, доки launchd вивантажить старий агент, і ротує `bot.*.log`; `football_predictor.jsonl` ротується (5 МБ × 3), під launchd у stderr ідуть лише попередження.
2. Vercel: проєкт `football-predictor` (team `the-best-team1`), змінні `TG_BOT`, `TG_CHAT_ID`, `AGENT_PUBLIC_KEY`. Сховище Upstash Redis `kse-spark-bot` під'єднано (Production, Preview), свіжий код задеплоєно. Репозиторій до Vercel → Settings → Git не під'єднано: деплой вручну.
   - `AGENT_PUBLIC_KEY` на Vercel зараз від ключа старої хмарної сесії: після `webapp_keys.py` на Mac його треба замінити новим.
3. На Mac: `git clone`, `cp .env.example .env`, заповнити `TG_BOT`, `FOOTBALL_DATA_API_KEY`, `TG_CHAT_ID=1216741627`, `WEBAPP_URL=https://football-predictor-smoky.vercel.app`; `uv sync`; `uv run scripts/webapp_keys.py` (новий ключ → `AGENT_PUBLIC_KEY` на Vercel); `uv run scripts/download_data.py`; `uv run scripts/run_bot.py --once`; потім `deploy/install_bot.sh`.
4. Перевірити в Telegram: /start → кнопка Mini App, емблеми, «Поставив/Пропустив» доходять до бота.

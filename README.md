# Football Predictor

Прогнози футбольних матчів (Elo + Діксон–Коулз), пошук «цінних» ставок, чесний walk-forward
бектест, Telegram-бот і Mini App. Не порада робити ставки: усі підказки — паперові
(віртуальний банк); реальні ставки, якщо робите, — вручну й на власний ризик.

**Статус (14.12.2026): модель не пройшла гейт бектесту.** На історії АПЛ з 2013 року ROI і
середній CLV від'ємні, а log-loss моделі гірший за ринковий (≈0,974 проти 0,958): букмекер
оцінює матчі точніше. Тому бот веде лише віртуальний банк. Актуальні цифри — у
`reports/backtest_*.md`.

## Як запустити

### 1. Встановлення

```sh
uv sync
cp .env.example .env        # далі заповніть .env (пояснення — у самому файлі)
```

`.env` ніколи не комітьте й нікому не показуйте.

### 2. Дані

```sh
uv run scripts/download_data.py          # результати й коефіцієнти з football-data.co.uk
uv run scripts/fetch_teams.py            # (необов'язково) емблеми; потрібен FOOTBALL_DATA_API_KEY
```

Ліги й сезони — у `config/settings.yaml` (`data:`). Коли починається новий сезон, збільште
`last_season`.

### 3. Бектест

```sh
uv run scripts/backtest.py               # звіт у reports/, вердикт гейту
uv run scripts/backtest.py --model elo   # інша модель
```

### 4. Дані для застосунку вручну

```sh
uv run scripts/update_webapp.py          # завантажити, розрахувати ставки, написати webapp/data/state.json
uv run scripts/update_webapp.py --demo --offline   # синтетична ліга, без мережі
```

Подивитися сторінку в браузері: `cd webapp && python3 -m http.server 8000` →
http://127.0.0.1:8000.

### 5. Telegram-бот (на Mac)

1. Створіть бота в @BotFather, токен — у `.env` як `TG_BOT`.
2. Напишіть боту `/start`, потім `uv run scripts/telegram_chat_id.py` і впишіть число в `.env`
   як `TG_CHAT_ID`. Бот відповідає лише цьому акаунту.
3. Перевірка: `uv run scripts/run_bot.py --once` (одне оновлення, потім вихід).
4. Постійна робота: `deploy/install_bot.sh` (launchd: старт при вході, перезапуск при збої;
   логи — `logs/bot.err.log`). Зупинити:
   `launchctl bootout gui/$(id -u)/com.footballpredictor.bot`.

Бот оновлює дані щодня о 10:05 за Києвом і за 2 год до кожного матчу; пише лише коли є нові
підказки або розраховані ставки. Команди: `/picks`, `/bank`, `/refresh`, `/start`.
Якщо Mac спав, пропущене оновлення виконується після пробудження.

### 6. Mini App на Vercel

Коротко (детально — `webapp/DEPLOY.md`):

1. `uv run scripts/webapp_keys.py` → `WEBAPP_SIGNING_KEY` у `.env` і `AGENT_PUBLIC_KEY` для Vercel.
2. Новий проєкт на Vercel з Root Directory `webapp`, під'єднати Upstash Redis store
   (Storage → Connect Project).
3. Змінні на Vercel: `TG_BOT`, `TG_CHAT_ID`, `AGENT_PUBLIC_KEY` (`KV_REST_API_URL` і
   `KV_REST_API_TOKEN` — автоматично від Redis).
4. Адресу проєкту — у `.env` як `WEBAPP_URL`, перезапустити бота (`deploy/install_bot.sh`).

Позначки «Поставив»/«Пропустив» із застосунку потрапляють у журнал на Mac як ваші реальні
ставки (окремо від віртуального банку) і видно в `/bank`.

### Тести

```sh
uv run pytest -q
uv run ruff check
node --test tests/js/*.test.mjs        # API на Vercel (Node 22)
```

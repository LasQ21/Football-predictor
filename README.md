# Football Predictor

Прогнози футбольних матчів (Elo + Діксон–Коулз), пошук «цінних» ставок, чесний walk-forward
бектест, Telegram-бот і Mini App. Не порада робити ставки: усі підказки — паперові
(віртуальний банк); реальні ставки, якщо робите, — вручну й на власний ризик.

**Статус (14.12.2026): модель не пройшла гейт бектесту.** На історії АПЛ з 2013 року ROI і
середній CLV від'ємні, а log-loss моделі гірший за ринковий (≈0,974 проти 0,958): букмекер
оцінює матчі точніше. Тому бот веде лише віртуальний банк. Актуальні цифри — у
`reports/backtest_*.md`. Додаткове дослідження (інші параметри, ринки тотал і фора, ліги Англії,
Шотландії й Іспанії) теж не знайшло переваги: CLV скрізь ≈ −5%, див. `HANDOFF.md`.

Крім 1X2 застосунок показує інші ринки з тієї ж моделі (тотали, «обидві заб'ють», подвійний
шанс, азійські фори, індивідуальні тотали) і прогнози наступного туру Ліги чемпіонів
(результати з публічного табло ESPN, без коефіцієнтів і без ставок).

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

### 5. Бот і Mini App у хмарі (Vercel)

Бот працює на Vercel, Mac не потрібен (детально — `webapp/DEPLOY.md`):

1. Створіть бота в @BotFather. Напишіть йому `/start`, потім `uv run scripts/telegram_chat_id.py`
   (з токеном у `.env`) — це ваш `TG_CHAT_ID`. Бот відповідає лише цьому акаунту.
2. Проєкт на Vercel з кореня репозиторію (`vercel.json` усе налаштовує), під'єднати Upstash
   Redis store (Storage → Connect Project).
3. Змінні на Vercel: `TG_BOT`, `TG_CHAT_ID` (`KV_REST_API_URL` і `KV_REST_API_TOKEN` додає
   Redis). Redeploy.
4. Один раз відкрити `https://<проєкт>.vercel.app/api/bot`: перше оновлення і вебхук Telegram.

Бот оновлює дані щодня о 10:05 за Києвом і за 2 год до матчів (Vercel Cron будить його 4 рази на
день, а також застосунок і команди); пише лише коли є нові підказки або розраховані ставки.
Команди: `/picks`, `/bank`, `/refresh`, `/start`. Позначки «Поставив»/«Пропустив» із
застосунку бот записує як ваші реальні ставки (окремо від віртуального банку), видно в `/bank`.

### 6. Бот на Mac (необов'язково)

Старий режим: `uv run scripts/run_bot.py` (або `deploy/install_bot.sh` для launchd) і
`uv run scripts/webapp_keys.py` → `AGENT_PUBLIC_KEY` на Vercel. Не запускайте разом із
хмарним ботом.

### Тести

```sh
uv run pytest -q
uv run ruff check
node --test tests/js/*.test.mjs        # API на Vercel (Node 22)
```

# Бот і Mini App на Vercel

Усе працює в хмарі: Mac не потрібен. Один проєкт Vercel (корінь репозиторію) містить сайт
(`webapp/`), API застосунку (`api/*.js`) і самого бота (`api/bot.py`, Python).

```
Vercel Cron (4 рази на день) ─┐
Telegram (вебхук, /start /picks /bank /refresh) ─┼─▶ /api/bot (Python) ─▶ Upstash Redis
Mini App: команда або застарілі дані (будить бота) ─┘          ▲
Telegram Mini App ──initData (HMAC токеном бота)──▶ /api/state, /api/command ─┘
```

- **Розклад.** Vercel Cron викликає `/api/bot` о 10:05, 13:00, 16:00 і 19:00 за Києвом (UTC
  08:05/11/14/17; на Hobby час неточний у межах години). Бот сам вирішує, чи щось пора робити:
  щоденне оновлення о 10:05 і за 2 год до матчу (`schedule.py`). Додатково бота будять
  застосунок (після кожної позначки, а також коли дані старші за 30 хв) і команди в Telegram.
- **Дані** лежать у тому самому Upstash Redis, що й черга застосунку, ключі з префіксом
  `football-predictor:`: `state/state.json` (те, що бачить застосунок), `queue/commands`,
  `cloud/files/*` (журнал ставок, виконані команди, завантажені CSV, стиснені gzip, щоб не
  качати 15 сезонів щоразу), `cloud/meta.json`, `cloud/lock` (одне оновлення за раз).
- **Безпека.** `/api/state` і `/api/command` перевіряють `initData` Telegram токеном бота
  (HMAC-SHA256), свіжість `auth_date` (до 24 год) і що користувач — власник (`TG_CHAT_ID`).
  Вебхук Telegram перевіряється заголовком `X-Telegram-Bot-Api-Secret-Token` (виводиться з
  токена бота, окремої змінної не треба). Виклик `/api/bot` без секрету лише виконує те, що вже
  пора виконати, тож нічого не ламає. Токен бота ніколи не пишеться в логи.
- **Вебхук** бот реєструє сам під час першого запуску в production (і знову, якщо змінився
  токен або адреса). Тому після зміни токена досить зробити Redeploy і відкрити `/api/bot`.

## Змінні середовища (Vercel → Settings → Environment Variables)

| змінна | звідки |
|---|---|
| `TG_BOT` | токен бота від @BotFather |
| `TG_CHAT_ID` | ваш chat id (бот відповідає лише йому) |
| `KV_REST_API_URL`, `KV_REST_API_TOKEN` | з'являються самі, коли під'єднуєте Upstash Redis store (Storage → store → Connect Project) |
| `WEBAPP_URL` | необов'язково: адреса застосунку, якщо не `https://<проєкт production>.vercel.app` |

Ключ football-data.org (`FOOTBALL_DATA_API_KEY`) у хмарі не потрібен: результати й розклад
беруться з football-data.co.uk без ключа, а емблеми вже лежать у `config/teams_api.yaml`.
`AGENT_PUBLIC_KEY` потрібен лише якщо бот працює на Mac (нижче).

## Кроки (новий проєкт)

1. vercel.com → Add New → Project → репозиторій. Root Directory — корінь (порожньо),
   Framework Preset: Other. `vercel.json` сам задає `outputDirectory: webapp`, функцію і cron.
2. Storage → Upstash Redis store → Connect Project → цей проєкт (Production і Preview).
3. Додайте `TG_BOT` і `TG_CHAT_ID`, зробіть Redeploy.
4. Відкрийте `https://<проєкт>.vercel.app/api/bot` один раз: перше оновлення (~40 с) і
   реєстрація вебхука. Далі все йде за розкладом.
5. Telegram: `/start` → кнопка застосунку.

Регіон функцій краще ставити поруч із Redis (Settings → Functions, у нас `fra1`).

## Бот на Mac (необов'язково)

Старий режим лишився: `scripts/run_bot.py` + `AGENT_PUBLIC_KEY`/`WEBAPP_SIGNING_KEY`
(`scripts/webapp_keys.py`), Mac надсилає дані через `/api/agent/*`. Не запускайте обидва
режими одночасно з одним токеном: Telegram віддає оновлення або вебхуку, або опитуванню
(`run_bot.py` знімає вебхук).

## Локальна перевірка

- Python: `uv run pytest -q` (хмарний бот — `tests/test_cloud.py`, без мережі).
- API (Node 22): `node --test tests/js/*.test.mjs`.
- Сторінка без Telegram: `uv run scripts/update_webapp.py --demo --offline`, потім
  `cd webapp && python3 -m http.server 8000` → http://127.0.0.1:8000.

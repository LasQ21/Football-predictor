# Mini App на Vercel

Як це працює: Mac нічого не приймає ззовні, лише сам ходить у мережу.

```
Mac (scripts/run_bot.py)  ──push state.json (підпис Ed25519)──▶  Vercel /api/agent/push ─▶ Blob
                          ◀──команди з застосунку (підпис)─────  Vercel /api/agent/command ◀─ Blob
Telegram Mini App  ──initData (HMAC токеном бота)──▶  Vercel /api/state, /api/command
```

- Vercel перевіряє `initData` Telegram токеном бота (HMAC-SHA256), свіжість `auth_date`
  (до 24 год) і що користувач — власник (`TG_CHAT_ID`). Усім іншим — 401.
- Запити Mac підписані приватним ключем Ed25519 з `.env` (`WEBAPP_SIGNING_KEY`); Vercel знає
  лише публічну половину (`AGENT_PUBLIC_KEY`) і відкидає підписи, старші за 5 хв.
- Дані й черга команд лежать у приватному Vercel Blob. Команда `refresh` живе 10 хв, `mark`
  12 год: якщо Mac спав довше, команда не виконається (про пропущену позначку прийде
  повідомлення в Telegram).
- Ліміти Blob на Hobby: Mac надсилає дані лише коли вони змінились і не частіше разу на 30 хв
  (крім оновлень за розкладом і команд), опитування черги читає кешовану копію.

## Змінні середовища (Vercel → Settings → Environment Variables)

| змінна | звідки |
|---|---|
| `TG_BOT` | токен бота від @BotFather (той самий, що `TG_BOT` у `.env`) |
| `TG_CHAT_ID` | ваш chat id (той самий, що в `.env`) |
| `AGENT_PUBLIC_KEY` | друкує `uv run scripts/webapp_keys.py` |
| `BLOB_READ_WRITE_TOKEN` | з'являється сам, коли під'єднуєте Blob store до проєкту |

## Кроки

1. На Mac: `uv run scripts/webapp_keys.py` — додасть `WEBAPP_SIGNING_KEY` у `.env` і надрукує
   `AGENT_PUBLIC_KEY=...`.
2. vercel.com → Add New → Project → імпортуйте репозиторій. **Root Directory: `webapp`**,
   Framework Preset: Other, Build Command — порожньо. (Або з терміналу: `cd webapp && npx vercel`.)
3. Storage → Create → Blob, доступ **Private**, Connect to project (усі середовища).
4. Додайте `TG_BOT`, `TG_CHAT_ID`, `AGENT_PUBLIC_KEY` (Production) і зробіть Redeploy.
5. Скопіюйте адресу (`https://<проєкт>.vercel.app`) у `.env` як `WEBAPP_URL=` і перезапустіть
   бота (`deploy/install_bot.sh`). Бот сам поставить кнопку меню «Прогнози»; `/start` покаже
   кнопку застосунку.
6. Перевірка: відкрийте застосунок у Telegram. «Mac ще не надсилав даних» → бот не запущений
   або `WEBAPP_URL`/ключ не збігаються (дивіться `logs/bot.err.log`). 401 → не той `TG_BOT` чи
   `TG_CHAT_ID` на Vercel.

`.vercelignore` не пускає на Vercel `data/` (локальний `state.json` з реальними даними), тож
поза Telegram розгорнутий сайт даних не показує.

## Локальна перевірка

- Python: `uv run pytest -q`.
- API (потрібен Node 22): `node --test tests/js/*.test.mjs`.
- Сторінка без Telegram: `uv run scripts/update_webapp.py --demo --offline`, потім
  `cd webapp && python3 -m http.server 8000` → http://127.0.0.1:8000 (дані з `data/state.json`).

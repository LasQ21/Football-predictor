# Стан проєкту (14.12.2026) — для продовження в новій сесії

## Готово
- Дані football-data.co.uk (АПЛ 2012/13–2026/27), моделі Elo + Dixon-Coles (з пріором для команд, що піднялися в лігу), walk-forward бектест, ставки за Келлі + оцінка на фіксованих ставках, звіти.
- Паперовий журнал ставок, експорт `state.json`, Telegram Mini App (`webapp/`), бот для Mac (`src/football_predictor/telegram`), relay Mac → Vercel (підпис Ed25519), API на Vercel з перевіркою Telegram initData.
- Емблеми: `config/teams_api.yaml` (посилання з football-data.org, файли не копіюються).
- Тести: pytest + `node --test tests/js/*.test.mjs`.

## Чесний результат бектесту
Модель не обігрує ринок: log-loss DC 0.974 проти ринку 0.958; на фіксованих ставках ROI −6.4% (90% ДІ −11.8% … −0.6%), CLV −5.5%. Гейт не пройдено → тільки паперовий режим.

## Залишилось
1. Незалежне рев'ю зроблено (190 pytest + 38 JS тестів, витоків майбутнього в бектесті немає, арифметика перерахована незалежно). Відкриті пункти:
   - Паперова пауза після просідання −30% (`export.py` `select_picks`) ніколи не знімається — треба скидати пік на початку сезону, як у бектесті.
   - Черга команд на Vercel: read-modify-write; зробити атомарний `RPUSH` у Redis (`webapp/api/command.js`, `_lib.js`).
   - `min_stake_skipped` не враховує тижневий ліміт (завищене число в звіті).
   - DEPLOY.md: дописати `KV_REST_API_URL`/`KV_REST_API_TOKEN`; `install_bot.sh`: пауза між `bootout` і `bootstrap`; ротація логів.
2. Vercel: проєкт `football-predictor` (team `the-best-team1`) створено, змінні `TG_BOT`, `TG_CHAT_ID`, `AGENT_PUBLIC_KEY` додано.
   - Підключити сховище Upstash Redis `kse-spark-bot` до проєкту (Vercel → Storage → kse-spark-bot → Connect Project) — API читає `KV_REST_API_URL`/`KV_REST_API_TOKEN`, ключі з префіксом `football-predictor:`. Blob не використовувати: ліміт команди вичерпано.
   - Production уже задеплоєно з цього репозиторію (Root Directory = `webapp`): https://football-predictor-smoky.vercel.app. Для автодеплою на кожен push підключити репозиторій у Vercel → Settings → Git.
3. На Mac: `git clone`, створити `.env` за `.env.example` (FOOTBALL_DATA_API_KEY, TG_BOT, TG_CHAT_ID=1216741627, WEBAPP_URL=https://football-predictor-smoky.vercel.app), `uv run scripts/webapp_keys.py` (новий ключ → оновити `AGENT_PUBLIC_KEY` на Vercel), `uv run scripts/download_data.py`, `uv run scripts/run_bot.py --once`, потім `deploy/install_bot.sh`.
4. Перевірити в Telegram: /start → кнопка Mini App, емблеми, «Поставив/Пропустив» доходять до бота.

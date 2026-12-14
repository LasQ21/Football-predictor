# Стан проєкту (14.12.2026) — для продовження в новій сесії

## Готово
- Дані football-data.co.uk (АПЛ 2012/13–2026/27), моделі Elo + Dixon-Coles (з пріором для команд, що піднялися в лігу), walk-forward бектест, ставки за Келлі + оцінка на фіксованих ставках, звіти.
- Паперовий журнал ставок, експорт `state.json`, Telegram Mini App (`webapp/`), API на Vercel (`api/*.js`) з перевіркою Telegram initData.
- **Бот у хмарі** (14.12.2026): `api/bot.py` → `src/football_predictor/cloud.py`. Vercel Cron 4 рази на день, вебхук Telegram, будить і застосунок. Дані, журнал і завантажені CSV — в Upstash Redis `kse-spark-bot` (префікс `football-predictor:`). Mac більше не потрібен; режим Mac (`scripts/run_bot.py`, relay з підписом Ed25519) лишився як запасний.
- Емблеми: `config/teams_api.yaml` (посилання з football-data.org, файли не копіюються).
- Тести: pytest (зокрема `tests/test_cloud.py`) + `node --test tests/js/*.test.mjs`.

## Чесний результат бектесту
Модель не обігрує ринок: log-loss DC 0.974 проти ринку 0.958; на фіксованих ставках ROI −6.4% (90% ДІ −11.8% … −0.6%), CLV −5.5%. Гейт не пройдено → тільки паперовий режим.

## Vercel
- Проєкт `football-predictor` (team `the-best-team1`), Root Directory — корінь репозиторію, регіон функцій `fra1`, `vercel.json`: `outputDirectory: webapp`, функція `api/bot.py` (300 с), cron. Репозиторій до Vercel → Settings → Git не під'єднано: деплой вручну (або під'єднати Git).
- Змінні: `TG_BOT`, `TG_CHAT_ID`, `KV_*` від Redis. `AGENT_PUBLIC_KEY` потрібен лише для бота на Mac. `FOOTBALL_DATA_API_KEY` у хмарі не потрібен.
- Перший запуск у хмарі: ~40 с (качає 15 сезонів), далі idle-виклик ~0 с, оновлення ~15 с.

## Залишилось
1. Новий токен бота через /revoke у @BotFather (старий потрапив у чат) → `TG_BOT` на Vercel → Redeploy → відкрити `https://football-predictor-smoky.vercel.app/api/bot` (перереєструє вебхук).
2. Перевірити в Telegram: /start → кнопка Mini App, емблеми, «Поставив/Пропустив» доходять до бота.

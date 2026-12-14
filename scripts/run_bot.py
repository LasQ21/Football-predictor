"""Run the Telegram bot (with its schedule and the Mini App relay) until stopped.

    uv run scripts/run_bot.py              # normal run (deploy/install_bot.sh keeps it alive)
    uv run scripts/run_bot.py --offline    # no downloads: use the data already on disk
    uv run scripts/run_bot.py --once       # one update + push to the Mini App, then exit

Needs TG_BOT and TG_CHAT_ID in .env; WEBAPP_URL and WEBAPP_SIGNING_KEY for the Mini App
(without them the bot still works, the app just gets no fresh data).
"""

from __future__ import annotations

import argparse
import asyncio

from football_predictor.agent import Agent
from football_predictor.config import get_secrets, get_settings
from football_predictor.log import get_logger, setup_logging
from football_predictor.telegram import bot
from football_predictor.wake import watch_for_wake

log = get_logger("run_bot")


def start_relay(rt: bot.BotRuntime, url: str | None, key_b64: str | None):
    if not (url and key_b64):
        log.warning("webapp_disabled", reason="WEBAPP_URL or WEBAPP_SIGNING_KEY missing in .env")
        return None
    from football_predictor.webapp.relay import Relay, load_key

    try:
        relay = Relay(
            url, load_key(key_b64), rt.agent, refresh=lambda: rt.update("app", push=False)
        )
    except Exception as exc:  # e.g. a mangled key: the bot must still run
        log.exception("relay_failed")
        rt.agent.send(f"⚠️ Зв'язок із застосунком не запущено: {type(exc).__name__}. "
                      "Перевірте WEBAPP_SIGNING_KEY (uv run scripts/webapp_keys.py).")  # fmt: skip
        return None
    rt.relay = relay
    return relay


async def serve(offline: bool, once: bool) -> None:
    s, secrets = get_settings(), get_secrets()
    if secrets.tg_bot is None:
        raise SystemExit("Немає TG_BOT у .env (токен від @BotFather).")
    if secrets.tg_chat_id is None:
        raise SystemExit("Немає TG_CHAT_ID у .env: надішліть боту /start, потім "
                         "uv run scripts/telegram_chat_id.py")  # fmt: skip
    loop = asyncio.get_running_loop()
    app = bot.build_app(secrets.tg_bot.get_secret_value())
    agent = Agent(s, bot.make_notifier(app, secrets.tg_chat_id, loop), offline=offline)
    rt = bot.BotRuntime(app, agent, secrets.tg_chat_id, secrets.webapp_url)
    key = secrets.webapp_signing_key.get_secret_value() if secrets.webapp_signing_key else None

    if once:
        await app.initialize()
        try:
            relay = start_relay(rt, secrets.webapp_url, key)
            res = await asyncio.to_thread(agent.update, "once")
            if res is not None and relay is not None:
                pushed = await relay.push_safely(force=True)
                print("Надіслано в застосунок." if pushed else "У застосунок не надіслано.")
            print(agent.picks_text())
        finally:
            await app.shutdown()
        return

    bot.register_handlers(app, rt)
    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    await rt.set_menu_button()
    relay = start_relay(rt, secrets.webapp_url, key)
    relay_task = asyncio.create_task(relay.run()) if relay else None

    rt.schedule_daily()
    rt.schedule_kickoffs(agent.current_state())
    await rt.catch_up()
    watcher = asyncio.create_task(watch_for_wake(rt.on_wake))
    log.info("bot_started", relay=relay is not None)
    try:
        await asyncio.Event().wait()
    finally:
        watcher.cancel()
        if relay_task:
            relay_task.cancel()
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--offline", action="store_true", help="do not download anything")
    parser.add_argument("--once", action="store_true", help="one update + push, then exit")
    args = parser.parse_args()
    setup_logging(get_settings().paths.logs)
    asyncio.run(serve(args.offline, args.once))


if __name__ == "__main__":
    main()

"""Find your Telegram chat id: send any message to your bot first, then run
    uv run scripts/telegram_chat_id.py
and put the printed number into .env as TG_CHAT_ID.

Run it while scripts/run_bot.py is stopped (both read the same updates).
"""

from __future__ import annotations

import httpx

from football_predictor.config import get_secrets


def chats_from_updates(data: dict) -> dict[int, str]:
    """chat id -> who, from a getUpdates response."""
    chats: dict[int, str] = {}
    for upd in data.get("result") or []:
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            chats[chat["id"]] = chat.get("username") or chat.get("first_name") or ""
    return chats


def main() -> None:
    token = get_secrets().tg_bot
    if token is None:
        raise SystemExit("Немає TG_BOT у .env")
    url = f"https://api.telegram.org/bot{token.get_secret_value()}/getUpdates"
    try:
        data = httpx.get(url, timeout=20).json()
    except httpx.HTTPError as exc:  # the URL holds the token: never print it
        raise SystemExit(f"Telegram недоступний: {type(exc).__name__}") from None
    if not data.get("ok"):
        raise SystemExit(f"Помилка Telegram: {data.get('description')}")
    chats = chats_from_updates(data)
    if not chats:
        print("Повідомлень ще немає: надішліть боту /start у Telegram і запустіть знову.")
    for cid, who in chats.items():
        print(f"TG_CHAT_ID={cid}    ({who})")


if __name__ == "__main__":
    main()

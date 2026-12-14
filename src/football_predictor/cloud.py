"""The bot in the cloud: one Vercel Function (api/bot.py) does what the Mac bot did.

Nothing runs between requests, so everything the Mac kept on disk lives in Upstash Redis (the
same store the Mini App's API uses, keys prefixed `football-predictor:`):

- `state/state.json`: what /api/state serves (state.json + the command log, as the relay pushed);
- `queue/commands`: the Mini App's commands, RPUSHed by api/command.js;
- `cloud/files/<path>`: the files under <paths.data> (paper ledger, done commands, downloaded
  seasons and fixtures), gzipped, so a cold start does not download 15 seasons again;
- `cloud/meta.json`: what the agent remembers between runs (warnings sent, outage reported,
  webhook registered).

A request (`handle_http`) is one of:
- a Telegram update (webhook, `X-Telegram-Bot-Api-Secret-Token` checked): /start, /picks,
  /bank, /refresh, /help for the owner, one polite refusal an hour for anyone else;
- a wake-up (Vercel Cron, the Mini App after a tap, or a browser): runs the queued commands,
  then the update pipeline only if a scheduled run is due (daily 10:05 Kyiv, 2 h before a
  kick-off; schedule.py). A wake-up needs no secret because it can do nothing that is not due.

One run at a time: a Redis lock (`cloud/lock`, expires by itself). The Telegram webhook and the
chat menu button are (re)registered on a production run whenever the URL or the token changes.
The bot token is never logged: Telegram errors are reported by type only."""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import hmac
import json
import logging
import os
import secrets as _secrets
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from football_predictor.agent import Agent, short_error
from football_predictor.config import Settings, load_settings
from football_predictor.log import RedactSecrets, get_logger
from football_predictor.paper import Ledger
from football_predictor.schedule import catch_up_due
from football_predictor.telegram import texts
from football_predictor.webapp.relay import RELAY_FILE, Relay

log = get_logger(__name__)

PREFIX = "football-predictor:"
K_STATE = "state/state.json"  # = api/_lib.js STATE
K_QUEUE = "queue/commands"  # = api/_lib.js KV_QUEUE (without the prefix)
K_FILES = "cloud/files"
K_META = "cloud/meta.json"
K_LOCK = "cloud/lock"
LOCK_S = 290  # a little under the function's maxDuration (vercel.json)
REFRESH_MIN_AGE_S = 120  # a refresh right after an update reuses it
RETRY_AFTER_S = 15 * 60  # a failed scheduled update is retried at most this often
MAX_PASSES = 3  # commands that arrive while we run are picked up before we stop
MAX_LEN = 4000

INTRO = "Прогнози футбольних матчів. Гроші у підказках віртуальні; це не порада робити ставки."
HELP = (
    "/picks — ставки-підказки (віртуальний банк)\n"
    "/bank — віртуальний банк і мої реальні ставки\n"
    "/refresh — оновити дані зараз\n"
    "/start — відкрити застосунок"
)
REFUSAL = "Вибачте, це приватний бот: він працює лише для свого власника."


# --- Redis (Upstash REST) ---------------------------------------------------------------------


class KV:
    """The few Redis commands we need, over Upstash's REST API. Keys get PREFIX."""

    def __init__(self, url: str, token: str, client: httpx.Client | None = None):
        self.url, self.token = url.rstrip("/"), token
        self.client = client or httpx.Client(timeout=20)

    @classmethod
    def from_env(cls) -> KV:
        url, token = os.environ.get("KV_REST_API_URL"), os.environ.get("KV_REST_API_TOKEN")
        if not (url and token):
            raise RuntimeError("KV_REST_API_URL / KV_REST_API_TOKEN are not set")
        return cls(url, token)

    def cmd(self, *args: Any) -> Any:
        resp = self.client.post(
            self.url, json=[str(a) for a in args], headers={"Authorization": f"Bearer {self.token}"}
        )
        try:
            out = resp.json()
        except ValueError:
            out = {}
        if resp.status_code >= 400 or "error" in out:
            raise RuntimeError(f"redis {args[0]}: {out.get('error') or resp.status_code}")
        return out.get("result")

    def get(self, key: str) -> str | None:
        return self.cmd("GET", PREFIX + key)

    def set(self, key: str, value: str, *, ex: int | None = None, nx: bool = False) -> bool:
        args: list[Any] = ["SET", PREFIX + key, value]
        if nx:
            args.append("NX")
        if ex:
            args += ["EX", ex]
        return self.cmd(*args) == "OK"

    def delete(self, key: str) -> None:
        self.cmd("DEL", PREFIX + key)

    def lrange(self, key: str) -> list[str]:
        return list(self.cmd("LRANGE", PREFIX + key, 0, -1) or [])

    def lrem(self, key: str, value: str) -> None:
        self.cmd("LREM", PREFIX + key, 1, value)

    def get_json(self, key: str, default: Any = None) -> Any:
        raw = self.get(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            log.warning("kv_bad_json", key=key)
            return default

    def set_json(self, key: str, value: Any) -> None:
        self.set(key, json.dumps(value, ensure_ascii=False, allow_nan=False))


# --- Telegram Bot API -------------------------------------------------------------------------


class TelegramError(RuntimeError):
    """A failed Bot API call. The message never contains the token (it is in the URL)."""


class Telegram:
    def __init__(self, token: str, client: httpx.Client | None = None):
        self._token = token
        self.client = client or httpx.Client(timeout=20)

    def call(self, method: str, **params: Any) -> Any:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        try:
            resp = self.client.post(url, json=params)
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TelegramError(f"{method}: {type(exc).__name__}") from None
        if not body.get("ok"):
            desc = str(body.get("description") or resp.status_code).replace(self._token, "***")
            raise TelegramError(f"{method}: {desc[:200]}")
        return body.get("result")

    def send(self, chat_id: int, text: str, **extra: Any) -> None:
        self.call("sendMessage", chat_id=chat_id, text=text[:MAX_LEN], **extra)


def webhook_secret(token: str) -> str:
    """The secret Telegram echoes in X-Telegram-Bot-Api-Secret-Token. Derived from the bot token,
    so there is no extra variable to set, and it changes when the token is revoked."""
    return hmac.new(token.encode(), b"football-predictor webhook", hashlib.sha256).hexdigest()


# --- files <-> Redis --------------------------------------------------------------------------


def _pack(data: bytes) -> str:
    return base64.b64encode(gzip.compress(data, mtime=0)).decode()


def _unpack(text: str) -> bytes:
    return gzip.decompress(base64.b64decode(text))


class FileMirror:
    """Mirrors the files under `root` (ledger, done commands, downloaded CSVs) to Redis."""

    def __init__(self, kv: KV, root: Path):
        self.kv, self.root = kv, root
        self.digests: dict[str, str] = {}

    def hydrate(self) -> int:
        names = self.kv.get_json(K_FILES, []) or []
        for rel in names:
            raw = self.kv.get(f"{K_FILES}/{rel}")
            path = self._path(rel)
            if raw is None or path is None:
                continue
            data = _unpack(raw)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            self.digests[rel] = hashlib.sha256(data).hexdigest()
        return len(self.digests)

    def persist(self) -> int:
        changed = 0
        names = []
        for path in sorted(self.root.rglob("*")):
            if not path.is_file() or path.suffix not in (".json", ".csv"):
                continue
            rel = path.relative_to(self.root).as_posix()
            names.append(rel)
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if self.digests.get(rel) != digest:
                self.kv.set(f"{K_FILES}/{rel}", _pack(data))
                self.digests[rel] = digest
                changed += 1
        if changed or set(names) != set(self.kv.get_json(K_FILES, []) or []):
            self.kv.set_json(K_FILES, names)
        return changed

    def _path(self, rel: str) -> Path | None:
        path = (self.root / rel).resolve()
        if self.root.resolve() not in path.parents:  # never write outside root
            log.warning("mirror_bad_path", rel=rel)
            return None
        return path


# --- the worker -------------------------------------------------------------------------------


class Busy(RuntimeError):
    """Another run holds the lock."""


class CloudBot:
    def __init__(
        self,
        kv: KV,
        tg: Telegram | None,
        chat_id: int | None,
        *,
        settings: Settings | None = None,
        workdir: Path | None = None,
        updater: Callable[..., Any] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.kv, self.tg, self.chat_id, self.now = kv, tg, chat_id, now
        self.workdir = Path(workdir or tempfile.mkdtemp(prefix="fp-"))
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.s = (settings or load_settings()).model_copy(deep=True)
        self.s.paths.data = self.workdir / "data"
        self.s.paths.logs = self.workdir / "logs"
        self.s.paths.reports = self.workdir / "reports"
        self.state_path = self.workdir / "state.json"
        self.updater = updater
        self.mirror = FileMirror(kv, self.s.paths.data)
        self.meta: dict[str, Any] = {}

    # --- notifications --------------------------------------------------------------------
    def notify(self, text: str) -> None:
        if self.tg is None or self.chat_id is None:
            log.warning("notify_skipped", reason="TG_BOT or TG_CHAT_ID missing")
            return
        self.tg.send(self.chat_id, text)

    # --- lock -------------------------------------------------------------------------------
    def _lock(self) -> str:
        token = _secrets.token_hex(8)
        if not self.kv.set(K_LOCK, token, ex=LOCK_S, nx=True):
            raise Busy()
        return token

    def _unlock(self, token: str) -> None:
        try:
            if self.kv.get(K_LOCK) == token:
                self.kv.delete(K_LOCK)
        except Exception:  # it expires by itself
            log.exception("unlock_failed")

    # --- load / save ------------------------------------------------------------------------
    def _load(self, *, files: bool = True) -> Agent:
        """state.json and meta always (two reads); the mirrored files only when there is work."""
        if files:
            self.mirror.hydrate()
        raw = self.kv.get(K_STATE)
        if raw is not None:
            self.state_path.write_text(raw, encoding="utf-8")
        self.meta = self.kv.get_json(K_META, {}) or {}
        kwargs = {"updater": self.updater} if self.updater else {}
        agent = Agent(self.s, self.notify, state_path=self.state_path, **kwargs)
        agent._error_sent = bool(self.meta.get("error_sent"))
        agent._warned = set(self.meta.get("warned") or [])
        return agent

    def _save(self, agent: Agent, relay: Relay) -> None:
        self.mirror.persist()
        snap = relay.snapshot()
        if snap is not None:
            self.kv.set(K_STATE, json.dumps(snap, ensure_ascii=False, allow_nan=False))
        self.meta.update(error_sent=agent._error_sent, warned=sorted(agent._warned)[-50:])
        self.kv.set_json(K_META, self.meta)

    def _due(self, agent: Agent) -> bool:
        """A scheduled run was missed, and we did not just try one (a failure is not retried on
        every wake-up; the agent has already reported it in Telegram)."""
        if not catch_up_due(agent.current_state(), self.now()):
            return False
        tried = self.meta.get("attempted_at")
        return not isinstance(tried, int | float) or self.now().timestamp() - tried >= RETRY_AFTER_S

    def _state_age_s(self, agent: Agent) -> float | None:
        st = agent.current_state()
        if not st or not st.get("generated_at"):
            return None
        gen = datetime.fromisoformat(str(st["generated_at"]).replace("Z", "+00:00"))
        return (self.now() - gen).total_seconds()

    # --- commands from the Mini App -----------------------------------------------------------
    async def _run_commands(self, agent: Agent, relay: Relay) -> int:
        seen = {d.get("id") for d in relay.done}
        items = []
        for raw in self.kv.lrange(K_QUEUE):
            try:
                cmd = json.loads(raw)
            except ValueError:
                self.kv.lrem(K_QUEUE, raw)
                continue
            if isinstance(cmd, dict) and cmd.get("id") in seen:
                self.kv.lrem(K_QUEUE, raw)  # done earlier: only the list entry was left over
                continue
            items.append((raw, cmd))
        items.sort(
            key=lambda it: it[1].get("ts") if isinstance(it[1].get("ts"), int | float) else 0
        )
        for raw, cmd in items:
            await relay.execute(cmd if isinstance(cmd, dict) else {"id": "?", "cmd": None})
            self.kv.lrem(K_QUEUE, raw)
        return len(items)

    # --- one wake-up ------------------------------------------------------------------------
    def run(self, reason: str = "wake", *, force: bool = False) -> dict[str, Any]:
        """Queued commands, then the update if due (or `force`d). Raises Busy."""
        token = self._lock()
        try:
            return self._run(reason, force)
        finally:
            self._unlock(token)

    def _run(self, reason: str, force: bool) -> dict[str, Any]:
        out = {"commands": 0, "updated": False}
        self.last_result = None
        agent = self._load(files=False)
        if not (force or self.kv.lrange(K_QUEUE) or self._due(agent)):
            self.ensure_webhook()
            log.info("cloud_run", reason=reason, idle=True)
            return out  # nothing to do: no files loaded, nothing written
        self.mirror.hydrate()

        async def refresh():
            age = self._state_age_s(agent)
            if age is not None and age < REFRESH_MIN_AGE_S:
                return agent.current_state()
            return await asyncio.to_thread(agent.update, "app")

        relay = Relay(None, None, agent, refresh=refresh, store=self.s.paths.data / RELAY_FILE)
        for _ in range(MAX_PASSES):
            n = asyncio.run(self._run_commands(agent, relay))
            out["commands"] += n
            if n:
                self._save(agent, relay)
            if not out["updated"] and (force or self._due(agent)):
                self.meta["attempted_at"] = self.now().timestamp()
                self.last_result = agent.update(reason)
                out["updated"] = self.last_result is not None
                self._save(agent, relay)
                continue  # commands may have arrived during the update
            if not n:
                break
        self.ensure_webhook()
        log.info("cloud_run", reason=reason, **out)
        return out

    # --- webhook ----------------------------------------------------------------------------
    def ensure_webhook(self) -> None:
        """Points Telegram at this deployment (production only) and sets the menu button."""
        base = public_url()
        if self.tg is None or base is None or os.environ.get("VERCEL_ENV") != "production":
            return
        fp = hashlib.sha256(f"{base}\n{self.tg._token}".encode()).hexdigest()[:16]
        meta = self.kv.get_json(K_META, {}) or {}
        now = self.now().timestamp()
        if meta.get("webhook") == fp and now - float(meta.get("webhook_checked") or 0) < 6 * 3600:
            return
        url = f"{base}/api/bot"
        try:
            if meta.get("webhook") == fp:  # every 6 h: still ours? (run_bot.py on a Mac removes it)
                info = self.tg.call("getWebhookInfo") or {}
                if info.get("url") == url:
                    meta["webhook_checked"] = now
                    self.kv.set_json(K_META, meta)
                    return
            self.tg.call(
                "setWebhook",
                url=url,
                secret_token=webhook_secret(self.tg._token),
                allowed_updates=["message"],
            )
        except TelegramError as exc:
            log.warning("webhook_failed", error=str(exc))
            return
        self.set_menu_button(base)
        meta.update(webhook=fp, webhook_checked=now)
        self.kv.set_json(K_META, meta)
        log.info("webhook_set", url=url)

    def set_menu_button(self, base: str) -> bool:
        """The "Прогнози" button next to the message box. Telegram refuses it ("user not found")
        until the owner has written to the bot; /start sets it again."""
        if self.tg is None or self.chat_id is None:
            return False
        try:
            self.tg.call(
                "setChatMenuButton",
                chat_id=self.chat_id,
                menu_button={"type": "web_app", "text": "Прогнози", "web_app": {"url": base}},
            )
        except TelegramError as exc:
            log.warning("menu_button_failed", error=str(exc))
            return False
        return True

    # --- Telegram updates -------------------------------------------------------------------
    def handle_update(self, update: Mapping[str, Any]) -> None:
        uid = update.get("update_id")
        if isinstance(uid, int) and not self.kv.set(
            f"cloud/tg-update/{uid}", "1", ex=3600, nx=True
        ):
            return  # Telegram retried an update we already handled
        msg = update.get("message")
        if not isinstance(msg, dict) or self.tg is None:
            return
        chat = (msg.get("chat") or {}).get("id")
        user = (msg.get("from") or {}).get("id")
        if self.chat_id is None or chat != self.chat_id or user not in (None, self.chat_id):
            log.warning("refused", chat_type=(msg.get("chat") or {}).get("type"))
            if isinstance(chat, int) and self.kv.set(
                f"cloud/refused/{chat}", "1", ex=3600, nx=True
            ):
                self._reply(chat, REFUSAL)
            return
        text = str(msg.get("text") or "").strip()
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        handler = {
            "/start": self._start,
            "/picks": self._picks,
            "/bank": self._bank,
            "/refresh": self._refresh,
        }.get(command)
        if handler is None:
            self._reply(chat, HELP)
            return
        try:
            handler(chat)
        except Exception as exc:
            log.exception("command_failed", command=command)
            self._reply(chat, f"❌ Не вдалося: {short_error(exc)}")

    def _reply(self, chat: int, text: str, **extra: Any) -> None:
        try:
            self.tg.send(chat, text, **extra)
        except TelegramError as exc:
            log.warning("reply_failed", error=str(exc))

    def _start(self, chat: int) -> None:
        base = public_url()
        if base is None:
            self._reply(chat, f"{INTRO}\n\n{HELP}")
            return
        button = {"text": "⚽ Відкрити прогнози", "web_app": {"url": base}}
        self._reply(chat, f"{INTRO}\n\n{HELP}", reply_markup={"inline_keyboard": [[button]]})
        self.set_menu_button(base)

    def _picks(self, chat: int) -> None:
        self._reply(chat, texts.picks_text(self.kv.get_json(K_STATE)))

    def _bank(self, chat: int) -> None:
        self.mirror.hydrate()
        self._reply(chat, texts.bank_text(Ledger.for_settings(self.s)))

    def _refresh(self, chat: int) -> None:
        self._reply(chat, "Оновлюю дані…")
        try:
            self.run("manual", force=True)
        except Busy:
            self._reply(chat, "Оновлення вже йде, зачекайте хвилину і спробуйте /picks.")
            return
        res = self.last_result
        if res is None:
            self._reply(chat, "Не вдалося оновити дані. Спробую знову за розкладом.")
            return
        if Agent.update_message(res) is not None:
            return  # the agent already sent the news
        up = res.state.get("upcoming") or []
        n_picks = sum(1 for m in up if m.get("pick"))
        self._reply(
            chat, f"Готово, нового немає: {len(up)} матчів попереду, підказок {n_picks}. /picks"
        )


def public_url() -> str | None:
    """The Mini App's https URL: WEBAPP_URL, else the project's production domain on Vercel."""
    url = os.environ.get("WEBAPP_URL")
    if not url and os.environ.get("VERCEL_PROJECT_PRODUCTION_URL"):
        url = "https://" + os.environ["VERCEL_PROJECT_PRODUCTION_URL"]
    if not url or not url.startswith("https://"):
        return None
    return url.rstrip("/")


# --- HTTP entry point (api/bot.py) -------------------------------------------------------------


def quiet_http_logs() -> None:
    """httpx logs every request URL at INFO, and a Telegram URL contains the bot token: keep
    those at WARNING, and mask any token that still reaches a log line."""
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, RedactSecrets) for f in handler.filters):
            handler.addFilter(RedactSecrets())


def bot_from_env(**kwargs: Any) -> CloudBot:
    token = os.environ.get("TG_BOT")
    chat = os.environ.get("TG_CHAT_ID")
    return CloudBot(
        KV.from_env(),
        Telegram(token) if token else None,
        int(chat) if chat and chat.lstrip("-").isdigit() else None,
        **kwargs,
    )


def handle_http(
    method: str,
    headers: Mapping[str, str],
    body: bytes,
    make_bot: Callable[[], CloudBot] = bot_from_env,
) -> tuple[int, dict[str, Any]]:
    """(status, JSON body) for one request to /api/bot."""
    quiet_http_logs()
    h = {k.lower(): v for k, v in headers.items()}
    started = time.time()
    try:
        bot = make_bot()
    except Exception as exc:
        log.exception("bot_init_failed")
        return 500, {"ok": False, "error": type(exc).__name__}
    tg_secret = h.get("x-telegram-bot-api-secret-token")
    if tg_secret is not None:
        if bot.tg is None or not hmac.compare_digest(tg_secret, webhook_secret(bot.tg._token)):
            return 401, {"ok": False}
        try:
            bot.handle_update(json.loads(body or b"{}"))
        except Exception:  # Telegram would retry forever; the error is in the logs
            log.exception("update_failed")
        return 200, {"ok": True}
    if method not in ("GET", "POST"):
        return 405, {"ok": False}
    try:
        out = bot.run("wake")
    except Busy:
        return 200, {"ok": True, "busy": True}
    except Exception as exc:
        log.exception("wake_failed")
        return 500, {"ok": False, "error": type(exc).__name__}
    return 200, {"ok": True, **out, "seconds": round(time.time() - started, 1)}

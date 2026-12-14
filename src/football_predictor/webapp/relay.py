"""Talk to the Mini App's API on Vercel (api/) with outbound requests only.

The Mac accepts no connections. It pushes state.json to Vercel whenever it changes and polls
Vercel for commands queued from the Mini App ("mark" a match as placed/skipped, "refresh").
Both requests are signed with the Mac's Ed25519 key (WEBAPP_SIGNING_KEY in .env); Vercel
knows only the public half (AGENT_PUBLIC_KEY), so nobody else can feed the app data or read
the command queue.

Commands run at most once (their ids are remembered in <paths.data>/relay_state.json) and only
while fresh: a refresh queued while the Mac slept is dropped after COMMAND_TTL_S["refresh"];
a mark (a record of a bet the user already made) is kept longer, then dropped with a message.

Vercel Blob on the Hobby plan allows few writes a month, so a push is skipped when the data
is unchanged, and unforced pushes are at most one per MIN_PUSH_INTERVAL_S. Commands and
updates force a push."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from football_predictor.agent import short_error
from football_predictor.data.fixtures import iso_utc
from football_predictor.log import get_logger
from football_predictor.paper import MarkError
from football_predictor.telegram.texts import OUT, match_name

if TYPE_CHECKING:  # cryptography is only installed for the Mac relay, not in the cloud
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

log = get_logger(__name__)

PUSH_PATH, COMMAND_PATH = "/api/agent/push", "/api/agent/command"
COMMAND_TTL_S = {"refresh": 600, "mark": 12 * 3600}  # keep in sync with api/_commands.js
MIN_PUSH_INTERVAL_S = 1800
REPUSH_AFTER_S = 20 * 3600  # unchanged data is still re-sent about daily (fresh generated_at)
RELAY_FILE = "relay_state.json"
KEEP_DONE = 50  # remembered command ids
SHOW_DONE = 20  # of which pushed to the app
MATCH_ID = re.compile(r"^[A-Z0-9]{1,5}-\d{4}-\d{8}-[^\x00-\x1f\x7f]{3,100}$")  # as _commands.js


def load_key(b64: str) -> Ed25519PrivateKey:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return Ed25519PrivateKey.from_private_bytes(base64.b64decode(b64))


def public_key_b64(key: Ed25519PrivateKey) -> str:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    return base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()


def signed_message(method: str, path: str, body: bytes, ts: int) -> bytes:
    """`${ts}\\n${METHOD}\\n${path}\\n${sha256hex(body)}`, as api/_auth.js checkAgent()."""
    return f"{ts}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()


def sign(key: Ed25519PrivateKey, method: str, path: str, body: bytes, ts: int) -> dict[str, str]:
    """Headers that api/_auth.js checkAgent() accepts."""
    sig = key.sign(signed_message(method, path, body, ts))
    return {"X-Agent-Ts": str(ts), "X-Agent-Sig": base64.b64encode(sig).decode()}


def _finite(x: Any, lo: float, hi: float) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise ValueError("not a number")
    if not math.isfinite(x) or not lo <= x <= hi:
        raise ValueError("out of range")
    return float(x)


def parse_command(cmd: Any) -> dict[str, Any]:
    """Validates a queued command again on the Mac (Vercel checks too; never trust one side).
    Returns {"id", "ts", "cmd", ...payload}; raises ValueError."""
    if not isinstance(cmd, dict):
        raise ValueError("command is not an object")
    cid, ts, kind = cmd.get("id"), cmd.get("ts"), cmd.get("cmd")
    if not isinstance(cid, str) or not 0 < len(cid) <= 64:
        raise ValueError("bad id")
    ts = _finite(ts, 0, 1e11)
    out: dict[str, Any] = {"id": cid, "ts": ts, "cmd": kind}
    if kind == "refresh":
        return out
    if kind != "mark":
        raise ValueError(f"unknown command {kind!r}")
    mid = cmd.get("match_id")
    if not isinstance(mid, str) or not MATCH_ID.fullmatch(mid):
        raise ValueError("bad match_id")
    action = cmd.get("action")
    if action not in ("placed", "skipped", "undo"):
        raise ValueError("bad action")
    out.update(match_id=mid, action=action)
    if action == "placed":
        if cmd.get("outcome") is not None:
            if cmd["outcome"] not in OUT:
                raise ValueError("bad outcome")
            out["outcome"] = cmd["outcome"]
        if cmd.get("odds") is not None:
            out["odds"] = _finite(cmd["odds"], 1.01, 1000)
        if cmd.get("stake") is not None:
            out["stake"] = _finite(cmd["stake"], 0.01, 1_000_000)
    return out


class Relay:
    """`base_url`, `key` and `client` are needed only to talk to Vercel from the Mac. The cloud
    worker (cloud.py) passes None and uses just the command runner and `snapshot()`."""

    def __init__(
        self,
        base_url: str | None,
        key: Ed25519PrivateKey | None,
        agent,
        client: httpx.AsyncClient | None = None,
        *,
        refresh: Callable[[], Awaitable[Any]] | None = None,
        store: Path | None = None,
    ):
        self.base, self.key, self.agent = (base_url or "").rstrip("/"), key, agent
        self._client = client
        self.refresh = refresh or (lambda: asyncio.to_thread(agent.update, "app"))
        self.store = Path(store or Path(agent.s.paths.data) / RELAY_FILE)
        self.done: list[dict[str, Any]] = self._load()
        self._pushed: str | None = None  # fingerprint of what Vercel has
        self._pushed_at = 0.0
        self._owe_push = False  # a forced push failed: the next push is forced too
        self._failing = False
        self._tick = asyncio.Lock()

    # --- persistence -----------------------------------------------------------------------
    def _load(self) -> list[dict[str, Any]]:
        try:
            return list(json.loads(self.store.read_text(encoding="utf-8")).get("done") or [])
        except (OSError, ValueError):
            return []

    def _save(self) -> None:
        self.done = self.done[-KEEP_DONE:]
        self.store.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store.with_suffix(".json.part")
        tmp.write_text(json.dumps({"done": self.done}, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(self.store)

    def _record(self, rec: dict[str, Any]) -> None:
        self.done = [d for d in self.done if d.get("id") != rec["id"]] + [rec]
        self._save()

    @property
    def last_command(self) -> dict[str, Any] | None:
        return self.done[-1] if self.done else None

    # --- HTTP ------------------------------------------------------------------------------
    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30)
        return self._client

    async def _request(self, method: str, path: str, body: bytes = b"") -> httpx.Response:
        if self.key is None or not self.base:
            raise RuntimeError("relay has no URL or key: not talking to Vercel")
        headers = sign(self.key, method, path, body, int(time.time()))
        if body:
            headers["Content-Type"] = "application/json"
        resp = await self.client.request(method, self.base + path, content=body, headers=headers)
        resp.raise_for_status()
        return resp

    def snapshot(self) -> dict[str, Any] | None:
        state = self.agent.current_state()
        if not state:
            return None
        return {
            **state,
            "last_command": self.last_command,
            "commands_done": [
                {k: d.get(k) for k in ("id", "cmd", "status", "match_id", "error")}
                for d in self.done[-SHOW_DONE:]
            ],
        }

    async def push(self, force: bool = False) -> bool:
        """Uploads the snapshot if it changed; unforced pushes are rate-limited."""
        payload = self.snapshot()
        if payload is None:
            return False
        fingerprint = hashlib.sha256(
            json.dumps({**payload, "generated_at": None}, sort_keys=True).encode()
        ).hexdigest()
        age = time.time() - self._pushed_at  # wall clock: counts the time the Mac slept
        if fingerprint == self._pushed and age < REPUSH_AFTER_S:
            return False
        if not (force or self._owe_push) and age < MIN_PUSH_INTERVAL_S:
            return False
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        try:
            await self._request("POST", PUSH_PATH, body)
        except Exception:
            self._owe_push = self._owe_push or force
            raise
        self._pushed, self._pushed_at, self._owe_push = fingerprint, time.time(), False
        log.info("state_pushed", bytes=len(body))
        return True

    async def poll(self) -> int:
        """Runs every new queued command, oldest first; pushes once afterwards."""
        resp = await self._request("GET", COMMAND_PATH)
        queued = resp.json().get("commands") or []
        seen = {d.get("id") for d in self.done}
        fresh = [c for c in queued if isinstance(c, dict) and c.get("id") not in seen]
        fresh.sort(key=lambda c: c.get("ts") if isinstance(c.get("ts"), (int, float)) else 0)
        for cmd in fresh:
            await self.execute(cmd)
        if fresh:
            await self.push(force=True)
        return len(fresh)

    # --- commands --------------------------------------------------------------------------
    async def execute(self, raw: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        at = iso_utc(datetime.now(UTC))
        try:
            cmd = parse_command(raw)
        except ValueError as exc:
            rec = {"id": str(raw.get("id"))[:64], "cmd": raw.get("cmd"), "status": "invalid",
                   "error": str(exc), "at": at}  # fmt: skip
            self._record(rec)
            log.warning("command_invalid", error=str(exc))
            return rec
        rec = {"id": cmd["id"], "cmd": cmd["cmd"], "status": "running", "at": at}
        if cmd["cmd"] == "mark":
            rec.update(match_id=cmd["match_id"], action=cmd["action"])
        age = now - cmd["ts"]
        if age > COMMAND_TTL_S[cmd["cmd"]]:
            rec["status"] = "expired"
            self._record(rec)
            log.warning("command_expired", cmd=cmd["cmd"], age_s=round(age))
            if cmd["cmd"] == "mark":
                self.agent.send(
                    f"⌛ Позначку «{self._action_uk(cmd)}» для {self._match(cmd)} надіслано "
                    f"{age / 3600:.0f} год тому, і бот її тоді не обробив, тож її не збережено. "
                    "Позначте ще раз у застосунку."
                )
            return rec
        # Recorded before running: a crash mid-way must not run it again.
        self._record(rec)
        try:
            if cmd["cmd"] == "mark":
                args = {k: cmd.get(k) for k in ("outcome", "odds", "stake")}
                await asyncio.to_thread(self.agent.mark, cmd["match_id"], cmd["action"], **args)
                rec["status"] = "done"
            else:  # the agent reports update failures in Telegram itself
                rec["status"] = "done" if await self.refresh() is not None else "failed"
        except MarkError as exc:
            rec.update(status="failed", error=str(exc))
            self.agent.send(f"❌ Позначка для {self._match(cmd)} не збережена: {exc}")
        except Exception as exc:
            log.exception("command_failed", cmd=cmd["cmd"])
            rec.update(status="failed", error="помилка бота")
            self.agent.send(
                f"❌ Команда «{cmd['cmd']}» із застосунку не виконалась: {short_error(exc)}"
            )
        rec["at"] = iso_utc(datetime.now(UTC))
        self._record(rec)
        return rec

    @staticmethod
    def _action_uk(cmd: dict) -> str:
        return {"placed": "Поставив", "skipped": "Пропустив", "undo": "Скасувати"}[cmd["action"]]

    def _match(self, cmd: dict) -> str:
        state = self.agent.current_state()
        for m in (state or {}).get("upcoming") or []:
            if m.get("match_id") == cmd["match_id"]:
                return match_name(state, m)
        return cmd["match_id"]

    # --- loop ------------------------------------------------------------------------------
    async def tick(self, push: bool) -> None:
        async with self._tick:
            try:
                await self.poll()
                if push:
                    await self.push()
            except (httpx.HTTPError, ValueError) as exc:
                if not self._failing:  # once per outage, not every 30 s
                    log.warning("relay_failed", error=repr(exc))
                self._failing = True
                return
            if self._failing:
                log.info("relay_ok")
            self._failing = False

    async def push_safely(self, force: bool = True) -> bool:
        try:
            async with self._tick:
                return await self.push(force=force)
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("push_failed", error=repr(exc))
            return False

    async def run(self, poll_s: float = 30, push_every: int = 2) -> None:
        """Poll every `poll_s`; push (if changed) every `push_every` polls; until cancelled."""
        n = 0
        while True:
            try:
                await self.tick(push=n % push_every == 0)
            except Exception:  # e.g. an odd response or a disk error: never end the loop
                log.exception("relay_tick_failed")
            n += 1
            await asyncio.sleep(poll_s)

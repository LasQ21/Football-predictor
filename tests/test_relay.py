"""Relay to the Mini App on Vercel: signing, pushes, commands (mocked HTTP, no network)."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from football_predictor.config import Secrets
from football_predictor.webapp import relay as relay_mod
from football_predictor.webapp.relay import (
    COMMAND_PATH,
    COMMAND_TTL_S,
    PUSH_PATH,
    Relay,
    load_key,
    parse_command,
    public_key_b64,
    sign,
    signed_message,
)
from tests.remote_helpers import MID, MID2, make_agent

ROOT = Path(__file__).resolve().parents[1]
KEY = load_key(base64.b64encode(bytes(range(32))).decode())
PUB = "A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg="


def run(coro):
    return asyncio.run(coro)


# --- signing ------------------------------------------------------------------------------


def test_signature_matches_the_vercel_side():
    # The same vectors are verified by webapp/api/_auth.js in tests/js/auth.test.mjs.
    assert public_key_b64(KEY) == PUB
    push = sign(KEY, "POST", "/api/agent/push", b'{"hello": "world"}', 1792665000)
    assert push["X-Agent-Ts"] == "1792665000"
    assert push["X-Agent-Sig"] == (
        "ec1k0PgBn3wjNUYdOfa3u4hi/WuaLWLndqIt10mdegdKN5iIu7zM6zFueB1uJIob0cLnVaRAQ9D1dVQ576D3AA=="
    )
    poll = sign(KEY, "GET", "/api/agent/command", b"", 1792665000)
    assert poll["X-Agent-Sig"] == (
        "DzsToRuHANYd2wjQvVquLLMZf9Nejnwd/AUtgUstOPbgISAsRpj8FpYoTlFX58+9MOvabfrSZBy4jbTfjad/DA=="
    )
    # The message format the JS side rebuilds: ts, METHOD, path, sha256 hex of the body.
    assert signed_message("GET", "/p", b"", 5) == (
        b"5\nGET\n/p\ne3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_fresh_signature_round_trips_through_the_js_verifier():
    body = json.dumps({"schema_version": 1, "teams": {"Nott'm Forest": "ü"}}, ensure_ascii=False)
    ts = int(time.time())
    h = sign(KEY, "POST", PUSH_PATH, body.encode(), ts)
    script = (
        "import { checkAgent } from './webapp/api/_auth.js';"
        "const a = JSON.parse(process.argv[1]);"
        "checkAgent(a); a.body += ' '; let bad = false;"
        "try { checkAgent(a); } catch { bad = true; }"
        "if (!bad) process.exit(3); console.log('ok');"
    )
    args = {"method": "POST", "path": PUSH_PATH, "body": body, "ts": h["X-Agent-Ts"],
            "sig": h["X-Agent-Sig"], "publicKeyB64": PUB}  # fmt: skip
    out = subprocess.run(
        ["node", "--input-type=module", "-e", script, json.dumps(args, ensure_ascii=False)],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"


# --- fake Vercel ------------------------------------------------------------------------------


class FakeVercel:
    """webapp/api/agent/*: checks the signature like _auth.js, stores pushes, serves the queue."""

    def __init__(self):
        self.pushes: list[dict] = []
        self.commands: list[dict] = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("no network")
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        msg = signed_message(
            request.method, request.url.path, request.content, int(request.headers["X-Agent-Ts"])
        )
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(PUB))
        pub.verify(base64.b64decode(request.headers["X-Agent-Sig"]), msg)  # raises if bad
        if request.url.path == PUSH_PATH:
            self.pushes.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        if request.url.path == COMMAND_PATH:
            return httpx.Response(200, json={"commands": self.commands})
        return httpx.Response(404)


@pytest.fixture
def setup(tmp_path):
    msgs: list[str] = []
    agent = make_agent(tmp_path, msgs)
    vercel = FakeVercel()
    refreshes: list[int] = []

    async def refresh():
        refreshes.append(1)
        return "result"

    client = httpx.AsyncClient(transport=httpx.MockTransport(vercel))
    r = Relay("https://fp.example/", KEY, agent, client, refresh=refresh)
    return r, agent, vercel, msgs, refreshes


def queue(vercel, cmd, age_s=5, **payload):
    c = {"id": f"c{len(vercel.commands)}", "ts": time.time() - age_s, "by": 4242, "cmd": cmd,
         **payload}  # fmt: skip
    vercel.commands.append(c)
    return c


def test_push_only_when_changed_and_rate_limited(setup, monkeypatch):
    r, agent, vercel, _, _ = setup
    assert run(r.push()) and len(vercel.pushes) == 1
    assert vercel.pushes[0]["upcoming"][0]["match_id"] == MID
    assert run(r.push(force=True)) is False  # identical data: never re-sent
    agent.mark(MID, "skipped")  # changed, but within MIN_PUSH_INTERVAL_S of the last push
    assert run(r.push()) is False
    assert run(r.push(force=True)) and len(vercel.pushes) == 2
    # generated_at alone does not count as a change...
    agent._state = {**agent.current_state(), "generated_at": "2026-12-15T08:00:00Z"}
    assert run(r.push(force=True)) is False
    # ...but unchanged data is re-sent about daily.
    monkeypatch.setattr(r, "_pushed_at", time.time() - relay_mod.REPUSH_AFTER_S - 1)
    assert run(r.push()) and len(vercel.pushes) == 3


def test_failed_forced_push_is_owed(setup):
    r, agent, vercel, _, _ = setup
    run(r.push())
    agent.mark(MID, "skipped")
    vercel.down = True
    with pytest.raises(httpx.ConnectError):
        run(r.push(force=True))
    vercel.down = False
    assert run(r.push()) and vercel.pushes[-1]["my_bets"]["bets"][0]["action"] == "skipped"


def test_mark_command_is_stored_once_and_pushed(setup):
    r, agent, vercel, msgs, _ = setup
    queue(vercel, "mark", match_id=MID, action="placed", outcome="h", odds=1.7, stake=100)
    run(r.tick(push=False))
    run(r.tick(push=False))  # the same command again: already done
    led = agent.ledger()
    assert len(led.my_bets) == 1 and led.get_mine(MID)["odds"] == 1.7
    last = vercel.pushes[-1]
    assert len(vercel.pushes) == 1  # one push for the batch, none for the repeat
    assert last["my_bets"]["summary"]["n_placed"] == 1
    assert last["last_command"]["status"] == "done" and last["last_command"]["match_id"] == MID
    assert last["commands_done"][-1]["id"] == "c0"
    assert msgs == []  # a mark is silent in Telegram


def test_commands_run_once_across_restarts(setup):
    r, agent, vercel, _, refreshes = setup
    queue(vercel, "refresh")
    run(r.tick(push=False))
    again = Relay(r.base, KEY, agent, r.client, refresh=r.refresh)  # the bot restarted
    run(again.tick(push=False))
    assert refreshes == [1]


def test_stale_refresh_is_not_run(setup):
    r, agent, vercel, msgs, refreshes = setup
    queue(vercel, "refresh", age_s=COMMAND_TTL_S["refresh"] + 60)  # queued while the Mac slept
    run(r.tick(push=False))
    assert refreshes == [] and r.last_command["status"] == "expired"
    assert msgs == []


def test_marks_live_longer_but_expire_too(setup):
    r, agent, vercel, msgs, _ = setup
    queue(vercel, "mark", age_s=2 * 3600, match_id=MID, action="skipped")
    queue(vercel, "mark", age_s=COMMAND_TTL_S["mark"] + 60, match_id=MID2, action="skipped")
    run(r.tick(push=False))
    assert agent.ledger().get_mine(MID)["status"] == "skipped"
    assert agent.ledger().get_mine(MID2) is None
    assert [d["status"] for d in r.done] == ["expired", "done"]  # oldest first
    assert len(msgs) == 1 and "Фулгем – Евертон" in msgs[0] and "ще раз" in msgs[0]


def test_bad_marks_and_invalid_commands(setup):
    r, agent, vercel, msgs, _ = setup
    queue(vercel, "mark", match_id=MID, action="placed", odds=1.7)  # stake: the pick's
    queue(vercel, "mark", match_id="E0-2627-20261231-Nobody-Here", action="placed", stake=5,
          odds=2.0, outcome="h")  # fmt: skip
    queue(vercel, "kill")
    run(r.tick(push=False))
    statuses = [d["status"] for d in r.done]
    assert statuses == ["done", "failed", "invalid"]
    assert agent.ledger().get_mine(MID)["stake"] == 30  # the pick's stake
    assert "не знайдено" in r.done[1]["error"]
    assert len(msgs) == 1 and "не збережена" in msgs[0]


def test_failing_refresh_is_reported_as_failed(tmp_path):
    msgs: list[str] = []
    agent = make_agent(tmp_path, msgs)
    vercel = FakeVercel()

    async def refresh():
        return None  # Agent.update returns None after reporting the error itself

    client = httpx.AsyncClient(transport=httpx.MockTransport(vercel))
    r = Relay("https://fp.example", KEY, agent, client, refresh=refresh)
    queue(vercel, "refresh")
    run(r.tick(push=False))
    assert r.last_command["status"] == "failed"


def test_relay_survives_network_errors(setup):
    r, _, vercel, _, _ = setup
    vercel.down = True
    run(r.tick(push=True))  # logged, not raised
    assert r._failing
    vercel.down = False
    run(r.tick(push=True))
    assert not r._failing and vercel.pushes


def test_no_push_without_state(tmp_path):
    agent = make_agent(tmp_path, [], with_state=False)
    r = Relay("https://fp.example", KEY, agent,
              httpx.AsyncClient(transport=httpx.MockTransport(FakeVercel())))  # fmt: skip
    assert run(r.push(force=True)) is False


@pytest.mark.parametrize(
    "cmd",
    [
        None,
        {"id": "x", "ts": 1, "cmd": "pause"},
        {"id": "", "ts": 1, "cmd": "refresh"},
        {"id": "x", "ts": "1", "cmd": "refresh"},
        {"id": "x", "ts": 1, "cmd": "mark", "match_id": "bad", "action": "placed"},
        {"id": "x", "ts": 1, "cmd": "mark", "match_id": MID, "action": "won"},
        {"id": "x", "ts": 1, "cmd": "mark", "match_id": MID, "action": "placed", "odds": 1e9},
        {"id": "x", "ts": 1, "cmd": "mark", "match_id": MID, "action": "placed", "stake": True},
    ],
)
def test_parse_command_rejects(cmd):
    with pytest.raises(ValueError):
        parse_command(cmd)


def test_parse_command_drops_money_from_skips():
    c = parse_command({"id": "x", "ts": 1, "cmd": "mark", "match_id": MID, "action": "skipped",
                       "odds": 2, "stake": 9})  # fmt: skip
    assert c == {"id": "x", "ts": 1.0, "cmd": "mark", "match_id": MID, "action": "skipped"}


def test_js_and_python_ttls_agree():
    js = (ROOT / "webapp" / "api" / "_commands.js").read_text("utf-8")
    assert f"refresh: {COMMAND_TTL_S['refresh']}" in js
    assert f"mark: {COMMAND_TTL_S['mark'] // 3600} * 3600" in js


# --- secrets and keys ---------------------------------------------------------------------


def test_secrets_from_env_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TG_BOT=1:abc\nTG_CHAT_ID=\nWEBAPP_URL=https://fp.example/\n", "utf-8")
    s = Secrets(_env_file=env)
    assert s.tg_bot.get_secret_value() == "1:abc" and "abc" not in repr(s)
    assert s.tg_chat_id is None and s.webapp_url == "https://fp.example"
    env.write_text("WEBAPP_URL=http://fp.example\n", "utf-8")
    with pytest.raises(ValueError):
        Secrets(_env_file=env)


def test_webapp_keys_creates_once(tmp_path, monkeypatch):
    import importlib.util

    for var in ("WEBAPP_SIGNING_KEY", "TG_BOT"):
        monkeypatch.delenv(var, raising=False)
    spec = importlib.util.spec_from_file_location("webapp_keys", ROOT / "scripts/webapp_keys.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    env = tmp_path / ".env"
    env.write_text("TG_BOT=1:abc", "utf-8")  # no trailing newline
    pub, created = mod.ensure_key(env)
    assert created and len(base64.b64decode(pub)) == 32
    assert mod.ensure_key(env) == (pub, False)
    text = env.read_text("utf-8")
    assert text.startswith("TG_BOT=1:abc\nWEBAPP_SIGNING_KEY=") and text.count("WEBAPP") == 1
    assert env.stat().st_mode & 0o077 == 0
    private = Secrets(_env_file=env).webapp_signing_key.get_secret_value()
    assert public_key_b64(load_key(private)) == pub


def test_run_loop_survives_unexpected_errors(setup):
    # An error outside tick()'s expected network errors (here a JSON list instead of an object)
    # must not end the background loop: the app would silently stop reaching the Mac.
    r, *_ = setup
    calls = []

    async def tick(push):
        calls.append(push)
        if len(calls) == 1:
            [].get("commands")  # AttributeError, like resp.json() returning a list
        if len(calls) == 3:
            raise asyncio.CancelledError

    r.tick = tick
    with pytest.raises(asyncio.CancelledError):
        run(r.run(poll_s=0))
    assert len(calls) == 3

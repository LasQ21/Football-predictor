"""The cloud bot (cloud.py) with an in-memory Redis and a recording Telegram: no network."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from football_predictor import cloud
from football_predictor.export import write_state
from football_predictor.paper import Ledger
from tests.remote_helpers import MID, result, settings_for, state

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)  # after the 10:05 Kyiv run is due
FRESH = "2026-12-14T08:30:00Z"  # newer than that run: nothing due
TOKEN = "123456:TEST-token"
OWNER = 42


class FakeKV(cloud.KV):
    def __init__(self):
        self.data: dict[str, object] = {}
        self.expiry: dict[str, float] = {}
        self.calls: list[tuple] = []

    def cmd(self, *args):
        self.calls.append(args)
        op, key, *rest = args
        if op == "GET":
            return self.data.get(key)
        if op == "SET":
            value, flags = rest[0], [str(x).upper() for x in rest[1:]]
            if "NX" in flags and key in self.data:
                return None
            self.data[key] = value
            return "OK"
        if op == "DEL":
            self.data.pop(key, None)
            return 1
        if op == "RPUSH":
            self.data.setdefault(key, []).append(rest[0])
            return len(self.data[key])
        if op == "LRANGE":
            return list(self.data.get(key) or [])
        if op == "LREM":
            items = self.data.get(key) or []
            if rest[1] in items:
                items.remove(rest[1])
            return 1
        raise AssertionError(op)

    def push(self, cmd: dict) -> None:
        self.cmd("RPUSH", cloud.PREFIX + cloud.K_QUEUE, json.dumps(cmd))


class FakeTelegram(cloud.Telegram):
    def __init__(self):
        super().__init__(TOKEN, client=None)
        self.calls: list[tuple[str, dict]] = []

    webhook_url = ""

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "setWebhook":
            self.webhook_url = params["url"]
        if method == "getWebhookInfo":
            return {"url": self.webhook_url}
        return True

    def texts(self) -> list[str]:
        return [p["text"] for m, p in self.calls if m == "sendMessage"]


def updater_with(st: dict, counter: list):
    def updater(settings, *, offline=False, out=None, **_):
        counter.append(1)
        st2 = dict(st, generated_at=FRESH)
        write_state(st2, out)
        return result(Path(out).parent, st=st2)

    return updater


_RUNS = iter(range(10**6))


def make_bot(tmp: Path, kv: FakeKV, tg: FakeTelegram | None = None, counter=None):
    work = tmp / f"run{next(_RUNS)}"  # every request is a cold start with an empty disk
    return cloud.CloudBot(
        kv,
        tg,
        OWNER,
        settings=settings_for(tmp),
        workdir=work,
        updater=updater_with(state(), counter if counter is not None else []),
        now=lambda: NOW,
    )


def stored_state(kv: FakeKV) -> dict | None:
    raw = kv.data.get(cloud.PREFIX + cloud.K_STATE)
    return json.loads(raw) if raw else None


def test_first_wake_runs_update_and_stores_state(tmp_path):
    kv, tg, runs = FakeKV(), FakeTelegram(), []
    out = make_bot(tmp_path, kv, tg, runs).run("cron")
    assert out == {"commands": 0, "updated": True}
    assert runs == [1]
    st = stored_state(kv)
    assert st["generated_at"] == FRESH and st["commands_done"] == []
    assert cloud.PREFIX + cloud.K_LOCK not in kv.data  # released


def test_idle_wake_reads_two_keys_and_writes_nothing(tmp_path):
    kv, runs = FakeKV(), []
    kv.data[cloud.PREFIX + cloud.K_STATE] = json.dumps(dict(state(), generated_at=FRESH))
    kv.calls.clear()
    out = make_bot(tmp_path, kv, None, runs).run("cron")
    assert out == {"commands": 0, "updated": False} and runs == []
    writes = [c for c in kv.calls if c[0] == "SET" and not c[1].endswith(cloud.K_LOCK)]
    assert writes == []
    assert not any(c[0] == "GET" and cloud.K_FILES in c[1] for c in kv.calls)


def test_failed_update_is_not_retried_on_every_wake(tmp_path):
    kv, tg = FakeKV(), FakeTelegram()
    calls = []

    def broken(settings, **_):
        calls.append(1)
        raise RuntimeError("site down")

    bot = make_bot(tmp_path, kv, tg)
    bot.updater = broken
    assert bot.run("cron")["updated"] is False
    bot2 = make_bot(tmp_path, kv, tg)
    bot2.updater = broken
    bot2.run("cron")
    assert calls == [1]  # the second wake-up within 15 minutes did not try again
    assert len([t for t in tg.texts() if t.startswith("❌")]) == 1


def test_mark_from_app_is_saved_and_survives_a_cold_start(tmp_path):
    kv, tg = FakeKV(), FakeTelegram()
    make_bot(tmp_path, kv, tg).run("cron")
    cmd = {"id": "c1", "ts": int(time.time()), "cmd": "mark", "match_id": MID,
           "action": "placed", "outcome": "h", "odds": 1.7, "stake": 25}  # fmt: skip
    kv.push(cmd)
    out = make_bot(tmp_path, kv, tg).run("wake")
    assert out["commands"] == 1
    assert kv.data[cloud.PREFIX + cloud.K_QUEUE] == []
    st = stored_state(kv)
    assert st["commands_done"][-1] == {
        "id": "c1", "cmd": "mark", "status": "done", "match_id": MID, "error": None,
    }  # fmt: skip
    assert st["my_bets"]["bets"][0]["match_id"] == MID
    # A new cold start sees the ledger again (mirrored to Redis), and does not rerun c1.
    bot = make_bot(tmp_path, kv, tg)
    bot.mirror.hydrate()
    ledger = Ledger.for_settings(bot.s)
    assert [b["match_id"] for b in ledger.my_bets] == [MID]
    kv.push(cmd)  # e.g. a retried request
    assert make_bot(tmp_path, kv, tg).run("wake")["commands"] == 0


def test_refresh_command_from_app_runs_the_update(tmp_path):
    kv, runs = FakeKV(), []
    kv.data[cloud.PREFIX + cloud.K_STATE] = json.dumps(
        dict(state(), generated_at="2026-12-14T08:20:00Z")
    )
    kv.push({"id": "r1", "ts": int(time.time()), "cmd": "refresh"})
    out = make_bot(tmp_path, kv, None, runs).run("wake")
    assert out["commands"] == 1 and runs == [1]
    assert stored_state(kv)["commands_done"][-1]["status"] == "done"


def test_lock_makes_a_second_run_busy(tmp_path):
    kv = FakeKV()
    kv.data[cloud.PREFIX + cloud.K_LOCK] = "someone"
    with pytest.raises(cloud.Busy):
        make_bot(tmp_path, kv).run("cron")
    status, body = cloud.handle_http("GET", {}, b"", make_bot=lambda: make_bot(tmp_path, kv))
    assert status == 200 and body["busy"] is True


# --- Telegram ---------------------------------------------------------------------------------


def update(text: str, chat: int = OWNER, uid: int = 1) -> dict:
    return {"update_id": uid, "message": {"chat": {"id": chat, "type": "private"},
            "from": {"id": chat}, "text": text}}  # fmt: skip


def webhook(bot, body: dict, secret: str | None = None):
    headers = {"X-Telegram-Bot-Api-Secret-Token": secret or cloud.webhook_secret(TOKEN)}
    return cloud.handle_http("POST", headers, json.dumps(body).encode(), make_bot=lambda: bot)


def test_webhook_rejects_a_wrong_secret(tmp_path):
    kv, tg = FakeKV(), FakeTelegram()
    status, _ = webhook(make_bot(tmp_path, kv, tg), update("/picks"), secret="nope")
    assert status == 401 and tg.calls == []


def test_picks_and_bank_for_the_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBAPP_URL", "https://example.vercel.app")
    kv, tg = FakeKV(), FakeTelegram()
    kv.data[cloud.PREFIX + cloud.K_STATE] = json.dumps(dict(state(), generated_at=FRESH))
    assert webhook(make_bot(tmp_path, kv, tg), update("/picks", uid=1))[0] == 200
    assert webhook(make_bot(tmp_path, kv, tg), update("/bank", uid=2))[0] == 200
    assert webhook(make_bot(tmp_path, kv, tg), update("/start", uid=3))[0] == 200
    texts = tg.texts()
    assert "Брентфорд" in texts[0]
    assert "банк" in texts[1].lower()
    start = [p for m, p in tg.calls if m == "sendMessage"][2]
    button = start["reply_markup"]["inline_keyboard"][0][0]
    assert button["web_app"]["url"] == "https://example.vercel.app"
    assert webhook(make_bot(tmp_path, kv, tg), update("hello", uid=4))[0] == 200
    assert tg.texts()[-1] == cloud.HELP


def test_retried_update_is_handled_once(tmp_path):
    kv, tg = FakeKV(), FakeTelegram()
    kv.data[cloud.PREFIX + cloud.K_STATE] = json.dumps(dict(state(), generated_at=FRESH))
    webhook(make_bot(tmp_path, kv, tg), update("/picks", uid=7))
    webhook(make_bot(tmp_path, kv, tg), update("/picks", uid=7))
    assert len(tg.texts()) == 1


def test_strangers_get_one_refusal_an_hour(tmp_path):
    kv, tg = FakeKV(), FakeTelegram()
    for uid in (1, 2):
        webhook(make_bot(tmp_path, kv, tg), update("/picks", chat=999, uid=uid))
    assert tg.texts() == [cloud.REFUSAL]


def test_refresh_command_in_telegram(tmp_path):
    kv, tg, runs = FakeKV(), FakeTelegram(), []
    kv.data[cloud.PREFIX + cloud.K_STATE] = json.dumps(dict(state(), generated_at=FRESH))
    webhook(make_bot(tmp_path, kv, tg, runs), update("/refresh"))
    assert runs == [1]
    assert tg.texts()[0] == "Оновлюю дані…"
    assert tg.texts()[-1].startswith("Готово, нового немає")


def test_refresh_while_busy(tmp_path):
    kv, tg = FakeKV(), FakeTelegram()
    kv.data[cloud.PREFIX + cloud.K_LOCK] = "someone"
    webhook(make_bot(tmp_path, kv, tg), update("/refresh"))
    assert "вже йде" in tg.texts()[-1]


def test_webhook_registered_once_in_production(tmp_path, monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.delenv("WEBAPP_URL", raising=False)
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "fp.example.app")
    kv, tg = FakeKV(), FakeTelegram()
    kv.data[cloud.PREFIX + cloud.K_STATE] = json.dumps(dict(state(), generated_at=FRESH))
    make_bot(tmp_path, kv, tg).run("cron")
    make_bot(tmp_path, kv, tg).run("cron")
    hooks = [p for m, p in tg.calls if m == "setWebhook"]
    assert len(hooks) == 1
    # 7 hours later it checks; a Mac bot removed the webhook meanwhile, so it is set again.
    later = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)
    tg.webhook_url = ""
    bot = make_bot(tmp_path, kv, tg)
    bot.now = lambda: later
    bot.ensure_webhook()
    assert [m for m, _ in tg.calls].count("setWebhook") == 2
    assert hooks[0]["url"] == "https://fp.example.app/api/bot"
    assert hooks[0]["secret_token"] == cloud.webhook_secret(TOKEN)
    assert TOKEN not in hooks[0]["secret_token"]


def test_preview_never_touches_the_webhook(tmp_path, monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "preview")
    monkeypatch.setenv("WEBAPP_URL", "https://example.vercel.app")
    kv, tg = FakeKV(), FakeTelegram()
    kv.data[cloud.PREFIX + cloud.K_STATE] = json.dumps(dict(state(), generated_at=FRESH))
    make_bot(tmp_path, kv, tg).run("cron")
    assert tg.calls == []


# --- the real HTTP clients, with mock transports --------------------------------------------


def test_kv_speaks_upstash_rest():
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.headers["authorization"], json.loads(req.content)))
        return httpx.Response(200, json={"result": "OK"})

    kv = cloud.KV(
        "https://kv.example", "tok", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert kv.set("a", "1", ex=5, nx=True) is True
    assert seen == [("Bearer tok", ["SET", "football-predictor:a", "1", "NX", "EX", "5"])]


def test_telegram_errors_never_contain_the_token():
    def handler(req: httpx.Request):
        return httpx.Response(401, json={"ok": False, "description": f"bad {TOKEN}"})

    tg = cloud.Telegram(TOKEN, client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(cloud.TelegramError) as err:
        tg.send(1, "hi")
    assert TOKEN not in str(err.value)


def test_http_logs_never_carry_the_token(tmp_path):
    import logging

    kv = FakeKV()
    kv.data[cloud.PREFIX + cloud.K_STATE] = json.dumps(dict(state(), generated_at=FRESH))
    cloud.handle_http("GET", {}, b"", make_bot=lambda: make_bot(tmp_path, kv))
    assert logging.getLogger("httpx").level == logging.WARNING


def test_menu_button_refusal_keeps_the_webhook(tmp_path, monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.setenv("WEBAPP_URL", "https://example.vercel.app")
    kv, tg = FakeKV(), FakeTelegram()
    real = tg.call

    def call(method, **params):
        if method == "setChatMenuButton":
            raise cloud.TelegramError("setChatMenuButton: Bad Request: user not found")
        return real(method, **params)

    tg.call = call
    kv.data[cloud.PREFIX + cloud.K_STATE] = json.dumps(dict(state(), generated_at=FRESH))
    make_bot(tmp_path, kv, tg).run("cron")
    make_bot(tmp_path, kv, tg).run("cron")
    assert [m for m, _ in tg.calls].count("setWebhook") == 1

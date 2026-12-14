"""Telegram bot: owner-only handlers, schedule, no-spam notifications (no network)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from football_predictor.telegram import bot, texts
from football_predictor.telegram.bot import (
    REFUSAL,
    BotRuntime,
    catch_up_due,
    kickoff_run_times,
    last_due_run,
    make_handlers,
    owner_only,
)
from tests.remote_helpers import MID, make_agent, result, state

OWNER = 4242


def run(coro):
    return asyncio.run(coro)


def fake_update(chat_id=OWNER, user_id=OWNER, chat_type="private"):
    msg = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=user_id) if user_id is not None else None,
        effective_message=msg,
    )


def ctx():
    return SimpleNamespace(bot_data={}, args=[], job=None)


# --- owner only -------------------------------------------------------------------------------


def test_owner_gets_the_handler():
    inner = AsyncMock()
    upd = fake_update()
    run(owner_only(OWNER, inner)(upd, ctx()))
    inner.assert_awaited_once()
    upd.effective_message.reply_text.assert_not_called()


@pytest.mark.parametrize(
    "chat_id, user_id, chat_type",
    [(7, 7, "private"), (-100123, OWNER, "group"), (OWNER, 7, "private")],
)
def test_everyone_else_is_politely_refused(chat_id, user_id, chat_type):
    inner = AsyncMock()
    c = ctx()
    upd = fake_update(chat_id, user_id, chat_type)
    handler = owner_only(OWNER, inner)
    run(handler(upd, c))
    run(handler(upd, c))  # no second refusal within the hour: no spam relay for strangers
    inner.assert_not_called()
    upd.effective_message.reply_text.assert_awaited_once_with(REFUSAL)


# --- handlers ---------------------------------------------------------------------------------


def runtime(tmp_path, msgs, url="https://fp.example", updater=None):
    agent = make_agent(tmp_path, msgs, updater=updater)
    app = SimpleNamespace(bot=SimpleNamespace(set_chat_menu_button=AsyncMock()), job_queue=None)
    return BotRuntime(app, agent, OWNER, url)


def test_start_shows_the_mini_app_button_and_sets_the_menu(tmp_path):
    rt = runtime(tmp_path, [])
    upd = fake_update()
    run(make_handlers(rt)["start"](upd, ctx()))
    kwargs = upd.effective_message.reply_text.await_args.kwargs
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.web_app.url == "https://fp.example"
    rt.app.bot.set_chat_menu_button.assert_awaited_once()
    assert rt.app.bot.set_chat_menu_button.await_args.kwargs["chat_id"] == OWNER


def test_start_without_webapp_url(tmp_path):
    rt = runtime(tmp_path, [], url=None)
    upd = fake_update()
    run(make_handlers(rt)["start"](upd, ctx()))
    assert "WEBAPP_URL" in upd.effective_message.reply_text.await_args.args[0]


def test_picks_text_in_kyiv_time_and_virtual(tmp_path):
    rt = runtime(tmp_path, [])
    upd = fake_update()
    run(make_handlers(rt)["picks"](upd, ctx()))
    text = upd.effective_message.reply_text.await_args.args[0]
    # 15:00 UTC on Saturday 19 Dec = 17:00 in Kyiv (EET, UTC+2).
    assert "сб 19.12 17:00 — Брентфорд – Іпсвіч: П1 @ 1.64, 30 грн" in text
    assert texts.VIRTUAL in text and "Фулгем" not in text  # no pick on that match


def test_picks_without_data_and_without_picks(tmp_path):
    assert "/refresh" in texts.picks_text(None)
    st = state()
    for m in st["upcoming"]:
        m["pick"] = None
    assert "немає" in texts.picks_text(st)


def test_bank_text_separates_virtual_and_real(tmp_path):
    rt = runtime(tmp_path, [])
    rt.agent.mark(MID, "placed", odds=1.8, stake=100)
    upd = fake_update()
    run(make_handlers(rt)["bank"](upd, ctx()))
    text = upd.effective_message.reply_text.await_args.args[0]
    assert text.startswith("Віртуальний банк: 1 000 грн")
    assert "Мої реальні ставки: 1" in text and "Очікують: 1 (100 грн)" in text


def test_refresh_replies_when_nothing_is_new(tmp_path):
    msgs: list[str] = []
    rt = runtime(tmp_path, msgs, updater=lambda *a, **k: result(tmp_path))
    upd = fake_update()
    run(make_handlers(rt)["refresh"](upd, ctx()))
    replies = [c.args[0] for c in upd.effective_message.reply_text.await_args_list]
    assert replies[0] == "Оновлюю дані…" and replies[1].startswith("Готово, нового немає")
    assert msgs == []


def test_refresh_with_news_sends_one_message(tmp_path):
    msgs: list[str] = []
    st = state()
    news = result(tmp_path, new_picks=st["upcoming"][:1])
    rt = runtime(tmp_path, msgs, updater=lambda *a, **k: news)
    upd = fake_update()
    run(make_handlers(rt)["refresh"](upd, ctx()))
    assert len(upd.effective_message.reply_text.await_args_list) == 1  # just "Оновлюю…"
    assert len(msgs) == 1 and msgs[0].startswith("🆕 Нові ставки-підказки (віртуальний банк)")


# --- no spam ----------------------------------------------------------------------------------


def test_scheduled_update_is_silent_without_news(tmp_path):
    msgs: list[str] = []
    agent = make_agent(tmp_path, msgs, updater=lambda *a, **k: result(tmp_path))
    assert agent.update() is not None
    assert msgs == []


def test_settled_bets_are_announced(tmp_path):
    msgs: list[str] = []
    settled = [{"match_id": MID, "home": "Brentford", "away": "Ipswich", "status": "won",
                "outcome": "h", "odds": 1.64, "pnl": 19.2,
                "home_goals": 2, "away_goals": 0}]  # fmt: skip
    mine = [{**settled[0], "status": "lost", "pnl": -100, "odds": 1.8}]
    agent = make_agent(
        tmp_path, msgs, updater=lambda *a, **k: result(tmp_path, settled=settled, settled_mine=mine)
    )
    agent.update()
    assert len(msgs) == 1
    text = msgs[0]
    assert "Розраховано (віртуальний банк)" in text
    assert "✅ Брентфорд – Іпсвіч 2:0, П1 @ 1.64: +19.20 грн" in text
    assert "Мої реальні ставки:\n❌ Брентфорд – Іпсвіч 2:0, П1 @ 1.80: -100 грн" in text


def test_errors_are_reported_once_and_never_raised(tmp_path):
    msgs: list[str] = []
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("football-data.co.uk is down bot123:SECRET")
        return result(tmp_path)

    agent = make_agent(tmp_path, msgs, updater=flaky)
    assert agent.update() is None and agent.update() is None  # no exception
    assert len(msgs) == 1 and msgs[0].startswith("❌ Оновлення даних не вдалося")
    assert "SECRET" not in msgs[0]
    agent.update()
    assert msgs[-1] == "✅ Оновлення даних знову працює." and len(msgs) == 2


def test_a_broken_notifier_does_not_break_the_update(tmp_path):
    def boom(text):
        raise RuntimeError("telegram down")

    agent = make_agent(tmp_path, [], updater=lambda *a, **k: result(tmp_path, new_picks=[]))
    agent.notify = boom
    agent.report_error("x", RuntimeError("y"))  # swallowed
    assert agent.update() is not None


def test_update_text_is_none_without_news():
    assert texts.update_text(state(), [], [], []) is None


# --- schedule ---------------------------------------------------------------------------------

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)


def _ko(*isos):
    return [{"kickoff": t} for t in isos]


def test_kickoff_run_times():
    up = _ko(
        "2026-12-19T10:30:00Z",  # run time already past -> skipped
        "2026-12-19T12:30:00Z",
        "2026-12-19T12:45:00Z",  # within 30 min of the previous run -> shares it
        "2026-12-19T15:00:00Z",
        "2026-12-19T15:00:00Z",  # duplicate
        "2027-01-10T15:00:00Z",  # beyond the horizon
    )
    assert kickoff_run_times(up, NOW) == [
        datetime(2026, 12, 19, 10, 30, tzinfo=UTC),
        datetime(2026, 12, 19, 13, 0, tzinfo=UTC),
    ]


def test_last_due_run_and_catch_up():
    # 09:00 UTC = 11:00 Kyiv: today's 10:05 Kyiv run (08:05 UTC) is due.
    assert last_due_run(None, NOW) == datetime(2026, 12, 19, 8, 5, tzinfo=UTC)
    # 07:00 UTC = 09:00 Kyiv: yesterday's run is the last due one.
    early = datetime(2026, 12, 19, 7, 0, tzinfo=UTC)
    assert last_due_run(None, early) == datetime(2026, 12, 18, 8, 5, tzinfo=UTC)
    # A kick-off at 10:30 UTC: its run at 08:30 is due at 09:00.
    st = {"generated_at": "2026-12-19T08:10:00Z", "upcoming": _ko("2026-12-19T10:30:00Z")}
    assert last_due_run(st, NOW) == datetime(2026, 12, 19, 8, 30, tzinfo=UTC)
    assert catch_up_due(st, NOW)  # data from 08:10 predates the 08:30 run
    assert not catch_up_due({**st, "generated_at": "2026-12-19T08:31:00Z"}, NOW)
    assert catch_up_due(None, NOW) and catch_up_due({}, NOW)


class FakeJob:
    def __init__(self, name, when):
        self.name, self.when, self.removed = name, when, False

    def schedule_removal(self):
        self.removed = True


class FakeJobQueue:
    def __init__(self):
        self._jobs: list[FakeJob] = []

    def jobs(self):
        return tuple(j for j in self._jobs if not j.removed)

    def run_once(self, callback, when, name=None, job_kwargs=None):
        self._jobs.append(FakeJob(name, when))


def test_schedule_kickoffs_replans(tmp_path):
    rt = runtime(tmp_path, [])
    jq = FakeJobQueue()
    rt.app.job_queue = jq
    st = {"upcoming": _ko("2026-12-19T12:30:00Z", "2026-12-19T15:00:00Z")}
    rt.schedule_kickoffs(st, NOW)
    assert [j.name for j in jq.jobs()] == ["kickoff:2026-12-19T10:30Z", "kickoff:2026-12-19T13:00Z"]
    rt.schedule_kickoffs(st, NOW)  # idempotent
    assert len(jq.jobs()) == 2
    rt.schedule_kickoffs({"upcoming": _ko("2026-12-19T15:00:00Z")}, NOW)  # one was postponed
    assert [j.name for j in jq.jobs()] == ["kickoff:2026-12-19T13:00Z"]


def test_update_pushes_and_replans(tmp_path):
    rt = runtime(tmp_path, [], updater=lambda *a, **k: result(tmp_path))
    rt.app.job_queue = FakeJobQueue()
    rt.relay = SimpleNamespace(push_safely=AsyncMock(return_value=True))
    assert run(rt.update("daily")) is not None
    rt.relay.push_safely.assert_awaited_once_with(force=True)
    run(rt.update("app", push=False))  # the relay pushes itself after a command
    assert rt.relay.push_safely.await_count == 1


def test_scheduled_job_never_raises(tmp_path, monkeypatch):
    rt = runtime(tmp_path, [])
    monkeypatch.setattr(rt, "update", AsyncMock(side_effect=RuntimeError("boom")))
    run(rt._job(SimpleNamespace(job=SimpleNamespace(name="daily"))))


def test_notifier_from_a_worker_thread(tmp_path):
    sent = []

    async def main():
        loop = asyncio.get_running_loop()

        async def send_message(chat_id, text):
            sent.append((chat_id, text))

        app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
        notify = bot.make_notifier(app, OWNER, loop)
        await asyncio.to_thread(notify, "з потоку")
        notify("з циклу")
        await asyncio.sleep(0)

    run(main())
    assert sent == [(OWNER, "з потоку"), (OWNER, "з циклу")]


def test_chat_id_helper():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "telegram_chat_id.py"
    spec = importlib.util.spec_from_file_location("telegram_chat_id", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    data = {"ok": True, "result": [
        {"message": {"chat": {"id": 4242, "first_name": "Б"}}},
        {"edited_message": {"chat": {"id": 7, "username": "x"}}},
        {"my_chat_member": {}},
    ]}  # fmt: skip
    assert mod.chats_from_updates(data) == {4242: "Б", 7: "x"}


def test_menu_button_failure_is_not_fatal(tmp_path):
    rt = runtime(tmp_path, [])
    rt.app.bot.set_chat_menu_button = AsyncMock(side_effect=RuntimeError("no network"))
    run(rt.set_menu_button())


def test_daily_time_is_kyiv():
    assert bot.DAILY_AT.hour == 10 and bot.DAILY_AT.minute == 5
    assert str(bot.DAILY_AT.tzinfo) in ("Europe/Kyiv", "Europe/Kiev")
    assert timedelta(hours=2) == bot.KICKOFF_LEAD


def test_real_application_wiring_offline(tmp_path):
    """python-telegram-bot accepts the handlers and jobs (nothing is sent: never started)."""
    app = bot.build_app("123456:TEST-not-a-real-token")
    agent = make_agent(tmp_path, [])
    rt = BotRuntime(app, agent, OWNER, "https://fp.example")
    bot.register_handlers(app, rt)
    assert len(app.handlers[0]) == 6  # 5 commands + the catch-all
    rt.schedule_daily()
    planned = rt.schedule_kickoffs(state(), datetime(2026, 12, 18, 9, 0, tzinfo=UTC))
    assert planned == [datetime(2026, 12, 19, 13, 0, tzinfo=UTC),
                       datetime(2026, 12, 19, 15, 30, tzinfo=UTC)]  # fmt: skip
    names = sorted(j.name for j in app.job_queue.jobs())
    assert names == ["daily", "kickoff:2026-12-19T13:00Z", "kickoff:2026-12-19T15:30Z"]

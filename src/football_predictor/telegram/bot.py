"""Telegram bot for the owner only (TG_CHAT_ID); everyone else gets a polite refusal.

Commands: /start (Mini App button + chat menu button), /picks, /bank, /refresh, /help.
Jobs (PTB JobQueue): the update pipeline daily at 10:05 Kyiv time and 2 h before each upcoming
kick-off; after each run the state is pushed to the Mini App (webapp/relay.py) and a message is
sent only if there are new picks or newly settled bets. The pipeline is blocking, so it runs in
a worker thread (Agent.update), and it never raises: failures are logged and reported once.
"""

from __future__ import annotations

import asyncio
import time as _time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pandas as pd
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Update,
    WebAppInfo,
)
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from football_predictor.agent import Agent
from football_predictor.data.fixtures import KYIV
from football_predictor.log import get_logger
from football_predictor.update import UpdateResult

log = get_logger(__name__)

MAX_LEN = 4000  # Telegram's limit is 4096
DAILY_AT = time(10, 5, tzinfo=KYIV)
KICKOFF_LEAD = timedelta(hours=2)
KICKOFF_MERGE = timedelta(minutes=30)  # kick-offs this close share one run
KICKOFF_HORIZON = timedelta(days=8)
KICKOFF_JOB = "kickoff:"
REFUSE_EVERY_S = 3600  # at most one refusal per stranger's chat per hour

REFUSAL = "Вибачте, це приватний бот: він працює лише для свого власника."
HELP = (
    "/picks — ставки-підказки (віртуальний банк)\n"
    "/bank — віртуальний банк і мої реальні ставки\n"
    "/refresh — оновити дані зараз\n"
    "/start — відкрити застосунок"
)
INTRO = "Прогнози футбольних матчів. Гроші у підказках віртуальні; це не порада робити ставки."


def build_app(token: str) -> Application:
    return Application.builder().token(token).build()


def make_notifier(app: Application, chat_id: int, loop: asyncio.AbstractEventLoop) -> Callable:
    """send(text) usable from the event loop and from worker threads."""

    def notify(text: str) -> None:
        log.info("notify", chars=len(text))
        coro = app.bot.send_message(chat_id=chat_id, text=text[:MAX_LEN])
        try:
            in_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            in_loop = False
        if in_loop:  # waiting here would block the loop that has to send it
            loop.create_task(coro)
            return
        try:
            asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=30)
        except Exception as exc:  # a lost message must never break the pipeline
            log.warning("telegram_send_failed", error=type(exc).__name__)

    return notify


# --- schedule -------------------------------------------------------------------------------


def _utc(ts: Any) -> datetime:
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.to_pydatetime()


def kickoff_run_times(
    upcoming: Iterable[Mapping[str, Any]],
    now: datetime,
    lead: timedelta = KICKOFF_LEAD,
    merge: timedelta = KICKOFF_MERGE,
    horizon: timedelta = KICKOFF_HORIZON,
) -> list[datetime]:
    """When to rerun before kick-offs: `lead` before each, future only, within `horizon`;
    a kick-off within `merge` of the previous run shares it."""
    out: list[datetime] = []
    for t in sorted({_utc(m["kickoff"]) - lead for m in upcoming if m.get("kickoff")}):
        if t <= now or t > now + horizon:
            continue
        if out and t - out[-1] < merge:
            continue
        out.append(t)
    return out


def last_due_run(state: Mapping[str, Any] | None, now: datetime) -> datetime:
    """The most recent scheduled run time at or before `now` (daily 10:05 Kyiv, or 2 h before a
    kick-off that has not happened yet)."""
    local = now.astimezone(KYIV)
    daily = datetime.combine(local.date(), DAILY_AT.replace(tzinfo=None), KYIV)
    if daily > local:
        daily -= timedelta(days=1)
    due = daily.astimezone(UTC)
    for m in (state or {}).get("upcoming") or []:
        ko = _utc(m["kickoff"])
        if ko - KICKOFF_LEAD <= now < ko:
            due = max(due, ko - KICKOFF_LEAD)
    return due


def catch_up_due(state: Mapping[str, Any] | None, now: datetime) -> bool:
    """True if a scheduled run was missed (Mac asleep or bot down): no data, or data older
    than the last due run."""
    if not state or not state.get("generated_at"):
        return True
    return _utc(state["generated_at"]) < last_due_run(state, now)


# --- runtime ----------------------------------------------------------------------------------


class BotRuntime:
    """Glue between Telegram, the agent (blocking pipeline) and the relay (Vercel)."""

    def __init__(self, app: Application, agent: Agent, chat_id: int, webapp_url: str | None):
        self.app, self.agent, self.chat_id, self.webapp_url = app, agent, chat_id, webapp_url
        self.relay = None  # set by scripts/run_bot.py when WEBAPP_URL and the key are present

    async def update(self, reason: str, *, push: bool = True) -> UpdateResult | None:
        res = await asyncio.to_thread(self.agent.update, reason)
        if res is not None:
            self.schedule_kickoffs(res.state)
            if push and self.relay is not None:
                await self.relay.push_safely(force=True)
        return res

    async def set_menu_button(self) -> None:
        if not self.webapp_url:
            return
        try:
            await self.app.bot.set_chat_menu_button(
                chat_id=self.chat_id,
                menu_button=MenuButtonWebApp("Прогнози", WebAppInfo(self.webapp_url)),
            )
            log.info("menu_button_set")
        except Exception as exc:
            log.warning("menu_button_failed", error=type(exc).__name__)

    # jobs
    async def _job(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await self.update(ctx.job.name if ctx.job else "schedule")
        except Exception:  # never let a job kill the scheduler
            log.exception("job_failed")

    def schedule_daily(self) -> None:
        self.app.job_queue.run_daily(
            self._job,
            time=DAILY_AT,
            name="daily",
            job_kwargs={"misfire_grace_time": 6 * 3600, "coalesce": True},
        )

    def schedule_kickoffs(self, state: Mapping[str, Any] | None, now: datetime | None = None):
        """(Re)plans the pre-kick-off runs from the current fixtures."""
        jq = self.app.job_queue
        if jq is None:
            return []
        now = now or datetime.now(UTC)
        times = kickoff_run_times((state or {}).get("upcoming") or [], now)
        wanted = {f"{KICKOFF_JOB}{t:%Y-%m-%dT%H:%MZ}": t for t in times}
        for job in jq.jobs():
            if job.name and job.name.startswith(KICKOFF_JOB) and job.name not in wanted:
                job.schedule_removal()
        have = {j.name for j in jq.jobs()}
        for name, t in wanted.items():
            if name not in have:
                jq.run_once(self._job, when=t, name=name,
                            job_kwargs={"misfire_grace_time": 3600})  # fmt: skip
        log.info("kickoff_runs_planned", n=len(wanted))
        return sorted(wanted.values())

    async def catch_up(self) -> None:
        if catch_up_due(self.agent.current_state(), datetime.now(UTC)):
            await self.update("catch_up")

    async def on_wake(self, slept_s: float) -> None:
        log.info("woke_from_sleep", slept_min=round(slept_s / 60))
        jq = self.app.job_queue
        if jq is not None:
            try:
                jq.scheduler.wakeup()  # its timer is late by the time slept
            except Exception:
                log.exception("scheduler_wakeup_failed")
        await self.catch_up()
        if self.relay is not None:
            await self.relay.tick(push=True)  # commands queued meanwhile


# --- handlers ---------------------------------------------------------------------------------


def is_owner(update: Update, chat_id: int) -> bool:
    chat, user = update.effective_chat, update.effective_user
    return chat is not None and chat.id == chat_id and (user is None or user.id == chat_id)


def owner_only(chat_id: int, fn: Callable) -> Callable:
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if is_owner(update, chat_id):
            await fn(update, ctx)
            return
        chat = update.effective_chat
        log.warning("refused", chat_type=chat.type if chat else None)
        refused = ctx.bot_data.setdefault("refused", {})
        key = chat.id if chat else None
        if _time.time() - refused.get(key, 0) < REFUSE_EVERY_S:
            return
        refused[key] = _time.time()
        msg = update.effective_message
        if msg is not None:
            try:
                await msg.reply_text(REFUSAL)
            except Exception as exc:
                log.warning("refusal_failed", error=type(exc).__name__)

    return wrapper


def make_handlers(rt: BotRuntime) -> dict[str, Callable]:
    agent = rt.agent

    async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not rt.webapp_url:
            await update.effective_message.reply_text(
                f"{INTRO}\n\nЗастосунок ще не налаштований: додайте WEBAPP_URL у .env і "
                f"перезапустіть бота.\n\n{HELP}"
            )
            return
        await rt.set_menu_button()
        button = InlineKeyboardButton("⚽ Відкрити прогнози", web_app=WebAppInfo(rt.webapp_url))
        await update.effective_message.reply_text(
            f"{INTRO}\n\n{HELP}", reply_markup=InlineKeyboardMarkup([[button]])
        )

    async def picks(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        text = await asyncio.to_thread(agent.picks_text)
        await update.effective_message.reply_text(text[:MAX_LEN])

    async def bank(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        text = await asyncio.to_thread(agent.bank_text)
        await update.effective_message.reply_text(text[:MAX_LEN])

    async def refresh(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        busy = agent.lock.locked()
        await msg.reply_text("Оновлення вже йде, зачекайте…" if busy else "Оновлюю дані…")
        res = await rt.update("manual")
        if res is None:
            await msg.reply_text("Не вдалося оновити дані. Подробиці — у logs/ на Mac.")
        elif agent.update_message(res) is None:  # otherwise the agent already sent the news
            st = res.state
            n_picks = sum(1 for m in st.get("upcoming") or [] if m.get("pick"))
            await msg.reply_text(
                f"Готово, нового немає: {len(st.get('upcoming') or [])} матчів попереду, "
                f"підказок {n_picks}. /picks"
            )

    async def help_(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(HELP)

    return {"start": start, "picks": picks, "bank": bank, "refresh": refresh, "help": help_}


async def _on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("telegram_handler_error", error=type(ctx.error).__name__ if ctx.error else None)


def register_handlers(app: Application, rt: BotRuntime) -> None:
    handlers = make_handlers(rt)
    for name, fn in handlers.items():
        app.add_handler(CommandHandler(name, owner_only(rt.chat_id, fn)))
    # Anything else: help for the owner, a refusal for everyone else.
    app.add_handler(MessageHandler(filters.ALL, owner_only(rt.chat_id, handlers["help"])))
    app.add_error_handler(_on_error)

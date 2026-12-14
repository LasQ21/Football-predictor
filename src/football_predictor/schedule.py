"""When the update pipeline is due: daily at 10:05 Kyiv time and 2 h before each kick-off.

Shared by the Mac bot (telegram/bot.py, PTB JobQueue) and the cloud worker (cloud.py, which
runs whenever Vercel Cron or the Mini App wakes it and only updates when a run is due). No
Telegram library here, so the cloud function does not need it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pandas as pd

from football_predictor.data.fixtures import KYIV

DAILY_AT = time(10, 5, tzinfo=KYIV)
KICKOFF_LEAD = timedelta(hours=2)
KICKOFF_MERGE = timedelta(minutes=30)  # kick-offs this close share one run
KICKOFF_HORIZON = timedelta(days=8)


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

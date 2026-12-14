"""Notice when the Mac wakes from sleep.

asyncio (and so APScheduler) times its waits with time.monotonic(), which on macOS is
mach_absolute_time() and stops while the machine sleeps. After a night asleep every pending
job fires late by the time slept, and a cron job whose misfire grace ran out is skipped.
The wall clock keeps running, so a jump in it between two short waits means we slept.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

CHECK_S = 60
MIN_SLEEP_S = 300  # shorter gaps are ordinary jitter or a busy event loop


async def watch_for_wake(
    on_wake: Callable[[float], Awaitable[None]],
    check_s: float = CHECK_S,
    min_sleep_s: float = MIN_SLEEP_S,
    clock: Callable[[], float] = time.time,
) -> None:
    """Call `on_wake(seconds_slept)` within `check_s` of waking; runs until cancelled."""
    last = clock()
    while True:
        await asyncio.sleep(check_s)
        gap = clock() - last - check_s
        if gap > min_sleep_s:
            await on_wake(gap)
        last = clock()  # after on_wake, so a long catch-up is not mistaken for sleep

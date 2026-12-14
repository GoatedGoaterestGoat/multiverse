"""A quicker idle check for dashboard tests. Nothing here runs in a dashboard a person opens."""
import asyncio
from contextlib import contextmanager
from time import monotonic, process_time

from .. import store

SLICE, CAP = 0.005, 0.25  # seconds: one sleep, and the longest wait


async def idle_soon(*_, **__):
    """Textual's wait_for_idle, sooner: idle is under 5% of one CPU over a sleep of SLICE, and a wait ends after CAP.

    Textual's sleeps 20 ms, twice for each key a test presses. The 5% is of the time really slept: a busy machine wakes
    a sleep late, and a fixed allowance, like Textual's, scaled down to SLICE, is then used up by the dashboard's
    ordinary work, so that each wait runs to its end."""
    start = monotonic()
    while True:
        cpu, at = process_time(), monotonic()
        await asyncio.sleep(SLICE)
        now = monotonic()
        if now - start >= CAP or process_time() - cpu < (now - at) * 0.05:
            return


@contextmanager
def quick_idle():
    """Put idle_soon where Textual's test driver looks for wait_for_idle, under the test suite's shorter waits only
    (store.fast_test_timings). A Textual without that name keeps its own check."""
    places = {}
    if store.fast_test_timings():
        from textual import app, pilot
        places = {module: module.wait_for_idle for module in (app, pilot)
                  if getattr(module, "wait_for_idle", idle_soon) is not idle_soon}
    for module in places:
        module.wait_for_idle = idle_soon
    try:
        yield
    finally:
        for module, own in places.items():
            module.wait_for_idle = own

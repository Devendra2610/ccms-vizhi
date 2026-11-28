"""In-process scheduler: the fetch job every FETCH_EVERY_MINUTES, a 7-day reconcile once a day, and
the hearing radar after every run. Each job is idempotent, so a missed or doubled tick is harmless."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

from . import config
from . import workflow as wf
from .db import get_db
from .ingest import HttpMiddleware, run_fetch

log = logging.getLogger("ccms.scheduler")
_started = False
_lock = threading.Lock()
state = {"last_tick": None, "last_result": None, "last_reconcile_day": None, "next_tick": None}


def tick(mode: str | None = None) -> dict:
    """Run one scheduled fetch (and the daily reconcile when due), then the hearing radar."""
    with _lock:
        db = get_db()
        now = config.ist_now()
        res = run_fetch(db, HttpMiddleware(), now=now, mode=mode or "SCHEDULED")
        if mode is None and state["last_reconcile_day"] != now.date() and now.hour >= 2:
            res["reconcile"] = run_fetch(db, HttpMiddleware(), now=now, mode="RECONCILE")
            state["last_reconcile_day"] = now.date()
        with db.tx() as c:
            res["alerts"] = wf.hearing_radar(c, now.date())
        state["last_tick"], state["last_result"] = now, res
        return res


def next_boundary(t: datetime, every: timedelta) -> datetime:
    """The next run time after `t`, on the same grid as the old cron job (00:00, 02:00, 04:00 ...)."""
    midnight = t.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + every * ((t - midnight) // every + 1)


def _loop():
    every = timedelta(minutes=config.FETCH_EVERY_MINUTES)
    time.sleep(20)  # let the web server and the mock middleware come up first
    due = config.ist_now()  # run once at start-up, then on every boundary of the (demo) clock
    while True:
        now = config.ist_now()
        if now >= due:
            try:
                tick()
            except Exception:
                log.exception("scheduled tick failed")
            # Wall-clock based, not sleep-based: a laptop that slept or a container that was paused
            # still runs on the next boundary instead of drifting by the time it was away.
            due = next_boundary(config.ist_now(), every)
            state["next_tick"] = due
        time.sleep(15)


def start():
    global _started
    if _started or not config.SCHEDULER_ENABLED:
        return
    _started = True
    threading.Thread(target=_loop, name="ccms-scheduler", daemon=True).start()

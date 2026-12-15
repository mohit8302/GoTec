"""
Deadline reminders. Pure DB work - zero LLM calls.

Every minute: for each open task whose deadline is within REMIND_HOURS (or
passed), post one reminder. The kv key includes the deadline, so a task is
reminded once - and again only if its deadline changes.
"""

import asyncio
import logging
import os
from datetime import datetime, timedelta

from . import db
from .realtime import hub

log = logging.getLogger("reminders")

REMIND_HOURS = float(os.getenv("REMIND_HOURS", "24"))
CHECK_SECONDS = 60


def _parse(deadline: str | None) -> datetime | None:
    if not deadline:
        return None
    try:
        d = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.astimezone()   # naive -> assume local time


def _human(delta: timedelta) -> str:
    mins = int(delta.total_seconds() // 60)
    if mins < 0:
        return "is **overdue**"
    if mins < 60:
        return f"is due in **{mins} min**"
    return f"is due in **{mins // 60}h {mins % 60}m**"


async def check_once() -> int:
    now = datetime.now().astimezone()
    sent = 0
    for t in db.open_tasks():
        due = _parse(t["deadline"])
        if not due or due - now > timedelta(hours=REMIND_HOURS):
            continue
        key = f"reminded:{t['id']}:{t['deadline']}"
        if db.get_kv(key):
            continue
        db.set_kv(key, now.isoformat())
        text = f"⏰ Reminder: **{t['title']}** {_human(due - now)} ({due.strftime('%a %d %b, %H:%M')})."
        if t["suggested_action"]:
            text += f"\n💡 {t['suggested_action']}"
        await hub.post("assistant", text, kind="reminder", meta={"task_id": t["id"]})
        sent += 1
    return sent


async def run_reminders() -> None:
    log.info("Reminder loop started (window %sh)", REMIND_HOURS)
    while True:
        try:
            await check_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("Reminder check failed: %s", e)
        await asyncio.sleep(CHECK_SECONDS)

"""
jobs/alarms.py
--------------
Rings an event alarm (utils/alarms_store.py) on the phone. The device rings by
itself from the list it caches at each sync (jobs/device_sync.py) and reports
the button press to POST /device/alarm/{id}/ack. The push here is the backup:

- the device can report a press and is in touch: a normal push now, and a
  second, loud one if no press is reported in ESCALATE_AFTER;
- otherwise (never flashed with alarm support, flat, out of wifi): the push
  is loud straight away, since nothing could tell us it was heard.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

from apscheduler.triggers.date import DateTrigger

from agent.scheduler import scheduler
from utils import alarms_store, device_state
from utils.datetime import format_when
from utils.notify import notify_error, send_gotify

logger = logging.getLogger(__name__)

ALARM_PRIORITY = 7
LOUD_PRIORITY = 10
# The device rings for one minute (ALARM_RING_MAX_MS in firmware/main); the
# rest lets a late press reach us.
ESCALATE_AFTER = timedelta(seconds=90)
DEVICE_SILENT_AFTER_SECONDS = 30 * 60


def _span(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {rest} min" if rest else f"{hours} h"
    days = round(hours / 24)
    return "1 day" if days == 1 else f"{days} days"


def alarm_text(alarm: dict, now: datetime) -> str:
    start = datetime.fromtimestamp(alarm["event_start"], timezone.utc)
    left = (start - now).total_seconds()
    if alarm["all_day"]:
        text = "All day today"
    elif left >= 60:
        text = f"In {_span(left)}: {format_when(start, now=now)}"
    elif left > -60:
        text = "Starting now"
    else:
        text = f"Started {format_when(start, now=now)}"
    return f"{text}\n{alarm['location']}" if alarm["location"] else text


def _device_will_answer(now_epoch: float) -> bool:
    state = device_state.get_state()
    return bool(
        state and state["supports_alarms"] and now_epoch - state["last_synced_at"] < DEVICE_SILENT_AFTER_SECONDS
    )


async def fire_alarm(alarm_id: str) -> None:
    try:
        alarm = await asyncio.to_thread(alarms_store.get_alarm, alarm_id)
        if alarm is None or not await asyncio.to_thread(alarms_store.mark_fired, alarm_id):
            return
        now = datetime.now(timezone.utc)
        # An all-day event only chimes once on the device, with no button to press.
        wait_for_press = not alarm["all_day"] and await asyncio.to_thread(_device_will_answer, time.time())
        if wait_for_press:
            scheduler.add_job(
                escalate_alarm, trigger=DateTrigger(run_date=now + ESCALATE_AFTER), args=[alarm_id],
                id=f"alarm_escalate:{alarm_id}", replace_existing=True, misfire_grace_time=None,
            )
        quiet = wait_for_press or alarm["all_day"]
        await asyncio.to_thread(
            send_gotify, alarm["title"], alarm_text(alarm, now), ALARM_PRIORITY if quiet else LOUD_PRIORITY
        )
        logger.info("Rang alarm %s: %s", alarm_id, alarm["title"])
    except Exception as e:
        logger.exception("Alarm %s failed to ring", alarm_id)
        await asyncio.to_thread(notify_error, "An event alarm failed to ring", e)


async def escalate_alarm(alarm_id: str) -> None:
    alarm = await asyncio.to_thread(alarms_store.get_alarm, alarm_id)
    if alarm is None or alarm["status"] != "fired":
        return
    await asyncio.to_thread(
        send_gotify, f"Not acknowledged: {alarm['title']}",
        alarm_text(alarm, datetime.now(timezone.utc)), LOUD_PRIORITY,
    )
    logger.info("Escalated alarm %s", alarm_id)


async def schedule_pending() -> None:
    """Bring the scheduler's jobs in line with the pending alarms. One already
    due (the app was down) rings now, but only the latest per occurrence."""
    pending = await asyncio.to_thread(alarms_store.list_pending)
    now = datetime.now(timezone.utc)
    wanted = {f"alarm:{a['id']}" for a in pending}
    for job in scheduler.get_jobs():
        if job.id.startswith("alarm:") and job.id not in wanted:
            job.remove()

    overdue: dict[tuple[str, int], dict] = {}
    for alarm in pending:  # soonest first
        due = datetime.fromtimestamp(alarm["due_at"], timezone.utc)
        if due <= now:
            earlier = overdue.get((alarm["event_uid"], alarm["event_start"]))
            if earlier:
                await asyncio.to_thread(alarms_store.mark_fired, earlier["id"])
            overdue[(alarm["event_uid"], alarm["event_start"])] = alarm
            continue
        scheduler.add_job(
            fire_alarm, trigger=DateTrigger(run_date=due), args=[alarm["id"]],
            id=f"alarm:{alarm['id']}", replace_existing=True, misfire_grace_time=None,
        )
    for alarm in overdue.values():
        await fire_alarm(alarm["id"])

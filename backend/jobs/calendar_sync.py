"""
jobs/calendar_sync.py
---------------------
Turns the calendar into alarms: every event rings, whoever added it. CalDAV
has no push, so this polls (settings.calendar_sync_interval_minutes), and also
runs moments after the app changes the calendar itself (request_sync).

Alert times come from, in order: the event's own list or mute set on the
Upcoming page; else the defaults for its type (settings.default_event_alerts)
plus any reminder the event carries. Two exceptions: an all-day event gets one
alarm, at the morning message, and the sprint and break blocks of a day plan
get none because agent/tools/planning.py sets their reminders.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agent.scheduler import scheduler
from agent.settings import settings
from jobs import alarms
from utils import alarms_store
from utils.caldav_client import event_bounds, get_events_in_range
from utils.event_types import MAX_ALERT_MINUTES, guess_type
from utils.notify import notify_error

logger = logging.getLogger(__name__)

SYNC_JOB_ID = "calendar_reminder_sync"
# Longer than the longest alert, so no alarm is already late when first seen.
LOOKAHEAD = timedelta(minutes=MAX_ALERT_MINUTES) + timedelta(days=7)
_ICS_UTC_FORMAT = "%Y%m%dT%H%M%SZ"

_lock = asyncio.Lock()


@dataclass(frozen=True)
class AlertPlan:
    type: str
    type_guessed: bool
    alerts: list[int]
    custom: bool
    muted: bool


def plan_alerts(event: dict, overrides: dict[str, dict]) -> AlertPlan:
    """An event's type and alert times, after the user's own choices."""
    override = overrides.get(event.get("uid"), {})
    chosen_type = override.get("type")
    kind = chosen_type or guess_type(event.get("summary") or "", event.get("location") or "")
    alerts = override.get("alerts")
    custom = alerts is not None
    if not custom:
        own = [m for m in event.get("alarm_minutes", []) if m <= MAX_ALERT_MINUTES]
        alerts = sorted({*settings.default_event_alerts[kind], *own}, reverse=True)
    return AlertPlan(kind, chosen_type is None, alerts, custom, bool(override.get("muted")))


def _due_times(event: dict, start: datetime, plan: AlertPlan) -> list[datetime]:
    if event.get("all_day"):
        hour, minute = (int(p) for p in settings.morning_time.split(":"))
        return [start.astimezone(settings.zoneinfo()).replace(hour=hour, minute=minute)]
    return [start - timedelta(minutes=m) for m in plan.alerts]


def alarms_for(events: list[dict], overrides: dict, rung: set, pending: list[dict], now: datetime) -> list[dict]:
    """The alarms that should be pending. `rung` holds the occurrences that
    have already had an alarm, `pending` the alarms stored now."""
    waiting = {(a["event_uid"], a["event_start"], a["due_at"]) for a in pending}
    wanted = []
    for event in events:
        if not event.get("uid") or event.get("generated"):
            continue
        plan = plan_alerts(event, overrides)
        if plan.muted:
            continue
        start, _ = event_bounds(event)
        start_epoch = int(start.timestamp())
        occurrence = (event["uid"], start_epoch)
        dues = _due_times(event, start, plan)
        # One that came due while the app was down is still owed.
        live = [d for d in dues if d > now or (*occurrence, int(d.timestamp())) in waiting]
        if dues and not live and start > now and occurrence not in rung:
            live = [start]  # added too late for any of its alerts: ring as it starts
        wanted += [
            {
                "event_uid": event["uid"],
                "event_start": start_epoch,
                "all_day": bool(event.get("all_day")),
                "due_at": int(due.timestamp()),
                "title": event.get("summary") or "(untitled)",
                "location": " ".join((event.get("location") or "").split()),
            }
            for due in live
        ]
    return wanted


def _rebuild() -> None:
    now = datetime.now(timezone.utc)
    # Back a day, for alarms still owed on an event that has since started.
    result = get_events_in_range(
        (now - timedelta(days=1)).strftime(_ICS_UTC_FORMAT), (now + LOOKAHEAD).strftime(_ICS_UTC_FORMAT)
    )
    if not result.get("success"):
        raise RuntimeError(result.get("error") or result.get("message") or "the calendar did not answer")
    wanted = alarms_for(
        result["events"], alarms_store.get_overrides(), alarms_store.rung_occurrences(),
        alarms_store.list_pending(), now,
    )
    alarms_store.replace_pending(wanted, int(now.timestamp()))


async def sync_event_alarms() -> None:
    async with _lock:
        try:
            await asyncio.to_thread(_rebuild)
        except Exception as e:
            # The alarms already stored stand until the calendar is back.
            logger.warning("Calendar sync failed, keeping the current alarms: %s", e)
        try:
            await alarms.schedule_pending()
        except Exception as e:
            logger.exception("Scheduling the event alarms failed")
            await asyncio.to_thread(notify_error, "Scheduling the event alarms failed", e)


def request_sync() -> None:
    """Sync in a couple of seconds. The delay folds a burst of changes, such
    as a day plan writing its blocks, into one run. Safe from any thread."""
    if scheduler.get_job(SYNC_JOB_ID) is not None:
        scheduler.modify_job(SYNC_JOB_ID, next_run_time=datetime.now(timezone.utc) + timedelta(seconds=2))

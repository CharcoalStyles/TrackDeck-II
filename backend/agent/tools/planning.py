"""
agent/tools/planning.py
------------------------
Tools for day planning: capturing a day's tasks (utils/plans_store.py) and
turning that list into a timeline of sprint/break blocks merged around the
day's actual calendar events.

add_planning_task is deliberately a single-item tool — a voice brain-dump
of several tasks ("25 min dishes, 30 min laundry...") is handled by the
LLM calling it once per item under the system prompt's multi-part-request
rule, not by a bespoke ingestion pipeline.

generate_schedule_blocks talks to utils.caldav_client and
utils.reminders_store/agent.scheduler directly rather than through the
LLM-facing add_calendar_event/set_reminder tools — it needs each event's
uid back (to link its boundary reminder) and to pass generated=True (an
internal-only flag add_calendar_event deliberately never exposes to the
LLM), neither of which the tool wrappers' plain-string return values
support.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from apscheduler.triggers.date import DateTrigger
from langchain_core.tools import tool

from agent.scheduler import scheduler
from agent.settings import settings
from jobs.reminders import fire_reminder
from utils import plans_store, reminders_store, task_library_store
from utils.caldav_client import create_or_update_event, delete_event, get_events_in_range
from utils.datetime import parse_local_datetime, text_to_utc
from utils.planning import (
    compute_schedule_blocks,
    format_reflection_digest,
    format_schedule,
    occupied_from_calendar_events,
    order_tasks,
    parse_order_hint,
    reflection_is_filled,
)

# Chunk and break sizes for a generated day: long tasks are split into
# 15-25 minute sprints with 5-15 minute breaks, in shuffled order.
CHUNK_RANGE = (15, 25)
BREAK_RANGE = (5, 15)

# How far back generate_schedule_blocks looks for reflections to surface —
# a week covers "same day last week" patterns without dredging up stale
# feedback.
RECENT_REFLECTION_DAYS = 7
RECENT_REFLECTION_LIMIT = 5

# One schedule build at a time: LangGraph runs same-turn tool calls
# concurrently, and two builds would each clear and refill the same day.
_generate_lock = threading.Lock()


def _resolve_date_str(date_str: Optional[str]) -> str:
    if date_str:
        return parse_local_datetime(date_str).strftime("%Y-%m-%d")
    return datetime.now(settings.zoneinfo()).strftime("%Y-%m-%d")


def _recent_reflections(before_date_str: str, days: int = RECENT_REFLECTION_DAYS) -> str:
    """Digest of filled-in reflections from the `days` before
    `before_date_str`, for generate_schedule_blocks to append to its
    return value — see that function's docstring for why this rides in
    the tool result rather than a separate call/system-prompt addition."""
    cutoff_date = datetime.strptime(before_date_str, "%Y-%m-%d").date()
    oldest = (datetime.strptime(before_date_str, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    entries = [
        (plan["date"], plan)
        for plan in plans_store.list_plans()
        if oldest <= plan["date"] < before_date_str and reflection_is_filled(plan)
    ]
    return format_reflection_digest(entries[:RECENT_REFLECTION_LIMIT])


def save_planning_tasks(date_str: str, tasks: list[tuple]) -> None:
    """Add one or more (task, duration_minutes[, after]) tasks to a day's
    plan — the LLM-free core of add_planning_task, also called directly by
    routes/day_planning.py so the dashboard's "Plan my day" form can save a
    whole plan's tasks without spending an agent turn on it."""
    plans_store.add_tasks(
        date_str,
        [(task.strip(), minutes, ((rest[0] if rest else None) or "").strip() or None) for task, minutes, *rest in tasks],
    )


def save_fixed_blocks(date_str: str, blocks: list[tuple[str, str, str]]) -> None:
    """Add one or more (name, start "HH:MM", end "HH:MM") fixed blocks to a
    day's plan — time already spoken for (e.g. "Work, 09:00-17:00") that
    generate_schedule_blocks treats as occupied on top of the day's real
    calendar events, and puts on the calendar itself if not already there."""
    plans_store.add_fixed_blocks(date_str, [(name.strip(), start, end) for name, start, end in blocks])


def _schedule_reminder(message: str, due: datetime, event_uid: Optional[str]) -> None:
    reminder_id = str(uuid.uuid4())
    reminders_store.create_reminder(
        reminder_id, message, int(due.astimezone(timezone.utc).timestamp()), event_uid,
        settings.chime_alert_sound_id or None,
    )
    scheduler.add_job(
        fire_reminder,
        trigger=DateTrigger(run_date=due),
        args=[reminder_id],
        id=f"reminder:{reminder_id}",
        replace_existing=True,
    )


@tool
def add_planning_task(task: str, duration_minutes: int, date: Optional[str] = None) -> str:
    """Add one task with a time estimate to a day's plan, for
    generate_schedule_blocks to arrange later. If the user lists several
    tasks at once, call this once per task, not a combined call.

    Args:
        task: A short description (e.g. "Kitchen dishes").
        duration_minutes: Estimated time to complete it, in minutes.
        date: The day this task is for, e.g. "2026-09-13". Defaults to
            today. Resolve relative language ("this Saturday") first,
            same as set_reminder.
    """
    date_str = _resolve_date_str(date)
    save_planning_tasks(date_str, [(task, duration_minutes)])
    return f"Added '{task}' ({duration_minutes} mins) to the {date_str} plan."


@tool
def generate_schedule_blocks(
    date: Optional[str] = None, start_time: Optional[str] = None, end_time: Optional[str] = None
) -> str:
    """Build a day's schedule: reads the day's planned tasks, merges
    them around that day's calendar events with breaks between sprints,
    saves the timeline, creates a calendar event per
    block, and schedules an end-of-block reminder for each. Also returns
    a digest of the past week's filled-in "End of Day Reflection"
    entries, if any — factor that feedback into how you talk about the
    new schedule.

    Args:
        date: The day to schedule, e.g. "2026-09-13". Defaults to today.
        start_time: "HH:MM" (24-hour) to start scheduling from — use this
            instead of guessing when planning only part of the day (e.g. an
            evening after work). Defaults to the wake_time setting.
        end_time: "HH:MM" (24-hour) to stop scheduling at. Defaults to the
            bedtime setting.
    """
    date_str = _resolve_date_str(date)
    with _generate_lock:
        planned = plans_store.list_tasks(date_str)
        if not planned:
            return f"No tasks with time estimates have been added for {date_str}."
        tasks = [(t["task"], t["minutes"]) for t in planned]

        tz = settings.zoneinfo()
        day_start_utc = text_to_utc(f"{date_str} 00:00:00")
        day_end_utc = text_to_utc(f"{date_str} 23:59:59")
        calendar_response = get_events_in_range(day_start_utc, day_end_utc)
        events = calendar_response.get("events", []) if calendar_response.get("success") else []
        # Blocks from an earlier run of this plan are replaced, not worked
        # around: drop them (and their boundary reminders) before looking
        # for free time.
        for event in [e for e in events if e.get("generated")]:
            if delete_event(event["uid"]).get("success"):
                for reminder_id in reminders_store.cancel_pending_for_event(event["uid"]):
                    try:
                        scheduler.remove_job(f"reminder:{reminder_id}")
                    except Exception:
                        pass
        events = [e for e in events if not e.get("generated")]
        occupied = occupied_from_calendar_events(events, tz)

        # Fixed blocks (e.g. "Work, 09:00-17:00") are time the user
        # already has spoken for, on top of whatever's actually on the
        # calendar — materialize each onto the calendar if it isn't
        # there yet (matched by summary+start, so re-generating/editing
        # a plan doesn't create duplicates), then fold its interval into
        # `occupied` so compute_schedule_blocks never places a task over it.
        fixed_blocks = plans_store.list_fixed_blocks(date_str)
        existing_by_summary_start = {
            (event.get("summary"), event.get("start")) for event in events
        }
        for name, block_start, block_end in fixed_blocks:
            start_dt = parse_local_datetime(f"{date_str} {block_start}:00")
            end_dt = parse_local_datetime(f"{date_str} {block_end}:00")
            start_iso = text_to_utc(start_dt.strftime("%Y-%m-%d %H:%M:%S"))
            if (name, start_iso) not in existing_by_summary_start:
                create_or_update_event(
                    uid=str(uuid.uuid4()),
                    summary=name,
                    start_iso=start_iso,
                    end_iso=text_to_utc(end_dt.strftime("%Y-%m-%d %H:%M:%S")),
                    generated=False,
                )
            occupied.append((start_dt, end_dt))

        window_start = parse_local_datetime(f"{date_str} {start_time or settings.wake_time}:00")
        window_end = parse_local_datetime(f"{date_str} {end_time or settings.bedtime}:00")

        hints = task_library_store.hints_by_label()
        tasks = order_tasks(tasks, hints)
        after = {t["task"].lower(): t["after"].lower() for t in planned if t["after"]}
        for label, _ in tasks:
            parsed = parse_order_hint(hints.get(label.strip().lower()))
            if parsed:
                rel, ref = parsed
                if rel == "after":
                    after.setdefault(label.strip().lower(), ref.strip().lower())
                else:  # "before X" means X comes after this task
                    after.setdefault(ref.strip().lower(), label.strip().lower())
        blocks, unscheduled = compute_schedule_blocks(
            tasks, occupied, window_start, window_end,
            chunk_range=CHUNK_RANGE, break_range=BREAK_RANGE, shuffle=True, after=after,
        )

        plans_store.save_schedule(date_str, format_schedule(blocks, unscheduled))

    # Breaks get calendar events too, not just tasks — the device-side
    # active/next view (and interval-chime reminders below) reads the
    # day's schedule purely from the calendar, so a break it doesn't know
    # about would be an invisible gap in that view. generated=True tags
    # each event so the device can tell a sprint/break block apart from a
    # real appointment (jobs/device_sync.py's calendar_events.generated).
    created = 0
    now = datetime.now(timezone.utc)
    for block in blocks:
        event_uid = str(uuid.uuid4())
        result = create_or_update_event(
            uid=event_uid,
            summary=block.label,
            start_iso=text_to_utc(block.start.strftime("%Y-%m-%d %H:%M:%S")),
            end_iso=text_to_utc(block.end.strftime("%Y-%m-%d %H:%M:%S")),
            generated=True,
        )
        if not result.get("success"):
            continue
        created += 1

        # One reminder per block, due when it STARTS ("Start: X" / "Break
        # time"), pinned to the configured chime sound
        # (agent/settings.py's chime_alert_sound_id) — the same ad-hoc
        # reminder mechanism set_reminder uses (agent/tools/alerts.py's
        # _create_reminder), invoked directly with a computed time.
        # event_uid links it to the calendar event it was scheduled for.
        # A block already under way (re-planning mid-day) gets none.
        if block.start > now:
            reminder_message = f"Start: {block.label}" if block.kind == "task" else "Break time"
            _schedule_reminder(reminder_message, block.start, event_uid)

    if blocks and blocks[-1].end > now:
        _schedule_reminder("All done for the day", blocks[-1].end, None)

    task_count = sum(1 for b in blocks if b.kind == "task")
    summary = f"Scheduled {task_count} task block(s) with breaks for {date_str}, added {created} calendar event(s)."
    if unscheduled:
        summary += f" Couldn't fit: {', '.join(unscheduled)}."
    summary += _recent_reflections(date_str)
    return summary


def get_tools():
    return [add_planning_task, generate_schedule_blocks]

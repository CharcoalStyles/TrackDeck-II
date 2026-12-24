"""
routes/admin.py
---------------
What the dashboard's Admin page shows: run a scheduled job now, the device's
last telemetry, recent device errors and the writer log.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Annotated, Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

import auth
from jobs.bedtime import send_bedtime_reminder
from jobs.calendar_sync import sync_event_alarms
from jobs.captures_due import nudge_due_captures
from jobs.checkin import trigger_test_checkin
from jobs.evening import send_evening_message
from jobs.mail_ingest import check_mail
from jobs.morning import send_morning_message
from jobs.reminders import create_test_reminder
from jobs.reviews import send_monthly_review, send_weekly_review
from utils import device_errors_store, device_state, writer_log
from utils.mailer import send_email
from utils.notify import send_gotify

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", dependencies=[Depends(auth.require_session_or_token)])


async def _test_email() -> None:
    await asyncio.to_thread(send_email, "Test email", "This is a test email from the dashboard.")


async def _test_push() -> None:
    await asyncio.to_thread(send_gotify, "Test notification", "This is a test from the dashboard.", 5)


@dataclass(frozen=True)
class Job:
    title: str
    description: str
    run: Callable[[], Awaitable[object]]


# Each entry runs the real thing: real pushes, real files.
JOBS: dict[str, Job] = {
    "morning": Job("Morning message", "Writes and sends the day-ahead message.", send_morning_message),
    "evening": Job(
        "Evening message", "Sends the evening message and runs the nightly clean-up.", send_evening_message
    ),
    "weekly-review": Job("Weekly review", "Writes this week's review and sends it.", send_weekly_review),
    "monthly-review": Job("Monthly review", "Writes the monthly review and sends it.", send_monthly_review),
    "bedtime": Job("Bedtime nudge", "Sends the bedtime push.", send_bedtime_reminder),
    "due-captures": Job("Due captures", "Sends the push for captures due today, if any.", nudge_due_captures),
    "calendar-sync": Job("Calendar sync", "Checks the calendar and sets the alarms for what is on it.", sync_event_alarms),
    "mail": Job("Check email", "Reads new mail in every mailbox and looks for events in it.", check_mail),
    "checkin": Job("Check-in", "Fires a check-in prompt now, outside the day's count.", trigger_test_checkin),
    "test-reminder": Job(
        "Test reminder", "Sets a reminder 10 minutes from now, so the device has time to sync it.",
        lambda: create_test_reminder(600),
    ),
    "test-push": Job("Test push", "Sends one Gotify push.", _test_push),
    "test-email": Job("Test email", "Sends one email to the recipient in Settings.", _test_email),
}


class JobInfo(BaseModel):
    id: str
    title: str
    description: str


class JobRunResponse(BaseModel):
    status: str


class DeviceState(BaseModel):
    battery_mv: int | None
    wake_reason: str | None
    firmware_version: str | None
    rssi_dbm: int | None
    time_awake_ms: int | None
    reset_reason: str | None
    last_synced_at: int


class DeviceError(BaseModel):
    id: str
    error_type: str
    message: str | None
    firmware_version: str | None
    reset_reason: str | None
    wake_reason: str | None
    battery_mv: int | None
    battery_pct: int | None
    rssi_dbm: int | None
    free_internal_heap_bytes: int | None
    # False when the push was held back by the per-type cooldown.
    alerted: bool
    created_at: int


class WriterLogEntry(BaseModel):
    thread_id: str | None
    ts: int
    kind: str
    mode: str | None
    route: str
    reason: str
    tools: list[str]
    model: str | None
    draft: str | None
    final: str | None
    latency_ms: float | None
    error: str | None


@router.get("/jobs", response_model=list[JobInfo])
async def list_jobs():
    return [{"id": id_, "title": j.title, "description": j.description} for id_, j in JOBS.items()]


@router.post("/jobs/{job_id}", response_model=JobRunResponse)
async def run_job(job_id: str):
    """Run one job now and wait for it. The scheduled messages report their
    own failures by push (jobs/*.py), so "done" means the job ran, not that
    every delivery succeeded."""
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job")
    try:
        await job.run()
    except Exception as e:
        logger.exception("Admin run of %s failed", job_id)
        raise HTTPException(status_code=502, detail=f"{job.title} failed: {e}")
    return {"status": "done"}


@router.get("/device", response_model=DeviceState | None)
async def get_device_state():
    """Telemetry from the device's last sync; null before the first one."""
    return await asyncio.to_thread(device_state.get_state)


@router.get("/device-errors", response_model=list[DeviceError])
async def list_device_errors(limit: Annotated[int, Query(ge=1, le=200)] = 50):
    """Newest first, including repeats whose push was held back."""
    return await asyncio.to_thread(device_errors_store.list_recent, limit)


@router.get("/writer-log", response_model=list[WriterLogEntry])
async def get_writer_log(limit: Annotated[int, Query(ge=1, le=200)] = 30):
    """Newest first: who wrote each reply (agent/writer.py) and why."""
    return await asyncio.to_thread(writer_log.get_writer_log, None, limit)

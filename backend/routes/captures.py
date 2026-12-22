"""
routes/captures.py
--------------------
Dashboard access to the Daily Notes capture list: read the last few days,
add a capture by hand, edit its text or tick it off, and convert it into a
reminder, a calendar event or a planning task. Every change is logged to the
event log (kinds "capture", "edit", "convert") with the interaction that first
created the capture, so a review can trace a conversion back to what was said.
"""
from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

import auth
from agent.settings import settings
from agent.tools.jot import save_capture
from agent.tools.planning import save_planning_tasks
from utils import daily_notes, event_log

router = APIRouter()
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Capture(BaseModel):
    id: str
    time: str
    text: str
    done: bool
    # The day it is due ("YYYY-MM-DD"), if any.
    due: Optional[str] = None
    # Where it came from (voice, text, device, dashboard) and how it got
    # saved ("tool": the model chose jot_note; "fallback": a one-shot turn
    # where no tool was chosen, so the app saved it). None for captures typed
    # straight into the vault or written before event logging.
    source: Optional[str] = None
    via: Optional[str] = None


class CaptureDay(BaseModel):
    date: str
    captures: list[Capture]


class CapturesResponse(BaseModel):
    days: list[CaptureDay]
    unticked: int


class CaptureCreate(BaseModel):
    text: str
    # "YYYY-MM-DD"; left out, it is read from the text ("by Friday").
    due: Optional[str] = None


class CaptureEdit(BaseModel):
    text: Optional[str] = None
    done: Optional[bool] = None
    # "YYYY-MM-DD", or "" to clear it.
    due: Optional[str] = None


class CaptureConvert(BaseModel):
    to: Literal["reminder", "event", "task"]
    # Local date/time for a reminder or event ("2026-10-23 15:00"); local
    # date ("2026-10-23") for a task, defaulting to the capture's own day.
    when: Optional[str] = None
    minutes: Optional[int] = None


def _check_date(date_str: str) -> str:
    try:
        if _DATE_RE.match(date_str) and date.fromisoformat(date_str):
            return date_str
    except ValueError:
        pass
    raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")


def _today() -> datetime:
    return datetime.now(settings.zoneinfo())


def _provenance(first: datetime, last: datetime) -> dict[str, dict]:
    """capture_id -> {source, via} from the event log's capture events."""
    found = event_log.events_between(first, last + timedelta(days=1), kind="capture")
    return {e["capture_id"]: {"source": e.get("source"), "via": e.get("via")} for e in found if e.get("capture_id")}


@router.get("/captures", response_model=CapturesResponse)
async def list_captures(
    _: Annotated[None, Depends(auth.require_session_or_token)],
    days: Annotated[int, Query(ge=1, le=60)] = 7,
):
    """Captures for today and the previous days-1 days, newest day first;
    days without captures are left out (today is always present). Older days
    that still hold unticked captures are appended too: those roll forward
    until done."""
    now = _today()
    today = now.date()
    first = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    origins = await asyncio.to_thread(_provenance, first, now)
    out, unticked = [], 0
    for offset in range(days):
        date_str = (today - timedelta(days=offset)).isoformat()
        captures = await asyncio.to_thread(daily_notes.read_captures, date_str)
        captures = [{**c, **origins.get(c["id"], {})} for c in captures]
        unticked += sum(1 for c in captures if not c["done"])
        if captures or offset == 0:
            out.append({"date": date_str, "captures": captures})
    cutoff = (today - timedelta(days=days - 1)).isoformat()
    older = {}
    for c in await asyncio.to_thread(daily_notes.open_captures, today.isoformat()):
        if c["date"] < cutoff:
            older.setdefault(c["date"], []).append(c)
    for date_str in sorted(older, reverse=True):
        captures = [{k: v for k, v in c.items() if k != "date"} for c in older[date_str]]
        captures = [{**c, **origins.get(c["id"], {})} for c in captures]
        unticked += len(captures)
        out.append({"date": date_str, "captures": captures})
    return {"days": out, "unticked": unticked}


@router.post("/captures", response_model=Capture)
async def add_capture(body: CaptureCreate, _: Annotated[None, Depends(auth.require_session_or_token)]):
    if not body.text.strip():
        raise HTTPException(status_code=422, detail="text cannot be empty")
    if body.due:
        _check_date(body.due)
    capture = await asyncio.to_thread(save_capture, body.text, "dashboard", "form", body.due)
    return {**capture, "source": "dashboard", "via": "form"}


@router.patch("/captures/{date_str}/{capture_id}", response_model=Capture)
async def edit_capture(
    date_str: str,
    capture_id: str,
    body: CaptureEdit,
    _: Annotated[None, Depends(auth.require_session_or_token)],
):
    _check_date(date_str)
    if body.due:
        _check_date(body.due)
    before = next((c for c in daily_notes.read_captures(date_str) if c["id"] == capture_id), None)
    try:
        updated = await asyncio.to_thread(
            daily_notes.update_capture, date_str, capture_id, text=body.text, done=body.done, due=body.due
        )
    except ValueError:
        raise HTTPException(status_code=422, detail="text cannot be empty")
    if updated is None or before is None:
        raise HTTPException(status_code=404, detail="capture not found")
    changed = [f for f in ("text", "done", "due") if updated[f] != before[f]]
    if changed:
        event_log.log_event(
            "edit", artifact_type="capture", action="update", capture_id=capture_id, date=date_str,
            fields=changed, before={f: before[f] for f in changed},
            after={f: updated[f] for f in changed}, source="dashboard",
            origin_interaction_id=event_log.origin_of("capture", capture_id),
        )
    return updated


@router.delete("/captures/{date_str}/{capture_id}")
async def delete_capture(
    date_str: str,
    capture_id: str,
    _: Annotated[None, Depends(auth.require_session_or_token)],
):
    _check_date(date_str)
    removed = await asyncio.to_thread(daily_notes.delete_capture, date_str, capture_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="capture not found")
    event_log.log_event(
        "edit", artifact_type="capture", action="delete", capture_id=capture_id, date=date_str,
        fields=["text", "done", "due"],
        before={f: removed[f] for f in ("text", "done", "due")}, after=None,
        source="dashboard", origin_interaction_id=event_log.origin_of("capture", capture_id),
    )
    return {"deleted": capture_id}


@router.post("/captures/{date_str}/{capture_id}/convert", response_model=Capture)
async def convert_capture(
    date_str: str,
    capture_id: str,
    body: CaptureConvert,
    _: Annotated[None, Depends(auth.require_session_or_token)],
):
    """Turn a capture into a reminder, a calendar event or a planning task,
    then tick it off. Nothing is created if the time is rejected."""
    _check_date(date_str)
    capture = next((c for c in daily_notes.read_captures(date_str) if c["id"] == capture_id), None)
    if capture is None:
        raise HTTPException(status_code=404, detail="capture not found")
    text = capture["text"]
    when = (body.when or "").strip()

    if body.to == "task":
        task_date = when or date_str
        _check_date(task_date)
        await asyncio.to_thread(save_planning_tasks, task_date, [(text, body.minutes or 30)])
    else:
        if not when:
            raise HTTPException(status_code=422, detail="a date and time are required")
        if body.to == "reminder":
            from agent.tools.alerts import _create_reminder

            result = await asyncio.to_thread(_create_reminder, text, when)
            ok = result.startswith("Got it")
        else:
            from agent.tools.calendar import add_calendar_event

            result = await asyncio.to_thread(add_calendar_event.func, title=text, start=when)
            ok = result.startswith("Event added successfully")
        if not ok:
            raise HTTPException(status_code=400, detail=result)

    updated = await asyncio.to_thread(daily_notes.update_capture, date_str, capture_id, done=True)
    event_log.log_event(
        "convert", artifact_type="capture", capture_id=capture_id, date=date_str, to=body.to,
        when=when or None, minutes=body.minutes, source="dashboard",
        origin_interaction_id=event_log.origin_of("capture", capture_id),
    )
    return updated or {**capture, "done": True}

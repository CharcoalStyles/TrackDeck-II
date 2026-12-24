"""
routes/upcoming.py
------------------
The Upcoming page: the events ahead, the type each is taken to be, and when
its alarms ring. Choices are kept per event UID (utils/alarms_store.py), never
written to the calendar, so they cover a whole repeating series and survive
the event being edited elsewhere. A repeating event is listed once, at its
next occurrence.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, field_validator

import auth
from agent.settings import settings
from jobs.calendar_sync import plan_alerts, sync_event_alarms
from utils import alarms_store
from utils.caldav_client import event_bounds, get_events_in_range
from utils.event_types import LABELS, clean_alerts
from utils.mail_parse import UID_PREFIX

router = APIRouter(dependencies=[Depends(auth.require_session_or_token)])


class EventType(BaseModel):
    id: str
    label: str
    default_alerts: list[int]  # minutes before the start


class UpcomingEvent(BaseModel):
    uid: str
    title: str
    start: int  # epoch seconds; local midnight for an all-day event
    end: int
    all_day: bool
    location: str
    repeats: bool
    from_email: bool
    type: str
    type_guessed: bool
    alerts: list[int]  # minutes before the start; not used for an all-day event
    custom_alerts: bool
    muted: bool


class AlertChoice(BaseModel):
    """Everything chosen for the event; a null goes back to the default."""

    type: Optional[str] = None
    alerts: Optional[list[int]] = None
    muted: bool = False

    @field_validator("type")
    @classmethod
    def _known_type(cls, value):
        if value is not None and value not in LABELS:
            raise ValueError("unknown event type")
        return value

    @field_validator("alerts")
    @classmethod
    def _valid_alerts(cls, value):
        return clean_alerts(value) if value is not None else None


class AlertChoiceSaved(BaseModel):
    status: str


def _upcoming(days: int) -> list[dict]:
    now = datetime.now(timezone.utc)
    result = get_events_in_range(
        now.strftime("%Y%m%dT%H%M%SZ"), (now + timedelta(days=days)).strftime("%Y%m%dT%H%M%SZ")
    )
    if not result.get("success"):
        raise RuntimeError("no answer")
    overrides = alarms_store.get_overrides()
    rows: dict[str, dict] = {}
    for event in sorted(result["events"], key=lambda e: event_bounds(e)[0]):
        uid = event.get("uid")
        if not uid or event.get("generated") or uid in rows:
            continue
        start, end = event_bounds(event)
        plan = plan_alerts(event, overrides)
        rows[uid] = {
            "uid": uid,
            "title": event.get("summary") or "(untitled)",
            "start": int(start.timestamp()),
            "end": int(end.timestamp()),
            "all_day": bool(event.get("all_day")),
            "location": event.get("location") or "",
            "repeats": bool(event.get("rrule")),
            "from_email": uid.startswith(UID_PREFIX),
            "type": plan.type,
            "type_guessed": plan.type_guessed,
            "alerts": plan.alerts,
            "custom_alerts": plan.custom,
            "muted": plan.muted,
        }
    return list(rows.values())


@router.get("/upcoming", response_model=list[UpcomingEvent])
async def list_upcoming(days: Annotated[int, Query(ge=1, le=366)] = 90):
    try:
        return await asyncio.to_thread(_upcoming, days)
    except Exception:
        raise HTTPException(status_code=502, detail="The calendar did not answer.")


@router.get("/upcoming/types", response_model=list[EventType])
async def list_event_types():
    return [
        {"id": id_, "label": label, "default_alerts": settings.default_event_alerts[id_]}
        for id_, label in LABELS.items()
    ]


# :path because an event made elsewhere can have a slash in its UID.
@router.put("/upcoming/{uid:path}", response_model=AlertChoiceSaved)
async def choose_alerts(uid: str, choice: AlertChoice):
    await asyncio.to_thread(alarms_store.set_override, uid, choice.type, choice.alerts, choice.muted)
    await sync_event_alarms()
    return {"status": "saved"}

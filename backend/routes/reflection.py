"""
routes/reflection.py
----------------------
Backend for the dashboard's evening reflection page — a normal
authenticated SPA route (unlike static/checkin.html's zero-session
magic-link design), part of the Day planning page. Reads and writes
the same day plans (utils/plans_store.py) as agent/tools/planning.py's tools.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import auth
from utils import plans_store
from utils.planning import reflection_is_filled

router = APIRouter()


def _title(date: str) -> str:
    return f"Planning — {date}"


class ReflectionResponse(BaseModel):
    date: str
    session: str
    title: str
    schedule: str | None
    energy_rating: str | None
    what_worked_well: str | None
    what_had_friction: str | None
    adjustments: str | None


class ReflectionUpdate(BaseModel):
    date: str
    session: str = "planning"
    energy_rating: str | None = None
    what_worked_well: str | None = None
    what_had_friction: str | None = None
    adjustments: str | None = None


class ReflectionHistoryItem(BaseModel):
    date: str
    title: str
    has_reflection: bool


@router.get("/reflection/history", response_model=list[ReflectionHistoryItem])
async def list_reflection_history(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Every day that has a plan, most recent first — backs the
    dashboard's reflection-history list, since /reflection itself only
    ever addresses one exact date."""
    return [
        {"date": plan["date"], "title": _title(plan["date"]), "has_reflection": reflection_is_filled(plan)}
        for plan in plans_store.list_plans()
    ]


@router.get("/reflection", response_model=ReflectionResponse)
async def get_reflection(
    date: str,
    _: Annotated[None, Depends(auth.require_session_or_token)],
    session: str = "planning",
):
    plan = plans_store.get_plan(date)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"No plan found for {date}.")
    return {**plan, "session": session, "title": _title(date)}


@router.post("/reflection", response_model=ReflectionResponse)
async def save_reflection(
    update: ReflectionUpdate, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    plans_store.save_reflection(update.date, update.model_dump())
    return {**plans_store.get_plan(update.date), "session": update.session, "title": _title(update.date)}

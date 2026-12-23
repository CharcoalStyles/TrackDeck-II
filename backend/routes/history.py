"""
routes/history.py
------------------
The dashboard's read-only History page: past days (captures, check-in answers,
day plan and reflection, evening message) and the weekly and monthly reviews.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

import auth
from agent.settings import settings
from utils import history, reviews

router = APIRouter()


class HistoryCapture(BaseModel):
    id: str
    time: str
    text: str
    done: bool
    due: Optional[str] = None


class HistoryCheckin(BaseModel):
    time: str
    prompt: str
    answer: str


class HistoryTask(BaseModel):
    task: str
    minutes: int
    after: Optional[str] = None


class HistoryReflection(BaseModel):
    label: str
    text: str


class HistoryPlan(BaseModel):
    tasks: list[HistoryTask]
    schedule: Optional[str] = None
    reflection: list[HistoryReflection]


class HistoryDay(BaseModel):
    date: str
    captures: list[HistoryCapture]
    checkins: list[HistoryCheckin]
    plan: Optional[HistoryPlan] = None
    evening: Optional[str] = None


class HistoryDaysResponse(BaseModel):
    days: list[HistoryDay]
    has_more: bool


class Review(BaseModel):
    period: str
    title: str
    body: str


@router.get("/history/days", response_model=HistoryDaysResponse)
async def history_days(
    _: Annotated[None, Depends(auth.require_session_or_token)],
    before: Optional[date] = None,
    limit: Annotated[int, Query(ge=1, le=60)] = 14,
):
    """Days with anything recorded, newest first, starting from today or from
    the day before `before` (pass the last day shown to get the next page)."""
    if before is None:
        before = datetime.now(settings.zoneinfo()).date() + timedelta(days=1)
    days, has_more = await asyncio.to_thread(history.days, before, limit)
    return {"days": days, "has_more": has_more}


@router.get("/history/reviews", response_model=list[Review])
async def history_reviews(
    _: Annotated[None, Depends(auth.require_session_or_token)], kind: Literal["weekly", "monthly"]
):
    """Every weekly or monthly review, newest first."""
    return await asyncio.to_thread(reviews.list_reviews, kind)

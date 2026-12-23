"""
utils/history.py
-----------------
Looking back: everything kept about past days, gathered from the captures,
check-ins, plans and reviews tables for the dashboard's History page.
"""
from __future__ import annotations

from datetime import date, datetime

from agent.settings import settings
from utils import captures_store, checkins_store, day_context, plans_store, reviews
from utils.planning import REFLECTION_FIELDS


def _dates() -> set[str]:
    tz = settings.zoneinfo()
    return (
        captures_store.dates()
        | {plan["date"] for plan in plans_store.list_plans()}
        | {review["period"] for review in reviews.list_reviews("daily")}
        | {f"{datetime.fromtimestamp(c['fired_at'], tz):%Y-%m-%d}" for c in checkins_store.list_answered()}
    )


def _plan(date_str: str) -> dict | None:
    plan = plans_store.get_plan(date_str)
    if plan is None:
        return None
    return {
        "tasks": plans_store.list_tasks(date_str),
        "schedule": plan["schedule"],
        "reflection": [{"label": label, "text": plan[key]} for key, label in REFLECTION_FIELDS if plan[key]],
    }


def days(before: date, limit: int) -> tuple[list[dict], bool]:
    """The `limit` most recent days earlier than `before` with anything
    recorded, newest first, and whether there are older ones."""
    found = sorted((d for d in _dates() if d < before.isoformat()), reverse=True)
    out = [
        {
            "date": d,
            "captures": captures_store.read_captures(d),
            "checkins": day_context.checkin_answers(date.fromisoformat(d)),
            "plan": _plan(d),
            "evening": reviews.read_review_body("daily", d),
        }
        for d in found[:limit]
    ]
    return out, len(found) > limit

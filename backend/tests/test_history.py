import asyncio
from datetime import date, datetime, timezone

import pytest
from freezegun import freeze_time

from agent.settings import settings
from routes import history
from utils import captures_store, checkins_store, plans_store, reviews


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for store in (captures_store, checkins_store, plans_store, reviews):
        store.init_db()
    monkeypatch.setattr(settings, "timezone", "UTC")


def _days(**kwargs):
    with freeze_time("2026-10-22 12:00:00"):
        return asyncio.run(history.history_days(None, **{"limit": 14, **kwargs}))


def test_a_day_gathers_everything_recorded_on_it():
    captures_store.append_capture(datetime(2026, 10, 22, 9, 5), "buy oat milk")
    fired = int(datetime(2026, 10, 22, 10, tzinfo=timezone.utc).timestamp())
    checkins_store.create_checkin("c1", "low", "What went well?", fired)
    checkins_store.mark_fired("c1", fired)
    checkins_store.mark_resolved("c1", "answered", fired, "Finished the draft")
    plans_store.add_tasks("2026-10-22", [("Dishes", 20, None)])
    plans_store.save_reflection("2026-10-22", {"energy_rating": "7"})
    reviews.write_review("daily", "2026-10-22", "t", "Bedtime tonight: 21:20.")

    out = _days()
    history.HistoryDaysResponse.model_validate(out)
    (day,) = out["days"]
    assert day["captures"][0]["text"] == "buy oat milk"
    assert day["checkins"] == [{"time": "10:00", "prompt": "What went well?", "answer": "Finished the draft"}]
    assert day["plan"]["tasks"][0]["task"] == "Dishes"
    assert day["plan"]["reflection"] == [{"label": "Energy & Mood (1-10)", "text": "7"}]
    assert day["evening"] == "Bedtime tonight: 21:20."


def test_days_are_newest_first_paged_and_leave_out_the_future():
    for day in ("2026-10-20", "2026-10-22", "2026-10-25"):
        plans_store.add_tasks(day, [("Dishes", 20, None)])
    captures_store.append_capture(datetime(2026, 9, 1, 9), "older")
    first = _days(limit=2)
    assert [d["date"] for d in first["days"]] == ["2026-10-22", "2026-10-20"] and first["has_more"]
    rest = _days(limit=2, before=date(2026, 10, 20))
    assert [d["date"] for d in rest["days"]] == ["2026-09-01"] and not rest["has_more"]
    assert rest["days"][0]["plan"] is None


def test_reviews_are_listed_by_kind_newest_first():
    reviews.write_review("weekly", "2026-W42", "Week 42", "Quiet.")
    reviews.write_review("weekly", "2026-W43", "Week 43", "Busy.")
    reviews.write_review("monthly", "2026-10", "October", "Mixed.")
    out = asyncio.run(history.history_reviews(None, "weekly"))
    assert [r["period"] for r in out] == ["2026-W43", "2026-W42"]
    assert asyncio.run(history.history_reviews(None, "monthly"))[0]["body"] == "Mixed."

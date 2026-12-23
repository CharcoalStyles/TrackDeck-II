import asyncio
import time
import sqlite3
from datetime import datetime, timezone

import pytest

from agent.settings import settings
from jobs import checkin as checkin_jobs
from utils import checkins_store, day_context, db


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "timezone", "UTC")
    checkins_store.init_db()
    return tmp_path


def _fired_checkin(checkin_id="c1", prompt="What went well today?"):
    checkins_store.create_checkin(checkin_id, "low", prompt, int(time.time()))
    checkins_store.mark_fired(checkin_id, int(time.time()))


def test_answers_are_filed_under_the_local_day(env, monkeypatch):
    monkeypatch.setattr(settings, "timezone", "Australia/Sydney")
    fired = int(datetime(2026, 10, 21, 22, 41, tzinfo=timezone.utc).timestamp())  # 09:41 on the 22nd
    checkins_store.create_checkin("a1", "low", "Name a win?", fired)
    checkins_store.mark_fired("a1", fired)
    checkins_store.mark_resolved("a1", "answered", fired + 60, "Fixed the bug")
    day = datetime(2026, 10, 22).date()
    assert day_context.checkin_answers(day) == [{"time": "09:41", "prompt": "Name a win?", "answer": "Fixed the bug"}]
    assert day_context.checkin_answers(day.replace(day=21)) == []


def test_a_database_from_before_answers_were_kept_gains_the_column(env):
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("ALTER TABLE checkins DROP COLUMN answer")
    checkins_store.init_db()
    checkins_store.init_db()  # and starting again changes nothing
    _fired_checkin()
    checkins_store.mark_resolved("c1", "answered", int(time.time()), "yes")
    assert checkins_store.get_checkin("c1")["answer"] == "yes"


def test_answer_checkin_keeps_the_answer(env, monkeypatch):
    async def no_schedule(*a, **k):
        return None

    monkeypatch.setattr(checkin_jobs, "_schedule_next", no_schedule)
    _fired_checkin()
    assert asyncio.run(checkin_jobs.answer_checkin("c1", "The walk was good\n\nand lunch ")) is True
    assert asyncio.run(checkin_jobs.answer_checkin("c1", "again")) is False  # already resolved
    (entry,) = day_context.checkin_answers(datetime.now(timezone.utc).date())
    assert entry["prompt"] == "What went well today?" and entry["answer"] == "The walk was good\n\nand lunch"


def test_skip_is_recorded_as_no_answer(env, monkeypatch):
    async def no_schedule(*a, **k):
        return None

    monkeypatch.setattr(checkin_jobs, "_schedule_next", no_schedule)
    _fired_checkin("c2")
    asyncio.run(checkin_jobs.resolve_checkin("c2", outcome="skipped"))
    assert checkins_store.get_checkin("c2")["status"] == "skipped"
    assert day_context.checkin_answers(datetime.now(timezone.utc).date()) == []


def test_unfired_checkin_cannot_be_answered(env):
    checkins_store.create_checkin("c3", "low", "p", int(time.time()))
    assert asyncio.run(checkin_jobs.answer_checkin("c3", "hi")) is False

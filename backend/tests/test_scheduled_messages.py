import asyncio
import json
from datetime import date, datetime

import pytest
from freezegun import freeze_time

from agent import scheduler
from agent.settings import settings
from jobs import common, evening, morning
from jobs import reviews as review_jobs
from utils import captures_store, checkins_store, day_context, event_log, mail_store, morning_context, reviews


@pytest.fixture
def env(monkeypatch, tmp_path):
    for store in (captures_store, checkins_store, mail_store, reviews):
        store.init_db()
    monkeypatch.setenv("EVENT_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(settings, "timezone", "UTC")
    monkeypatch.setattr(settings, "weather_enabled", True)
    monkeypatch.setattr(settings, "daily_commentary", False)
    monkeypatch.setattr(settings, "bedtime", "21:20")
    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "email_to", "")
    monkeypatch.setattr(settings, "monthly_review_timing", "last_evening")
    # No network, and a fresh snapshot for every test.
    monkeypatch.setattr(morning_context, "render_weather_extras", lambda day: "")
    morning_context._cache.clear()
    return tmp_path


DAY = date(2026, 10, 22)  # a Thursday


def _at(hour, minute=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=settings.zoneinfo())


def _checkin(checkin_id, when, status, prompt, answer=None):
    fired = int(when.timestamp())
    checkins_store.create_checkin(checkin_id, "low", prompt, fired)
    checkins_store.mark_fired(checkin_id, fired)
    checkins_store.mark_resolved(checkin_id, status, fired + 60, answer)


def _stub_context(monkeypatch):
    monkeypatch.setattr(day_context, "render_calendar", lambda a, b, **kw: f"CAL {a}..{b}")
    monkeypatch.setattr(day_context, "render_plan_window", lambda d: "")
    monkeypatch.setattr(day_context, "render_reminders", lambda a, b: f"REM {a}..{b}")
    monkeypatch.setattr(day_context, "render_forecast", lambda a, b: f"FC {a}..{b}")


# ---- utils/reviews ---------------------------------------------------------


def test_period_keys():
    assert reviews.period_key("daily", DAY) == "2026-10-22"
    assert reviews.period_key("weekly", DAY) == "2026-W43"
    assert reviews.period_key("monthly", DAY) == "2026-10"
    # ISO year differs from the calendar year at the boundary.
    assert reviews.period_key("weekly", date(2027, 1, 1)) == "2026-W53"
    with pytest.raises(ValueError):
        reviews.period_key("yearly", DAY)


def test_review_round_trip_and_overwrite(env):
    reviews.write_review("weekly", "2026-W43", "Weekly review", "First draft.")
    assert reviews.read_review_body("weekly", "2026-W43") == "First draft."
    reviews.write_review("weekly", "2026-W43", "Weekly review", "Second draft.")
    assert reviews.read_review_body("weekly", "2026-W43") == "Second draft."
    assert reviews.read_review_body("weekly", "2026-W44") is None


# ---- utils/day_context -----------------------------------------------------


def test_render_day_combines_captures_checkins_and_interactions(env):
    captures_store.append_capture(_at(9, 5), "buy oat milk")
    captures_store.append_capture(_at(11, 0), "call the dentist")
    _checkin("c1", _at(10), "answered", "What went well?", "Finished the draft")
    _checkin("c2", _at(15), "skipped", "How is your energy?")
    with freeze_time("2026-10-22 12:30:00"):
        event_log.log_event(
            "interaction",
            user_text="what is on tomorrow",
            tools=[{"name": "get_calendar_events"}],
            reply="Nothing much.",
        )
        event_log.log_event("interaction", user_text="call the dentist", fallback_capture=True)

    text = day_context.render_day(DAY)
    assert "- [ ] 09:05 buy oat milk" in text
    assert "Finished the draft" in text
    assert "How is your energy?" not in text  # unanswered check-ins are left out
    assert "12:30 what is on tomorrow [tools: get_calendar_events]" in text
    assert "Nothing much." not in text  # replies are never part of the record
    # The fallback capture appears once, under Captures only.
    assert text.count("call the dentist") == 1


def test_render_day_empty_and_clipped(env):
    assert day_context.render_day(DAY) == ""
    captures_store.append_capture(_at(9), "x" * 500)
    assert len(day_context.render_day(DAY, max_chars=100)) <= 100


def test_render_days_skips_quiet_days_and_clips_total(env):
    captures_store.append_capture(_at(9), "monday thing", )
    captures_store.append_capture(_at(9, day=date(2026, 10, 24)), "saturday thing")
    text = day_context.render_days(date(2026, 10, 19), date(2026, 10, 25))
    assert "[Saturday 24 October 2026]" in text and "[Thursday 22 October 2026]" in text
    assert "Friday" not in text
    assert text.index("Thursday") < text.index("Saturday")
    assert len(day_context.render_days(date(2026, 10, 19), date(2026, 10, 25), total_chars=60)) <= 60


def test_open_captures_roll_forward_until_ticked(env):
    captures_store.append_capture(_at(9, day=date(2026, 10, 12)), "record the audio log")
    first = captures_store.append_capture(_at(9), "done already")
    captures_store.update_capture(DAY.isoformat(), first, done=True)
    assert day_context.render_open_captures(DAY).splitlines() == ["- Mon 12 Oct 09:00 record the audio log"]
    assert day_context.render_open_captures(date(2026, 10, 11)) == ""  # not before it existed


def test_leftover_captures_exclude_ticked(env):
    first = captures_store.append_capture(_at(9), "done already")
    captures_store.append_capture(_at(10), "still open")
    captures_store.update_capture(DAY.isoformat(), first, done=True)
    assert day_context.render_open_captures(DAY).splitlines() == ["- 10:00 still open"]


def test_render_reviews_reads_bodies_and_skips_missing(env):
    reviews.write_review("weekly", "2026-W42", "t", "Quiet week.")
    text = day_context.render_reviews("weekly", ["2026-W41", "2026-W42"])
    assert text == "[2026-W42]\nQuiet week."


def test_render_calendar_formats_local_sorted_events(env, monkeypatch):
    monkeypatch.setattr(settings, "timezone", "Australia/Canberra")
    seen = {}

    def fake_events(start, end):
        seen["range"] = (start, end)
        return {
            "success": True,
            "events": [
                {"uid": "b", "summary": "Later", "start": "20261022T080000Z", "end": "20261022T090000Z"},
                {"uid": "a", "summary": "Earlier", "start": "20261022T010000Z", "end": "20261022T020000Z"},
                {"uid": "c", "summary": "Bad", "start": "garbage"},
            ],
        }

    monkeypatch.setattr("utils.caldav_client.get_events_in_range", fake_events)
    lines = day_context.render_calendar(DAY, DAY).splitlines()
    # Canberra is UTC+11 in late October.
    assert lines == ["- Thu 22 Oct 12:00-13:00 Earlier", "- Thu 22 Oct 19:00-20:00 Later"]
    assert seen["range"] == ("20261021T130000Z", "20261022T130000Z")


def test_render_calendar_names_the_alarm_and_all_day_events(env, monkeypatch):
    from utils import alarms_store

    alarms_store.init_db()
    monkeypatch.setattr(settings, "timezone", "Australia/Canberra")
    start = int(_at(19).timestamp())
    alarms_store.replace_pending(
        [{"event_uid": "a", "event_start": start, "all_day": False, "due_at": start - s, "title": "Film", "location": ""}
         for s in (86400, 7200)], start)
    monkeypatch.setattr("utils.caldav_client.get_events_in_range", lambda s, e: {"success": True, "events": [
        {"uid": "a", "summary": "Film", "start": "20261022T080000Z", "end": "20261022T090000Z"},
        {"uid": "b", "summary": "Camp", "all_day": True, "start": "20261021", "end": "20261025"},
        {"uid": "c", "summary": "Bin day", "all_day": True, "start": "20261022", "end": "20261023"},
    ]})
    assert day_context.render_calendar(DAY, DAY).splitlines() == [
        "- Thu 22 Oct to Sat 24 Oct all day Camp",
        "- Thu 22 Oct all day Bin day",
        "- Thu 22 Oct 19:00-20:00 Film (alarm Wed 19:00)",
    ]


def test_render_calendar_degrades_to_empty(env, monkeypatch):
    def boom(start, end):
        raise RuntimeError("down")

    monkeypatch.setattr("utils.caldav_client.get_events_in_range", boom)
    assert day_context.render_calendar(DAY, DAY) == ""
    monkeypatch.setattr("utils.caldav_client.get_events_in_range", lambda s, e: {"success": False})
    assert day_context.render_calendar(DAY, DAY) == ""


def test_render_reminders_filters_by_range(env, monkeypatch):
    inside = _at(9).timestamp()
    outside = _at(9, day=date(2026, 10, 25)).timestamp()
    monkeypatch.setattr(
        "utils.reminders_store.list_pending",
        lambda: [{"due_at": inside, "message": "stretch"}, {"due_at": outside, "message": "later"}],
    )
    assert day_context.render_reminders(DAY, DAY) == "- Thu 22 Oct 09:00 stretch"


def test_render_forecast_and_weather_switch(env, monkeypatch):
    payload = json.dumps(
        [
            {
                "time": "2026-10-22",
                "temperature_2m_min": 8,
                "temperature_2m_max": 19,
                "precipitation_probability_min": 0,
                "precipitation_probability_max": 40,
            },
            {"time": "bad"},
        ]
    )

    class FakeTool:
        def invoke(self, args):
            assert args == {"start": "2026-10-22", "end": "2026-10-23"}
            return payload

    monkeypatch.setattr("agent.tools.weather.get_range_forecast", FakeTool())
    out = day_context.render_forecast(DAY, date(2026, 10, 23))
    assert out == "- Thursday 22 October: 8-19 C, rain chance up to 40%"
    monkeypatch.setattr(settings, "weather_enabled", False)
    assert day_context.render_forecast(DAY, date(2026, 10, 23)) == ""


# ---- prompt builders and compose functions ---------------------------------


def test_morning_prompt_carries_today_tomorrow_and_leftovers(env, monkeypatch):
    _stub_context(monkeypatch)
    captures_store.append_capture(_at(9, day=date(2026, 10, 21)), "renew the permit")
    prompt = morning.build_prompt(DAY)
    assert "Today is Thursday 22 October 2026" in prompt
    assert "CAL 2026-10-22..2026-10-22" in prompt and "CAL 2026-10-23..2026-10-23" in prompt
    assert "FC 2026-10-22..2026-10-23" in prompt
    assert "renew the permit" not in prompt  # the list is appended by code, not the writer


def test_morning_prompt_marks_empty_sections_none(env, monkeypatch):
    monkeypatch.setattr(day_context, "render_calendar", lambda a, b, **kw: "")
    monkeypatch.setattr(day_context, "render_reminders", lambda a, b: "")
    monkeypatch.setattr(day_context, "render_forecast", lambda a, b: "")
    prompt = morning.build_prompt(DAY)
    assert prompt.count(":\n(none)\n") == 4


def test_compose_morning_uses_writer(env, monkeypatch):
    _stub_context(monkeypatch)
    prompts = []
    monkeypatch.setattr(morning, "write", lambda p, **k: prompts.append(p) or "Good morning text")
    assert morning.compose_morning_message(DAY) == "Good morning text"
    assert "Thursday 22 October 2026" in prompts[0]


def test_morning_message_lists_every_open_capture(env, monkeypatch):
    _stub_context(monkeypatch)
    monkeypatch.setattr(morning, "write", lambda p, **k: "Good morning text")
    assert "Still open" not in morning.compose_morning_message(DAY)
    captures_store.append_capture(_at(9, day=date(2026, 10, 12)), "print the dice holder")
    captures_store.append_capture(_at(9, day=date(2026, 10, 21)), "renew the permit")
    morning_context._cache.clear()  # the snapshot is per day; start a fresh one
    text = morning.compose_morning_message(DAY)
    assert text.startswith("Good morning text\n\nStill open (unticked captures):\n")
    assert text.splitlines()[-2:] == ["- Mon 12 Oct 09:00 print the dice holder", "- Wed 21 Oct 09:00 renew the permit"]
    assert text.index("dice holder") < text.index("renew the permit")


def test_captures_line_counts_and_links(env, monkeypatch):
    assert evening.captures_line(DAY) == "No unticked captures."
    captures_store.append_capture(_at(9), "one")
    assert evening.captures_line(DAY) == "1 unticked capture."
    captures_store.append_capture(_at(10), "two")
    monkeypatch.setattr(settings, "public_base_url", "https://pa.example.com/")
    assert evening.captures_line(DAY) == "2 unticked captures. https://pa.example.com/"
    captures_store.append_capture(_at(9, day=date(2026, 10, 15)), "older")
    assert evening.captures_line(DAY).startswith("3 unticked captures (1 from earlier days).")


def test_due_captures_are_labelled_and_come_first(env):
    captures_store.append_capture(_at(9), "no deadline")
    captures_store.append_capture(_at(9), "nappies", "2026-10-25")
    captures_store.append_capture(_at(9), "rego", "2026-10-22")
    captures_store.append_capture(_at(9), "library books", "2026-10-20")
    assert day_context.render_open_captures(DAY).splitlines() == [
        "- 09:00 library books (overdue, was due Tue 20 Oct)",
        "- 09:00 rego (due today)",
        "- 09:00 nappies (by Sun 25 Oct)",
        "- 09:00 no deadline",
    ]


def test_evening_captures_line_names_what_is_due(env):
    captures_store.append_capture(_at(9), "nappies", "2026-10-25")
    captures_store.append_capture(_at(9), "rego", "2026-10-22")
    captures_store.append_capture(_at(9), "call mum", "2026-10-23")
    assert evening.captures_line(DAY).splitlines()[1:] == ["- rego (due today)", "- call mum (due tomorrow)"]


def test_evening_message_structure_and_order(env, monkeypatch):
    monkeypatch.setattr(day_context, "render_calendar", lambda a, b: "- Fri 23 Oct 09:00-10:00 Dentist")
    monkeypatch.setattr(day_context, "render_reminders", lambda a, b: "")
    _checkin("c1", _at(10), "answered", "What went well?", "Finished the draft")
    captures_store.append_capture(_at(9), "write report")

    def never(*a, **k):
        raise AssertionError("the evening message must not call a model")

    monkeypatch.setattr(common, "write", never)
    text, day = evening.compose_evening_message(DAY)
    assert day == DAY
    order = [
        text.index("Bedtime tonight: 21:20."),
        text.index("1 unticked capture."),
        text.index("Tomorrow:\n- Fri 23 Oct 09:00-10:00 Dentist"),
    ]
    assert order == sorted(order)
    assert "check-in" not in text.lower() and "Finished the draft" not in text


def test_weekly_prompt_covers_the_iso_week(env, monkeypatch):
    monkeypatch.setattr(day_context, "render_calendar", lambda a, b, **kw: f"CAL {a}..{b}")
    monkeypatch.setattr(day_context, "render_plan_window", lambda d: "")
    captures_store.append_capture(_at(9), "midweek thing")
    reviews.write_review("weekly", "2026-W42", "t", "Last week was calm.")
    key, prompt = review_jobs.build_weekly_prompt(date(2026, 10, 25))  # the Sunday
    assert key == "2026-W43"
    assert "CAL 2026-10-19..2026-10-25" in prompt
    assert "midweek thing" in prompt and "Last week was calm." in prompt


def test_monthly_prompt_first_morning_covers_previous_month(env, monkeypatch):
    monkeypatch.setattr(settings, "monthly_review_timing", "first_morning")
    reviews.write_review("weekly", "2026-W40", "t", "Early October summary.")
    reviews.write_review("daily", "2026-09-30", "t", "Last day commentary.")
    reviews.write_review("weekly", "2026-W43", "t", "Not in September.")
    key, prompt = review_jobs.build_monthly_prompt(date(2026, 10, 1))
    assert key == "2026-09"
    assert "September 2026" in prompt
    assert "Last day commentary." in prompt
    assert "Not in September." not in prompt


def test_monthly_prompt_last_evening_covers_this_month(env):
    reviews.write_review("weekly", "2026-W43", "t", "Late October summary.")
    reviews.write_review("daily", "2026-09-30", "t", "September commentary.")
    key, prompt = review_jobs.build_monthly_prompt(date(2026, 10, 31))
    assert key == "2026-10"
    assert "October 2026" in prompt
    assert "Late October summary." in prompt and "September commentary." not in prompt


def test_month_and_week_bounds(monkeypatch):
    monkeypatch.setattr(settings, "monthly_review_timing", "first_morning")
    assert review_jobs.review_month_bounds(date(2026, 1, 5)) == (date(2025, 12, 1), date(2025, 12, 31))
    monkeypatch.setattr(settings, "monthly_review_timing", "last_evening")
    assert review_jobs.review_month_bounds(date(2026, 2, 28)) == (date(2026, 2, 1), date(2026, 2, 28))
    assert review_jobs.review_month_bounds(date(2024, 2, 29)) == (date(2024, 2, 1), date(2024, 2, 29))
    assert review_jobs.week_bounds(date(2026, 10, 25)) == (date(2026, 10, 19), date(2026, 10, 25))


def test_compose_weekly_and_monthly_save_reviews(env, monkeypatch):
    monkeypatch.setattr(day_context, "render_calendar", lambda a, b, **kw: "")
    monkeypatch.setattr(review_jobs, "write", lambda p, **k: "Review text.")
    key, text = review_jobs.compose_weekly_review(date(2026, 10, 25))
    assert text == "Review text." and key == "2026-W43"
    assert reviews.read_review_body("weekly", "2026-W43") == "Review text."
    key, _ = review_jobs.compose_monthly_review(date(2026, 10, 31))
    assert key == "2026-10"
    monkeypatch.setattr(settings, "monthly_review_timing", "first_morning")
    key, _ = review_jobs.compose_monthly_review(date(2026, 11, 1))
    assert key == "2026-10"


def test_writer_empty_reply_raises(monkeypatch):
    class Resp:
        content = "   "

    class LLM:
        def invoke(self, prompt):
            return Resp()

    monkeypatch.setattr(common, "get_writer_llm", lambda temperature: LLM())
    with pytest.raises(RuntimeError):
        common.write("hi")


# ---- send functions --------------------------------------------------------


@pytest.fixture
def sent(monkeypatch):
    calls = {"gotify": [], "errors": [], "sweeps": 0}
    monkeypatch.setattr(common, "send_gotify", lambda *a, **k: calls["gotify"].append(a))
    monkeypatch.setattr(evening, "notify_error", lambda *a, **k: calls["errors"].append(a))

    async def fake_sweep():
        calls["sweeps"] += 1

    monkeypatch.setattr(evening, "sweep_threads", fake_sweep)
    return calls


def test_evening_sends_saves_commentary_only_when_enabled(env, monkeypatch, sent):
    _stub_context(monkeypatch)
    monkeypatch.setattr(evening, "compose_evening_message", lambda: ("Evening text", DAY))
    with freeze_time("2026-10-22 20:45:00"):
        asyncio.run(evening.send_evening_message())
        assert sent["gotify"] == [("Evening", "Evening text", evening.EVENING_PRIORITY)]
        assert reviews.read_review_body("daily", "2026-10-22") is None
        monkeypatch.setattr(settings, "daily_commentary", True)
        asyncio.run(evening.send_evening_message())
    assert reviews.read_review_body("daily", "2026-10-22") == "Evening text"
    assert sent["sweeps"] == 2 and not sent["errors"]


def test_daily_commentary_defaults_on():
    from agent.settings import Settings

    assert Settings.daily_commentary is True


def test_evening_failure_reports_error_but_still_sweeps(env, monkeypatch, sent):
    _stub_context(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("model down")

    monkeypatch.setattr(evening, "compose_evening_message", boom)
    asyncio.run(evening.send_evening_message())
    assert sent["gotify"] == [] and len(sent["errors"]) == 1
    assert sent["sweeps"] == 1


def test_sweep_starts_a_fresh_thread(env):
    from agent.runtime import app_state

    app_state.default_thread_id = "t1"
    asyncio.run(evening.sweep_threads())
    assert app_state.default_thread_id is None


def test_weekly_push_is_clipped(env, monkeypatch):
    sent = []
    emails = []
    monkeypatch.setattr(common, "send_gotify", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(common.mailer, "send_email", lambda *a: emails.append(a))
    monkeypatch.setattr(settings, "email_to", "me@example.com")
    for name in common.mailer._REQUIRED_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(day_context, "render_calendar", lambda a, b, **kw: "")
    monkeypatch.setattr(review_jobs, "write", lambda p, **k: "word " * 400)
    asyncio.run(review_jobs.send_weekly_review())
    assert sent[0][0] == "Weekly review" and len(sent[0][1]) <= review_jobs.PUSH_CHARS
    # Email carries the full text, not the clipped push.
    assert emails[0][0] == "Weekly review" and len(emails[0][1]) > review_jobs.PUSH_CHARS


def test_weekly_review_lists_next_week_even_in_the_shortened_push(env, monkeypatch):
    asked = []
    monkeypatch.setattr(
        day_context, "render_calendar", lambda a, b, **kw: asked.append((a, b)) or "- Tue 27 Oct 18:00 Gig (alarm 16:00)")
    monkeypatch.setattr(review_jobs, "write", lambda p, **k: "word " * 400)
    _, text = review_jobs.compose_weekly_review(date(2026, 10, 25))
    assert text.endswith("Next week:\n- Tue 27 Oct 18:00 Gig (alarm 16:00)")
    assert asked[-1] == (date(2026, 10, 26), date(2026, 11, 1))
    push = review_jobs._push_text(text)
    assert len(push) <= review_jobs.PUSH_CHARS and push.endswith("Gig (alarm 16:00)")


def test_morning_failure_notifies(env, monkeypatch):
    errors = []
    monkeypatch.setattr(morning, "notify_error", lambda *a, **k: errors.append(a))

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(morning, "compose_morning_message", boom)
    asyncio.run(morning.send_morning_message())
    assert len(errors) == 1


# ---- settings and triggers -------------------------------------------------


def test_settings_validators():
    assert settings_mod().is_valid_clock_time("18:00")
    assert not settings_mod().is_valid_clock_time("25:00")
    assert not settings_mod().is_valid_clock_time("nope")
    assert settings_mod().is_valid_monthly_review_timing("last_evening")
    assert settings_mod().is_valid_monthly_review_timing("first_morning")
    assert not settings_mod().is_valid_monthly_review_timing("3")


def settings_mod():
    import agent.settings as mod

    return mod


def test_apply_persisted_parses_new_fields(monkeypatch):
    for name in (
        "evening_time", "weekly_review_time", "monthly_review_timing", "monthly_review_evening_time",
        "monthly_review_morning_time", "daily_commentary", "weather_enabled", "email_to",
    ):
        monkeypatch.setattr(settings, name, getattr(settings, name))
    settings_mod().apply_persisted(
        {
            "evening_time": "21:10",
            "weekly_review_time": "17:30",
            "monthly_review_timing": "first_morning",
            "monthly_review_morning_time": "07:45",
            "email_to": "me@example.com",
            "daily_commentary": "1",
            "weather_enabled": "0",
        }
    )
    assert settings.evening_time == "21:10"
    assert settings.weekly_review_time == "17:30"
    assert settings.monthly_review_timing == "first_morning"
    assert settings.monthly_review_morning_time == "07:45"
    assert settings.email_to == "me@example.com"
    assert settings.daily_commentary is True
    assert settings.weather_enabled is False


def test_triggers_follow_settings(monkeypatch):
    monkeypatch.setattr(settings, "timezone", "UTC")
    monkeypatch.setattr(settings, "evening_time", "21:10")
    monkeypatch.setattr(settings, "weekly_review_time", "17:30")
    monkeypatch.setattr(settings, "monthly_review_timing", "first_morning")
    monkeypatch.setattr(settings, "monthly_review_morning_time", "07:45")
    monkeypatch.setattr(settings, "monthly_review_evening_time", "20:15")
    assert "hour='21'" in str(scheduler.evening_trigger()) and "minute='10'" in str(scheduler.evening_trigger())
    weekly = str(scheduler.weekly_trigger())
    assert "day_of_week='sun'" in weekly and "hour='17'" in weekly
    monthly = str(scheduler.monthly_trigger())
    assert "day='1'" in monthly and "hour='7'" in monthly and "minute='45'" in monthly
    monkeypatch.setattr(settings, "monthly_review_timing", "last_evening")
    monthly = str(scheduler.monthly_trigger())
    assert "day='last'" in monthly and "hour='20'" in monthly and "minute='15'" in monthly


def test_reschedule_time_jobs_only_touches_registered_jobs(monkeypatch):
    class FakeScheduler:
        def __init__(self):
            self.jobs = {"evening_message"}
            self.rescheduled = []

        def get_job(self, job_id):
            return object() if job_id in self.jobs else None

        def reschedule_job(self, job_id, trigger):
            self.rescheduled.append(job_id)

    fake = FakeScheduler()
    monkeypatch.setattr(scheduler, "scheduler", fake)
    scheduler.reschedule_time_jobs()
    scheduler.reschedule_time_jobs("evening_message", "weekly_review")
    assert fake.rescheduled == ["evening_message", "evening_message"]


# ---- delivery ---------------------------------------------------------------


def test_deliver_pushes_and_emails_when_recipient_set(monkeypatch):
    pushed, mailed = [], []
    monkeypatch.setattr(common, "send_gotify", lambda *a, **k: pushed.append(a))
    monkeypatch.setattr(common.mailer, "send_email", lambda *a: mailed.append(a))
    for name in common.mailer._REQUIRED_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(settings, "email_to", "")
    common.deliver("T", "body", 3)
    assert pushed == [("T", "body", 3)] and mailed == []
    monkeypatch.setattr(settings, "email_to", "me@example.com")
    common.deliver("T", "body", 3, push_text="short")
    assert pushed[-1] == ("T", "short", 3) and mailed == [("T", "body")]


def test_deliver_reports_email_misconfiguration_and_failure(monkeypatch):
    pushed = []
    monkeypatch.setattr(common, "send_gotify", lambda *a, **k: pushed.append(a))
    monkeypatch.setattr(settings, "email_to", "me@example.com")
    for name in common.mailer._REQUIRED_ENV:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match="SMTP_HOST"):
        common.deliver("T", "body", 3)
    assert pushed  # the push still went out

    for name in common.mailer._REQUIRED_ENV:
        monkeypatch.setenv(name, "x")

    def smtp_down(*a):
        raise OSError("connection refused")

    monkeypatch.setattr(common.mailer, "send_email", smtp_down)
    with pytest.raises(RuntimeError, match="connection refused"):
        common.deliver("T", "body", 3)

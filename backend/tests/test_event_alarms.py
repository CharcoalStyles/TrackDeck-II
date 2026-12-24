"""Calendar events -> alarms -> the device payload and the pushes."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import main
from agent.settings import settings
from jobs import alarms, calendar_sync, device_sync
from routes import upcoming
from utils import alarms_store, checkins_store, device_state, event_types, reminders_store, alert_sounds_store
from utils import settings_store

AUTH = {"auth": "test-token"}


class FakeScheduler:
    """Records the jobs instead of running them."""

    def __init__(self):
        self.jobs = {}

    def add_job(self, func, trigger, args, id, **kwargs):
        job = type("Job", (), {"id": id, "func": func, "args": args, "at": trigger.run_date,
                               "remove": lambda _self: self.jobs.pop(id)})()
        self.jobs[id] = job

    def get_jobs(self):
        return list(self.jobs.values())

    def get_job(self, id):
        return self.jobs.get(id)


@pytest.fixture
def world(monkeypatch):
    for store in (alarms_store, reminders_store, device_state, checkins_store, alert_sounds_store, settings_store):
        store.init_db()
    monkeypatch.setattr(settings, "timezone", "Australia/Canberra")
    monkeypatch.setattr(settings, "default_event_alerts", dict(event_types.DEFAULT_ALERTS))
    w = type("World", (), {})()
    w.events, w.pushes, w.up = [], [], True
    w.scheduler = FakeScheduler()
    answer = lambda a, b: {"success": True, "events": list(w.events)} if w.up else {"success": False, "error": "down"}
    monkeypatch.setattr(calendar_sync, "get_events_in_range", answer)
    monkeypatch.setattr(upcoming, "get_events_in_range", answer)
    monkeypatch.setattr(device_sync, "get_events_in_range", answer)
    monkeypatch.setattr(device_sync, "fetch_current_conditions", lambda place: None)
    monkeypatch.setattr(alarms, "scheduler", w.scheduler)
    monkeypatch.setattr(alarms, "send_gotify", lambda title, text, priority: w.pushes.append((title, text, priority)))
    return w


def event(uid, starts_in_minutes, title="Thing", **extra):
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=starts_in_minutes)
    stamp = "%Y%m%dT%H%M%SZ"
    return {"uid": uid, "summary": title, "start": start.strftime(stamp),
            "end": (start + timedelta(hours=1)).strftime(stamp), "alarm_minutes": [], "all_day": False,
            "generated": False, **extra}


def sync():
    asyncio.run(calendar_sync.sync_event_alarms())


def minutes_before():
    return [round((a["event_start"] - a["due_at"]) / 60) for a in alarms_store.list_pending()]


def test_types_are_guessed_from_the_words():
    guess = event_types.guess_type
    assert guess("Metropolis", "National Film and Sound Archive") == "show"
    assert guess("Dentist") == "appointment"
    assert guess("Dinner with Sam", "Clinic Bar") == "social"  # the title wins
    assert guess("Flight to Sydney") == "travel"
    assert guess("Showering the dog") == "other"  # whole words only


def test_an_event_with_no_reminder_of_its_own_still_rings(world):
    world.events = [event("a", 600)]
    sync()
    assert minutes_before() == [120, 15]
    assert len(world.scheduler.jobs) == 2


def test_its_own_reminder_is_added_and_blocks_and_mutes_are_left_out(world):
    world.events = [event("a", 600, alarm_minutes=[60, 15]), event("block", 600, generated=True), event("quiet", 600)]
    alarms_store.set_override("quiet", None, None, True)
    sync()
    assert minutes_before() == [120, 60, 15]


def test_moving_an_event_moves_its_alarms_and_keeps_the_rest(world):
    world.events = [event("a", 600), event("b", 700)]
    sync()
    kept = {a["id"] for a in alarms_store.list_pending() if a["event_uid"] == "b"}
    world.events[0] = event("a", 900, title="Thing, later")
    sync()
    pending = alarms_store.list_pending()
    assert kept == {a["id"] for a in pending if a["event_uid"] == "b"}
    assert [a["title"] for a in pending if a["event_uid"] == "a"] == ["Thing, later"] * 2
    assert set(world.scheduler.jobs) == {f"alarm:{a['id']}" for a in pending}
    world.events = []
    sync()
    assert alarms_store.list_pending() == [] and world.scheduler.jobs == {}


def test_an_event_added_at_short_notice_rings_as_it_starts(world):
    world.events = [event("a", 10)]
    sync()
    sync()
    assert minutes_before() == [0]


def test_a_rung_alarm_is_not_repeated_or_replaced(world):
    world.events = [event("a", 60)]  # the 2 h alert has passed, the 15 min one is ahead
    sync()
    (alarm,) = alarms_store.list_pending()
    asyncio.run(alarms.fire_alarm(alarm["id"]))
    world.events[0]["start"] = event("a", 60)["start"]
    sync()
    assert len(world.pushes) == 1


def test_all_day_event_rings_once_at_the_morning_message(world, monkeypatch):
    monkeypatch.setattr(settings, "morning_time", "06:45")
    day = datetime.now(settings.zoneinfo()).date() + timedelta(days=2)
    world.events = [{"uid": "a", "summary": "Bin day", "all_day": True, "start": f"{day:%Y%m%d}",
                     "end": f"{day + timedelta(days=1):%Y%m%d}", "alarm_minutes": [], "generated": False}]
    sync()
    (alarm,) = alarms_store.list_pending()
    local = datetime.fromtimestamp(alarm["due_at"], settings.zoneinfo())
    assert (local.date(), f"{local:%H:%M}") == (day, "06:45")


def test_calendar_outage_keeps_the_alarms_and_the_overdue_one_still_rings(world):
    world.events = [event("a", 600)]
    sync()
    world.up = False
    from utils import db
    with db.connect() as conn:  # as after a restart that missed both times
        conn.execute("UPDATE event_alarms SET due_at = due_at - 40000, event_start = event_start - 40000")
    sync()
    assert len(world.pushes) == 1  # not one per missed alarm
    assert alarms_store.list_pending() == []


def fire_one(world, device):
    if device is not None:
        device_state.record_sync(None, None, None, None, None, None, int(time.time()) - device["ago"], device["alarms"])
    world.events = [event("a", 10, title="Metropolis", location="Film Archive")]
    sync()
    (alarm,) = alarms_store.list_pending()
    asyncio.run(alarms.fire_alarm(alarm["id"]))
    return alarm["id"]


def test_a_missed_alarm_gets_a_second_louder_push(world):
    id_ = fire_one(world, {"ago": 60, "alarms": True})
    title, text, priority = world.pushes[0]
    assert title == "Metropolis" and "In 10 min" in text and "Film Archive" in text
    assert priority == alarms.ALARM_PRIORITY
    assert f"alarm_escalate:{id_}" in world.scheduler.jobs
    asyncio.run(alarms.escalate_alarm(id_))
    assert world.pushes[1][0] == "Not acknowledged: Metropolis" and world.pushes[1][2] == alarms.LOUD_PRIORITY


def test_pressing_the_button_stops_the_second_push(world):
    id_ = fire_one(world, {"ago": 60, "alarms": True})
    client = TestClient(main.app)
    assert client.post(f"/device/alarm/{id_}/ack", headers=AUTH).status_code == 200
    asyncio.run(alarms.escalate_alarm(id_))
    assert len(world.pushes) == 1
    assert client.post("/device/alarm/nope/ack", headers=AUTH).status_code == 404
    assert client.post(f"/device/alarm/{id_}/ack").status_code in (401, 403)


@pytest.mark.parametrize("device", [None, {"ago": 60, "alarms": False}, {"ago": 3600, "alarms": True}])
def test_push_is_loud_at_once_when_the_device_cannot_answer(world, device):
    fire_one(world, device)
    assert world.pushes[0][2] == alarms.LOUD_PRIORITY
    assert not any(j.startswith("alarm_escalate") for j in world.scheduler.jobs)


def test_device_payload_has_one_alarm_list_and_old_firmware_still_rings(world):
    world.events = [event("a", 600, title="Metropolis", location="Film\nArchive")]
    sync()
    reminders_store.create_reminder("r", "Oven", int(time.time()) + 300, None, "sound-1")
    client = TestClient(main.app)

    new = client.post("/device/sync", json={"supports_alarms": True}, headers=AUTH).json()
    assert [(a["kind"], a["title"], a["location"]) for a in new["alarms"]] == [
        ("reminder", "Oven", None), ("event", "Metropolis", "Film Archive"), ("event", "Metropolis", "Film Archive")]
    assert new["alarms"][0]["alert_sound_id"] == "sound-1"
    assert [r["message"] for r in new["reminders"]] == ["Oven"]
    assert device_state.get_state()["supports_alarms"] == 1

    old = client.post("/device/sync", json={}, headers=AUTH).json()
    assert [r["message"] for r in old["reminders"]] == ["Oven", "Upcoming: Metropolis", "Upcoming: Metropolis"]
    assert device_state.get_state()["supports_alarms"] == 0


def test_an_alarm_that_just_rang_is_still_sent_until_acknowledged(world):
    id_ = fire_one(world, None)
    from utils import db
    with db.connect() as conn:
        conn.execute("UPDATE event_alarms SET due_at = ?", (int(time.time()) - 5,))
    now = int(time.time())
    assert [a["id"] for a in device_sync.build_alarms(now)] == [id_]
    assert device_sync.build_alarms(now + 3600) == []
    alarms_store.mark_acked(id_)
    assert device_sync.build_alarms(now) == []


def test_upcoming_page_lists_a_series_once_and_saves_choices(world):
    uid = "series/1@google.com"
    world.events = [event(uid, 60 * 24 * 8, title="Swim", rrule="FREQ=WEEKLY"),
                    event(uid, 60 * 24, title="Swim", rrule="FREQ=WEEKLY"), event("block", 600, generated=True)]
    client = TestClient(main.app)
    (row,) = client.get("/upcoming", headers=AUTH).json()
    assert (row["type"], row["type_guessed"], row["repeats"], row["alerts"]) == ("other", True, True, [120, 15])
    assert row["start"] < time.time() + 2 * 86400
    assert {t["id"] for t in client.get("/upcoming/types", headers=AUTH).json()} == set(event_types.LABELS)

    path = "/upcoming/series%2F1%40google.com"
    assert client.put(path, headers=AUTH, json={"type": "social"}).status_code == 200
    assert client.get("/upcoming", headers=AUTH).json()[0]["alerts"] == [120, 30]
    assert client.put(path, headers=AUTH, json={"type": "social", "alerts": [5, 60, 5]}).status_code == 200
    assert minutes_before() == [60, 5, 60, 5]
    row = client.get("/upcoming", headers=AUTH).json()[0]
    assert row["alerts"] == [60, 5] and row["custom_alerts"] and not row["type_guessed"]
    assert client.put(path, headers=AUTH, json={"alerts": [], "muted": True}).status_code == 200
    assert minutes_before() == []
    for bad in ({"type": "nap"}, {"alerts": [-1]}, {"alerts": [999999]}, {"alerts": list(range(20))}):
        assert client.put(path, headers=AUTH, json=bad).status_code == 422
    world.up = False
    assert client.get("/upcoming", headers=AUTH).status_code == 502


def test_default_alerts_setting_is_saved_and_applied(world, monkeypatch):
    from agent.settings import apply_persisted

    synced = []
    monkeypatch.setattr(main, "request_sync", lambda: synced.append(1))
    client = TestClient(main.app)
    out = client.post("/settings", headers=AUTH, json={"default_event_alerts": {"gig": [30, 600]}}).json()
    assert out["default_event_alerts"]["gig"] == [600, 30] and out["default_event_alerts"]["work"] == [15]
    assert synced == [1]
    settings.default_event_alerts = dict(event_types.DEFAULT_ALERTS)
    apply_persisted(settings_store.load_all())
    assert settings.default_event_alerts["gig"] == [600, 30]
    assert client.post("/settings", headers=AUTH, json={"default_event_alerts": {"nap": [5]}}).status_code == 422

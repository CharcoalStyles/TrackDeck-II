import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from agent.settings import settings
from utils import captures_store, checkins_store, event_log, plans_store


@pytest.fixture
def env(tmp_path, monkeypatch):
    for store in (captures_store, checkins_store, plans_store):
        store.init_db()
    monkeypatch.setenv("EVENT_LOG_DIR", str(tmp_path / "logs"))
    return tmp_path


def run(coro):
    return asyncio.run(coro)


def events(kind):
    now = datetime.now(settings.zoneinfo())
    return [e for e in event_log.read_events(f"{now:%Y-%m}") if e["kind"] == kind]


def test_update_capture_edits_text_and_tick_in_place(env):
    dt = datetime(2026, 10, 22, 9, 5, tzinfo=settings.zoneinfo())
    a = captures_store.append_capture(dt, "buy milk")
    b = captures_store.append_capture(dt, "call mum")
    updated = captures_store.update_capture("2026-10-22", a, text="  buy oat\nmilk ", done=True)
    assert updated == {"id": a, "time": "09:05", "text": "buy oat milk", "done": True, "due": None}
    assert captures_store.read_captures("2026-10-22") == [
        {"id": a, "time": "09:05", "text": "buy oat milk", "done": True, "due": None},
        {"id": b, "time": "09:05", "text": "call mum", "done": False, "due": None},
    ]
    assert captures_store.update_capture("2026-10-22", a, done=False)["text"] == "buy oat milk"
    assert captures_store.update_capture("2026-10-22", "nope", done=True) is None
    assert captures_store.update_capture("2026-01-01", a, done=True) is None
    with pytest.raises(ValueError):
        captures_store.update_capture("2026-10-22", a, text="   ")


def test_add_list_edit_flow_logs_edit_with_origin(env):
    from routes import captures

    created = run(captures.add_capture(captures.CaptureCreate(text="book dentist"), None))
    today = f"{datetime.now(settings.zoneinfo()):%Y-%m-%d}"
    listing = run(captures.list_captures(None, days=3))
    assert listing["unticked"] == 1 and listing["days"][0]["date"] == today
    assert listing["days"][0]["captures"][0]["text"] == "book dentist"
    cap = events("capture")[0]
    assert cap["source"] == "dashboard" and cap["capture_id"] == created["id"]

    out = run(captures.edit_capture(today, created["id"], captures.CaptureEdit(done=True), None))
    assert out["done"] is True
    edit = events("edit")[0]
    assert edit["capture_id"] == created["id"] and edit["fields"] == ["done"]
    assert edit["before"] == {"done": False} and edit["after"] == {"done": True}
    assert run(captures.list_captures(None, days=3))["unticked"] == 0

    run(captures.edit_capture(today, created["id"], captures.CaptureEdit(done=True), None))
    assert len(events("edit")) == 1  # no-op edits are not logged


def test_capture_routes_validate_input(env):
    from routes import captures

    with pytest.raises(HTTPException) as e:
        run(captures.add_capture(captures.CaptureCreate(text="  "), None))
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        run(captures.edit_capture("../../etc/passwd", "x", captures.CaptureEdit(done=True), None))
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        run(captures.edit_capture("2026-10-22", "missing", captures.CaptureEdit(done=True), None))
    assert e.value.status_code == 404


def test_convert_to_reminder_ticks_capture_and_logs_convert(env, monkeypatch):
    from agent.tools import alerts
    from routes import captures

    created = run(captures.add_capture(captures.CaptureCreate(text="water plants"), None))
    today = f"{datetime.now(settings.zoneinfo()):%Y-%m-%d}"
    seen = []
    monkeypatch.setattr(alerts, "_create_reminder", lambda msg, when: seen.append((msg, when)) or "Got it — x")
    body = captures.CaptureConvert(to="reminder", when="2099-01-01 10:00")
    out = run(captures.convert_capture(today, created["id"], body, None))
    assert seen == [("water plants", "2099-01-01 10:00")] and out["done"] is True
    conv = events("convert")[0]
    assert conv["to"] == "reminder" and conv["capture_id"] == created["id"]


def test_convert_failure_leaves_capture_open(env, monkeypatch):
    from agent.tools import alerts
    from routes import captures

    created = run(captures.add_capture(captures.CaptureCreate(text="water plants"), None))
    today = f"{datetime.now(settings.zoneinfo()):%Y-%m-%d}"
    monkeypatch.setattr(alerts, "_create_reminder", lambda msg, when: "I couldn't understand the time 'soon'.")
    with pytest.raises(HTTPException) as e:
        run(captures.convert_capture(today, created["id"], captures.CaptureConvert(to="reminder", when="soon"), None))
    assert e.value.status_code == 400 and "couldn't understand" in e.value.detail
    with pytest.raises(HTTPException) as e:
        run(captures.convert_capture(today, created["id"], captures.CaptureConvert(to="event"), None))
    assert e.value.status_code == 422
    assert captures_store.read_captures(today)[0]["done"] is False
    assert events("convert") == []


def test_convert_to_task_saves_a_planning_task(env, monkeypatch):
    from routes import captures

    saved = []
    monkeypatch.setattr(captures, "save_planning_tasks", lambda d, t: saved.append((d, t)))
    created = run(captures.add_capture(captures.CaptureCreate(text="tidy desk"), None))
    today = f"{datetime.now(settings.zoneinfo()):%Y-%m-%d}"
    run(captures.convert_capture(today, created["id"], captures.CaptureConvert(to="task", minutes=15), None))
    assert saved == [(today, [("tidy desk", 15)])]


def test_today_and_capture_routes_are_in_the_schema():
    import main

    paths = set(main.app.openapi()["paths"])
    assert {"/today", "/captures", "/captures/{date_str}/{capture_id}",
            "/captures/{date_str}/{capture_id}/convert"} <= paths


def test_today_collects_events_reminders_and_answered_checkins(env, monkeypatch):
    from routes import today

    monkeypatch.setattr(today, "get_events_in_range", lambda a, b: {"success": True, "events": [
        {"summary": "Later", "start": "20991231T150000Z", "end": "20991231T160000Z"},
        {"summary": "Bad", "start": "x"},
    ]})
    monkeypatch.setattr(today.reminders_store, "list_pending", lambda: [])
    out = run(today.today(None))
    assert [e["title"] for e in out["events"]] == ["Later"]
    assert out["reminders"] == [] and out["checkins"] == []
    assert out["date"] == f"{datetime.now(settings.zoneinfo()):%Y-%m-%d}"


def test_delete_capture_removes_line_and_logs_delete_edit(env):
    from routes import captures

    created = run(captures.add_capture(captures.CaptureCreate(text="old idea"), None))
    keep = run(captures.add_capture(captures.CaptureCreate(text="keep me"), None))
    today = f"{datetime.now(settings.zoneinfo()):%Y-%m-%d}"
    assert run(captures.delete_capture(today, created["id"], None)) == {"deleted": created["id"]}
    assert [c["id"] for c in captures_store.read_captures(today)] == [keep["id"]]
    edit = events("edit")[0]
    assert edit["artifact_type"] == "capture" and edit["action"] == "delete"
    assert edit["before"] == {"text": "old idea", "done": False, "due": None} and edit["after"] is None
    assert edit["source"] == "dashboard"
    with pytest.raises(HTTPException) as e:
        run(captures.delete_capture(today, created["id"], None))
    assert e.value.status_code == 404
    assert captures_store.delete_capture(today, "nope") is None


def test_listing_marks_where_each_capture_came_from(env):
    from routes import captures

    now = datetime.now(settings.zoneinfo())
    voice_id = captures_store.append_capture(now, "from the mic")
    event_log.log_event("capture", capture_id=voice_id, source="voice", via="fallback",
                        text="from the mic", origin_interaction_id="i1")
    typed = run(captures.add_capture(captures.CaptureCreate(text="typed"), None))
    unknown = captures_store.append_capture(now, "not in the event log")
    caps = {c["id"]: c for c in run(captures.list_captures(None, days=1))["days"][0]["captures"]}
    assert (caps[voice_id]["source"], caps[voice_id]["via"]) == ("voice", "fallback")
    assert (caps[typed["id"]]["source"], caps[typed["id"]]["via"]) == ("dashboard", "form")
    assert caps[unknown].get("source") is None and caps[unknown].get("via") is None


def test_list_keeps_old_unticked_days_beyond_the_window(env):
    from routes import captures

    old = datetime.now(settings.zoneinfo()) - timedelta(days=20)
    captures_store.append_capture(old, "record the audio log")
    done = captures_store.append_capture(old - timedelta(days=1), "already done")
    captures_store.update_capture(f"{old - timedelta(days=1):%Y-%m-%d}", done, done=True)
    listing = run(captures.list_captures(None, days=3))
    dates = [d["date"] for d in listing["days"]]
    assert f"{old:%Y-%m-%d}" in dates and f"{old - timedelta(days=1):%Y-%m-%d}" not in dates
    assert listing["unticked"] == 1


def test_due_day_is_read_from_the_text_or_given_and_can_be_changed(env):
    from routes import captures

    today = datetime.now(settings.zoneinfo()).date()
    run(captures.add_capture(captures.CaptureCreate(text="rego by today"), None))
    made = run(captures.add_capture(captures.CaptureCreate(text="nappies", due="2099-01-02"), None))
    assert [c["due"] for c in captures_store.read_captures(f"{today}")] == [f"{today}", "2099-01-02"]

    edit = lambda **kw: run(captures.edit_capture(f"{today}", made["id"], captures.CaptureEdit(**kw), None))
    assert edit(done=True)["due"] == "2099-01-02"  # untouched by other edits
    assert edit(due="2099-01-03")["due"] == "2099-01-03"
    assert edit(due="")["due"] is None
    for bad in ("soon", "2099-02-31"):
        with pytest.raises(HTTPException) as e:
            edit(due=bad)
        assert e.value.status_code == 422


def test_due_captures_are_nudged_on_the_day_and_ticked_ones_are_not(env, monkeypatch):
    from jobs import captures_due

    pushes = []
    monkeypatch.setattr(captures_due, "send_gotify", lambda *a, **k: pushes.append(a))
    now = datetime.now(settings.zoneinfo())
    today = f"{now:%Y-%m-%d}"
    run(captures_due.nudge_due_captures())
    assert pushes == []
    captures_store.append_capture(now - timedelta(days=5), "nappies", today)
    captures_store.append_capture(now, "later", f"{now + timedelta(days=1):%Y-%m-%d}")
    done = captures_store.append_capture(now, "already done", today)
    captures_store.update_capture(today, done, done=True)
    run(captures_due.nudge_due_captures())
    assert len(pushes) == 1 and "nappies" in pushes[0][1]
    assert "later" not in pushes[0][1] and "already done" not in pushes[0][1]

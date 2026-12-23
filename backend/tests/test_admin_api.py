import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

import main
from routes import admin
from utils import device_errors_store, device_state, writer_log

AUTH = {"auth": "test-token"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "test-token")
    for store in (device_state, device_errors_store, writer_log):
        store.init_db()
    return TestClient(main.app)  # not entered, so no scheduler or model calls start


def test_admin_needs_a_login(client):
    for path in ("jobs", "device", "device-errors", "writer-log"):
        assert client.get(f"/admin/{path}").status_code == 401
    assert client.post("/admin/jobs/test-push").status_code == 401


def test_run_job(client, monkeypatch):
    ran = []

    async def ok():
        ran.append(1)

    async def boom():
        raise RuntimeError("smtp down")

    monkeypatch.setitem(admin.JOBS, "test-push", admin.Job("Test push", "", ok))
    monkeypatch.setitem(admin.JOBS, "test-email", admin.Job("Test email", "", boom))
    assert client.post("/admin/jobs/test-push", headers=AUTH).json() == {"status": "done"} and ran == [1]
    failed = client.post("/admin/jobs/test-email", headers=AUTH)
    assert failed.status_code == 502 and failed.json()["detail"] == "Test email failed: smtp down"
    assert client.post("/admin/jobs/nope", headers=AUTH).status_code == 404
    assert {"morning", "evening", "weekly-review", "monthly-review"} <= {
        j["id"] for j in client.get("/admin/jobs", headers=AUTH).json()
    }


def test_empty_database_reads_as_empty(client):
    assert client.get("/admin/device", headers=AUTH).json() is None
    assert client.get("/admin/device-errors", headers=AUTH).json() == []
    assert client.get("/admin/writer-log", headers=AUTH).json() == []


def test_device_sync_and_errors_show_up(client, monkeypatch):
    async def payload(supports_alarms):
        return {}

    monkeypatch.setattr(main, "build_sync_payload", payload)
    monkeypatch.setattr(main, "notify_device_error", lambda *a, **k: True)
    body = {"battery_mv": 3900, "wake_reason": "timer", "firmware_version": "9.9"}
    assert client.post("/device/sync", json=body, headers=AUTH).status_code == 200
    state = client.get("/admin/device", headers=AUTH).json()
    assert state["battery_mv"] == 3900 and abs(state["last_synced_at"] - time.time()) < 60
    assert client.post("/device/error", json={"error_type": "wifi", "battery_pct": 80}, headers=AUTH).status_code == 200
    (error,) = client.get("/admin/device-errors", headers=AUTH).json()
    assert error["error_type"] == "wifi" and error["battery_pct"] == 80 and error["alerted"] is True


def test_every_store_shares_one_file(app_db):
    from utils import (
        alert_sounds_store, checkins_store, reminders_store, settings_store, task_library_store,
    )

    stores = (alert_sounds_store, checkins_store, reminders_store, settings_store, task_library_store,
              device_state, device_errors_store, writer_log)
    for _ in range(2):  # init is safe to repeat on every start
        for store in stores:
            store.init_db()
    with sqlite3.connect(app_db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert len(tables - {"sqlite_sequence"}) >= len(stores)


def test_page_loads_are_not_cached_over_the_json_at_the_same_url(client, monkeypatch, tmp_path):
    index = tmp_path / "index.html"
    index.write_text("<!doctype html>")
    monkeypatch.setattr(main, "_SPA_INDEX", index)
    page = client.get("/settings", headers={"accept": "text/html"})
    assert page.headers["cache-control"] == "no-cache" and page.headers["vary"] == "Accept"

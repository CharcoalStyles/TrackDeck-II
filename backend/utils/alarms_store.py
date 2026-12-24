"""
utils/alarms_store.py
---------------------
The alarms worked out from calendar events (jobs/calendar_sync.py), and what
the user chose per event on the Upcoming page. Two tables in app.db:

event_alarms  one row per alarm of one occurrence. Status: 'pending', then
              'fired' once pushed, then 'acked' once the device's button is
              pressed (or straight to 'acked').
event_alerts  per event UID, so it covers a whole repeating series: the type,
              the alert times and the mute, each NULL/0 until changed.

Plain blocking sqlite3, like the other stores.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Optional

from utils import db

KEEP_SECONDS = 30 * 24 * 60 * 60


def init_db() -> None:
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS event_alarms (
                id TEXT PRIMARY KEY,
                event_uid TEXT NOT NULL,
                event_start INTEGER NOT NULL,
                all_day INTEGER NOT NULL DEFAULT 0,
                due_at INTEGER NOT NULL,
                title TEXT NOT NULL,
                location TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                UNIQUE (event_uid, event_start, due_at)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS event_alerts (
                event_uid TEXT PRIMARY KEY,
                type TEXT,
                alerts TEXT,
                muted INTEGER NOT NULL DEFAULT 0
            )
            """
        )


# --- what the user chose per event -----------------------------------------

def get_overrides() -> dict[str, dict]:
    """uid -> {"type": str | None, "alerts": list[int] | None, "muted": bool}"""
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM event_alerts").fetchall()
    return {
        r["event_uid"]: {
            "type": r["type"],
            "alerts": json.loads(r["alerts"]) if r["alerts"] is not None else None,
            "muted": bool(r["muted"]),
        }
        for r in rows
    }


def set_override(event_uid: str, type_: Optional[str], alerts: Optional[list[int]], muted: bool) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO event_alerts (event_uid, type, alerts, muted) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(event_uid) DO UPDATE SET type = excluded.type, alerts = excluded.alerts, "
            "muted = excluded.muted",
            (event_uid, type_, json.dumps(alerts) if alerts is not None else None, int(muted)),
        )


# --- alarms ----------------------------------------------------------------

def replace_pending(wanted: list[dict], now_epoch: int) -> None:
    """Make the pending alarms match `wanted` (event_uid, event_start, all_day,
    due_at, title, location). An alarm that stays keeps its id, which the
    device may already hold. One already rung is never brought back."""
    keys = {(w["event_uid"], w["event_start"], w["due_at"]) for w in wanted}
    with db.connect() as conn:
        for row in conn.execute("SELECT * FROM event_alarms WHERE status = 'pending'").fetchall():
            if (row["event_uid"], row["event_start"], row["due_at"]) not in keys:
                conn.execute("DELETE FROM event_alarms WHERE id = ?", (row["id"],))
        for w in wanted:
            conn.execute(
                "INSERT INTO event_alarms (id, event_uid, event_start, all_day, due_at, title, location) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(event_uid, event_start, due_at) DO UPDATE SET "
                "title = excluded.title, location = excluded.location, all_day = excluded.all_day",
                (str(uuid.uuid4()), w["event_uid"], w["event_start"], int(w["all_day"]), w["due_at"],
                 w["title"], w["location"]),
            )
        conn.execute(
            "DELETE FROM event_alarms WHERE status != 'pending' AND event_start < ?", (now_epoch - KEEP_SECONDS,)
        )


def list_pending() -> list[dict]:
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM event_alarms WHERE status = 'pending' ORDER BY due_at"
        ).fetchall()]


def rung_occurrences() -> set[tuple[str, int]]:
    """(event_uid, event_start) of every occurrence that has had an alarm."""
    with db.connect() as conn:
        return {(r[0], r[1]) for r in conn.execute(
            "SELECT DISTINCT event_uid, event_start FROM event_alarms WHERE status != 'pending'"
        ).fetchall()}


def list_for_device(now_epoch: int, horizon_seconds: int, ring_window_seconds: int) -> list[dict]:
    """Pending alarms inside the horizon, plus any that went off moments ago
    and are not acknowledged: the device may be mid-sync at the due time."""
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM event_alarms WHERE status IN ('pending', 'fired') "
            "AND due_at > ? AND due_at <= ? ORDER BY due_at",
            (now_epoch - ring_window_seconds, now_epoch + horizon_seconds),
        ).fetchall()]


def get_alarm(alarm_id: str) -> Optional[dict]:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM event_alarms WHERE id = ?", (alarm_id,)).fetchone()
        return dict(row) if row else None


def mark_fired(alarm_id: str) -> bool:
    """False if it was not pending any more, e.g. acknowledged already."""
    with db.connect() as conn:
        return conn.execute(
            "UPDATE event_alarms SET status = 'fired' WHERE id = ? AND status = 'pending'", (alarm_id,)
        ).rowcount > 0


def mark_acked(alarm_id: str) -> bool:
    """False if there is no such alarm."""
    with db.connect() as conn:
        return conn.execute(
            "UPDATE event_alarms SET status = 'acked' WHERE id = ?", (alarm_id,)
        ).rowcount > 0

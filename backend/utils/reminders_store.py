"""
utils/reminders_store.py
-------------------------
sqlite3-backed persistence for ad-hoc reminders (agent/tools/alerts.py,
jobs/reminders.py). A table in app.db (utils/db.py).

Plain stdlib sqlite3, not aiosqlite: the tool functions that call most of
these are synchronous (same convention as agent/tools/calendar.py's
blocking `requests` calls), and a single-user personal assistant doesn't
have enough write volume to need connection pooling. Async call sites
(main.py's lifespan, jobs/reminders.py) wrap these in asyncio.to_thread,
same as the scheduled jobs do for their own blocking calls.
"""
from __future__ import annotations

import time
import uuid
from typing import Optional

from utils import db


def init_db() -> None:
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reminders (
                id TEXT PRIMARY KEY,
                message TEXT NOT NULL,
                due_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                event_uid TEXT,
                alert_sound_id TEXT,
                alarm_derived INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        # Reminders used to be made for calendar events too (alarm_derived);
        # utils/alarms_store.py does that now, and these would ring twice.
        conn.execute("UPDATE reminders SET status = 'cancelled' WHERE status = 'pending' AND alarm_derived = 1")

        # event_uid links a reminder to the day-plan block it announces
        # (agent/tools/planning.py), at most one each; NULL otherwise.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_reminders_event_uid "
            "ON reminders(event_uid) WHERE event_uid IS NOT NULL"
        )


def create_reminder(
    reminder_id: str,
    message: str,
    due_at: int,
    event_uid: Optional[str] = None,
    alert_sound_id: Optional[str] = None,
) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO reminders (id, message, due_at, status, created_at, event_uid, alert_sound_id) "
            "VALUES (?, ?, ?, 'pending', ?, ?, ?)",
            (reminder_id, message, due_at, int(time.time()), event_uid, alert_sound_id),
        )


def get_reminder(reminder_id: str) -> Optional[dict]:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        return dict(row) if row else None


def list_pending() -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status = 'pending' ORDER BY due_at ASC"
        ).fetchall()
        return [dict(row) for row in rows]


def list_pending_due_within_24h(now_epoch: int) -> list[dict]:
    """Mirrors checkins_store.list_next_24h's shape — everything pending
    and due within the next 24h from now_epoch, including anything
    already overdue (still pending). Used by jobs/device_sync.py."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status = 'pending' AND due_at <= ? "
            "ORDER BY due_at ASC",
            (now_epoch + 86400,),
        ).fetchall()
        return [dict(row) for row in rows]


def list_for_device(now_epoch: int, horizon_seconds: int, ring_window_seconds: int) -> list[dict]:
    """Pending reminders inside the horizon, plus any fired moments ago: the
    device may be mid-sync at the due time (see alarms_store.list_for_device)."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status IN ('pending', 'fired') AND due_at > ? AND due_at <= ? "
            "ORDER BY due_at ASC",
            (now_epoch - ring_window_seconds, now_epoch + horizon_seconds),
        ).fetchall()
        return [dict(row) for row in rows]


def find_pending_by_text(query: str) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status = 'pending' AND message LIKE ? "
            "ORDER BY due_at ASC",
            (f"%{query}%",),
        ).fetchall()
        return [dict(row) for row in rows]


def update_reminder(reminder_id: str, message: Optional[str] = None, due_at: Optional[int] = None) -> Optional[dict]:
    """Partial update — only non-None fields are changed."""
    with db.connect() as conn:
        if message is not None:
            conn.execute("UPDATE reminders SET message = ? WHERE id = ?", (message, reminder_id))
        if due_at is not None:
            conn.execute("UPDATE reminders SET due_at = ? WHERE id = ?", (due_at, reminder_id))
        row = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        return dict(row) if row else None


def cancel_pending_for_event(event_uid: str) -> list[str]:
    """Cancels the pending reminder linked to a calendar event; returns its
    id (as a list) so the caller can drop the scheduled job."""
    with db.connect() as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM reminders WHERE event_uid = ? AND status = 'pending'", (event_uid,)
        ).fetchall()]
        conn.execute("UPDATE reminders SET status = 'cancelled' WHERE event_uid = ? AND status = 'pending'", (event_uid,))
        return ids


def mark_status(reminder_id: str, status: str) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE reminders SET status = ? WHERE id = ?", (status, reminder_id))

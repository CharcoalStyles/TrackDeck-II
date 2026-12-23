"""
utils/checkins_store.py
-------------------------
sqlite3-backed persistence for mental-health check-in prompts
(jobs/checkin.py, jobs/day_start.py) and the answers to them. Separate from the reminders table: that
one is purpose-built for single-fire, dedup-by-event_uid reminders and
doesn't fit a recurring, stateful check-in with retry/cooldown semantics.

Plain stdlib sqlite3, not aiosqlite — same convention as
utils/reminders_store.py: blocking calls, wrapped in asyncio.to_thread by
every async call site.
"""
from __future__ import annotations

import time
from typing import Optional

from utils import db


def init_db() -> None:
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS checkins (
                id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                prompt_text TEXT NOT NULL,
                scheduled_at INTEGER NOT NULL,
                fired_at INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                resolved_at INTEGER,
                retry_of TEXT REFERENCES checkins(id),
                created_at INTEGER NOT NULL,
                answer TEXT
            )
            """
        )
        # Databases created before answers were kept here lack the column.
        if "answer" not in {row["name"] for row in conn.execute("PRAGMA table_info(checkins)")}:
            conn.execute("ALTER TABLE checkins ADD COLUMN answer TEXT")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS day_plans (
                day_start_utc INTEGER PRIMARY KEY,
                target_count INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )


def create_checkin(
    checkin_id: str,
    category: str,
    prompt_text: str,
    scheduled_at: int,
    retry_of: Optional[str] = None,
) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO checkins (id, category, prompt_text, scheduled_at, "
            "status, retry_of, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
            (checkin_id, category, prompt_text, scheduled_at, retry_of, int(time.time())),
        )


def mark_fired(checkin_id: str, fired_at: int) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE checkins SET fired_at = ? WHERE id = ?", (fired_at, checkin_id))


def mark_resolved(checkin_id: str, status: str, resolved_at: int, answer: Optional[str] = None) -> None:
    with db.connect() as conn:
        conn.execute(
            "UPDATE checkins SET status = ?, resolved_at = ?, answer = ? WHERE id = ?",
            (status, resolved_at, answer, checkin_id),
        )


def get_checkin(checkin_id: str) -> Optional[dict]:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM checkins WHERE id = ?", (checkin_id,)).fetchone()
        return dict(row) if row else None


def list_answered(start_epoch: int = 0, end_epoch: Optional[int] = None) -> list[dict]:
    """Answered check-ins that fired in [start_epoch, end_epoch), oldest
    first: id, fired_at, prompt_text, answer. No end means up to now."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, fired_at, prompt_text, answer FROM checkins "
            "WHERE status = 'answered' AND answer IS NOT NULL AND fired_at >= ? "
            "AND (? IS NULL OR fired_at < ?) ORDER BY fired_at, rowid",
            (start_epoch, end_epoch, end_epoch),
        ).fetchall()
        return [dict(row) for row in rows]


def list_pending_unfired() -> list[dict]:
    """Not-yet-fired scheduled check-ins — re-hydrated into checkin:<id>
    one-shot jobs at startup (main.py's lifespan)."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM checkins WHERE status = 'pending' AND fired_at IS NULL "
            "ORDER BY scheduled_at ASC"
        ).fetchall()
        return [dict(row) for row in rows]


def list_fired_awaiting_response() -> list[dict]:
    """Fired but not yet answered/skipped/expired — re-hydrated into
    checkin_expire:<id> jobs at startup, and what GET /device/sync shows
    as currently active."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM checkins WHERE status = 'pending' AND fired_at IS NOT NULL "
            "ORDER BY fired_at ASC"
        ).fetchall()
        return [dict(row) for row in rows]


def list_next_24h(now_epoch: int) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM checkins WHERE status = 'pending' AND scheduled_at <= ? "
            "ORDER BY scheduled_at ASC",
            (now_epoch + 86400,),
        ).fetchall()
        return [dict(row) for row in rows]


def get_most_recent_fired() -> Optional[dict]:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM checkins WHERE fired_at IS NOT NULL ORDER BY fired_at DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


def count_scheduled_today(day_start_utc: int, day_end_utc: int) -> int:
    """Any status — a fallback retry still counts as one of today's
    interruptions even though it's not a fresh, independent prompt."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM checkins WHERE scheduled_at BETWEEN ? AND ?",
            (day_start_utc, day_end_utc),
        ).fetchone()
        return row["n"]


def high_used_today(day_start_utc: int, day_end_utc: int) -> bool:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM checkins WHERE category = 'high' "
            "AND scheduled_at BETWEEN ? AND ? LIMIT 1",
            (day_start_utc, day_end_utc),
        ).fetchone()
        return row is not None


def create_day_plan(day_start_utc: int, target_count: int) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO day_plans (day_start_utc, target_count, created_at) "
            "VALUES (?, ?, ?)",
            (day_start_utc, target_count, int(time.time())),
        )


def get_day_plan(day_start_utc: int) -> Optional[dict]:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM day_plans WHERE day_start_utc = ?", (day_start_utc,)
        ).fetchone()
        return dict(row) if row else None

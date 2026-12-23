"""
utils/captures_store.py
------------------------
The capture list: one row per thing the user asked to have remembered, filed
under the local day it was said. `due` is the optional day it is due
(utils/due_dates.py). Captures are single lines: newlines in the raw text are
folded to spaces.

Same stdlib-sqlite3 pattern as utils/reminders_store.py.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from utils import db

_COLUMNS = "id, time, text, done, due"


def init_db() -> None:
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS captures (
                id TEXT PRIMARY KEY,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                text TEXT NOT NULL,
                done INTEGER NOT NULL DEFAULT 0,
                due TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_captures_date ON captures(date)")


def _to_dict(row) -> dict:
    return {**dict(row), "done": bool(row["done"])}


def _flatten(text: str) -> str:
    flat = " ".join(text.split())
    if not flat:
        raise ValueError("empty capture")
    return flat


def append_capture(local_dt: datetime, text: str, due: str | None = None) -> str:
    """Add one capture to its day and return its id. `due` is an optional
    "YYYY-MM-DD". Raises ValueError on empty text."""
    flat = _flatten(text)
    capture_id = uuid.uuid4().hex[:8]
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO captures (id, date, time, text, due) VALUES (?, ?, ?, ?, ?)",
            (capture_id, f"{local_dt:%Y-%m-%d}", f"{local_dt:%H:%M}", flat, due or None),
        )
    return capture_id


def read_captures(date_str: str) -> list[dict]:
    """Captures for one day, oldest first: id, time ("HH:MM"), text, done, due."""
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM captures WHERE date = ? ORDER BY time, rowid", (date_str,)
        ).fetchall()
    return [_to_dict(row) for row in rows]


def open_captures(up_to: str) -> list[dict]:
    """Every unticked capture from any day up to and including `up_to`
    ("YYYY-MM-DD"), oldest day first, each with its "date". Unticked
    captures roll forward until they are ticked off or deleted."""
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS}, date FROM captures WHERE done = 0 AND date <= ? ORDER BY date, time, rowid",
            (up_to,),
        ).fetchall()
    return [_to_dict(row) for row in rows]


def _get(conn, date_str: str, capture_id: str) -> dict | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM captures WHERE date = ? AND id = ?", (date_str, capture_id)
    ).fetchone()
    return _to_dict(row) if row else None


def update_capture(
    date_str: str, capture_id: str, *, text: str | None = None, done: bool | None = None, due: str | None = None
) -> dict | None:
    """Change one capture's text, tick state and/or due day ("" clears it);
    returns the updated capture, or None when that day or id doesn't exist.
    Raises ValueError on empty replacement text."""
    changes: dict = {}
    if text is not None:
        changes["text"] = _flatten(text)
    if done is not None:
        changes["done"] = int(done)
    if due is not None:
        changes["due"] = due or None
    with db.connect() as conn:
        if changes:
            conn.execute(
                f"UPDATE captures SET {', '.join(f'{c} = ?' for c in changes)} WHERE date = ? AND id = ?",
                (*changes.values(), date_str, capture_id),
            )
        return _get(conn, date_str, capture_id)


def delete_capture(date_str: str, capture_id: str) -> dict | None:
    """Remove one capture; returns what was removed, or None when that day or
    id doesn't exist."""
    with db.connect() as conn:
        removed = _get(conn, date_str, capture_id)
        conn.execute("DELETE FROM captures WHERE date = ? AND id = ?", (date_str, capture_id))
    return removed


def dates() -> set[str]:
    """Every day that has a capture."""
    with db.connect() as conn:
        return {row["date"] for row in conn.execute("SELECT DISTINCT date FROM captures")}

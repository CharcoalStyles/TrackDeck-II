"""
utils/reviews.py
-----------------
Saved messages worth looking back on, written by jobs/evening.py (daily
commentary) and jobs/reviews.py (weekly, monthly). One row per period, keyed
"YYYY-MM-DD", "YYYY-Www" (ISO week) or "YYYY-MM"; re-running a job for the
same period overwrites its row.
"""
from __future__ import annotations

import time
from datetime import date

from utils import db

KINDS = ("daily", "weekly", "monthly")


def init_db() -> None:
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reviews (
                kind TEXT NOT NULL,
                period TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (kind, period)
            )
            """
        )


def period_key(kind: str, day: date) -> str:
    if kind == "daily":
        return day.isoformat()
    if kind == "weekly":
        iso = day.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    if kind == "monthly":
        return f"{day.year}-{day.month:02d}"
    raise ValueError(f"unknown review kind: {kind}")


def write_review(kind: str, key: str, title: str, body: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"unknown review kind: {kind}")
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO reviews (kind, period, title, body, created_at) VALUES (?, ?, ?, ?, ?)",
            (kind, key, title, body.strip(), int(time.time())),
        )


def read_review_body(kind: str, key: str) -> str | None:
    with db.connect() as conn:
        row = conn.execute("SELECT body FROM reviews WHERE kind = ? AND period = ?", (kind, key)).fetchone()
    return (row["body"] or None) if row else None


def list_reviews(kind: str) -> list[dict]:
    """Every saved review of one kind, newest period first: period, title, body."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT period, title, body FROM reviews WHERE kind = ? ORDER BY period DESC", (kind,)
        ).fetchall()
    return [dict(row) for row in rows]

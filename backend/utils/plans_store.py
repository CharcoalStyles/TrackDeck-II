"""
utils/plans_store.py
---------------------
Day plans: the tasks and fixed blocks a schedule is built from, the generated
schedule, and the end-of-day reflection. One `plans` row per local day
("YYYY-MM-DD"), with its tasks and fixed blocks in their own tables. (The
check-in feature's `day_plans` table, utils/checkins_store.py, is unrelated.)

Tasks and fixed blocks are only ever added with a single INSERT, so the
same-turn concurrent tool calls LangGraph makes can't lose one.
"""
from __future__ import annotations

from typing import Optional

from utils import db
from utils.planning import REFLECTION_FIELDS

_REFLECTION_KEYS = [key for key, _ in REFLECTION_FIELDS]


def init_db() -> None:
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS plans (
                date TEXT PRIMARY KEY,
                schedule TEXT,
                energy_rating TEXT,
                what_worked_well TEXT,
                what_had_friction TEXT,
                adjustments TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS plan_tasks (
                id INTEGER PRIMARY KEY,
                date TEXT NOT NULL,
                task TEXT NOT NULL,
                minutes INTEGER NOT NULL,
                after TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS plan_fixed_blocks (
                id INTEGER PRIMARY KEY,
                date TEXT NOT NULL,
                name TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL
            )
            """
        )


def _ensure_plan(conn, date_str: str) -> None:
    conn.execute("INSERT OR IGNORE INTO plans (date) VALUES (?)", (date_str,))


def add_tasks(date_str: str, tasks: list[tuple[str, int, Optional[str]]]) -> None:
    """Append (task, minutes, label of the task it must follow or None)."""
    with db.connect() as conn:
        _ensure_plan(conn, date_str)
        conn.executemany(
            "INSERT INTO plan_tasks (date, task, minutes, after) VALUES (?, ?, ?, ?)",
            [(date_str, *task) for task in tasks],
        )


def list_tasks(date_str: str) -> list[dict]:
    """The day's tasks in the order they were added: task, minutes, after."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT task, minutes, after FROM plan_tasks WHERE date = ? ORDER BY id", (date_str,)
        ).fetchall()
    return [dict(row) for row in rows]


def add_fixed_blocks(date_str: str, blocks: list[tuple[str, str, str]]) -> None:
    """Append (name, start "HH:MM", end "HH:MM")."""
    with db.connect() as conn:
        _ensure_plan(conn, date_str)
        conn.executemany(
            "INSERT INTO plan_fixed_blocks (date, name, start_time, end_time) VALUES (?, ?, ?, ?)",
            [(date_str, *block) for block in blocks],
        )


def list_fixed_blocks(date_str: str) -> list[tuple[str, str, str]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT name, start_time, end_time FROM plan_fixed_blocks WHERE date = ? ORDER BY id", (date_str,)
        ).fetchall()
    return [tuple(row) for row in rows]


def save_schedule(date_str: str, schedule: str) -> None:
    with db.connect() as conn:
        _ensure_plan(conn, date_str)
        conn.execute("UPDATE plans SET schedule = ? WHERE date = ?", (schedule, date_str))


def save_reflection(date_str: str, values: dict[str, Optional[str]]) -> None:
    """Replace all of the day's reflection fields (utils/planning.py's
    REFLECTION_FIELDS); a missing or blank one is cleared."""
    with db.connect() as conn:
        _ensure_plan(conn, date_str)
        conn.execute(
            f"UPDATE plans SET {', '.join(f'{key} = ?' for key in _REFLECTION_KEYS)} WHERE date = ?",
            (*((values.get(key) or "").strip() or None for key in _REFLECTION_KEYS), date_str),
        )


def get_plan(date_str: str) -> Optional[dict]:
    """date, schedule and the reflection fields, or None for an unplanned day."""
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM plans WHERE date = ?", (date_str,)).fetchone()
    return dict(row) if row else None


def list_plans() -> list[dict]:
    """Every planned day, most recent first."""
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM plans ORDER BY date DESC").fetchall()
    return [dict(row) for row in rows]

"""
utils/mail_store.py
-------------------
What jobs/mail_ingest.py remembers about email. Four tables in app.db:

mail_accounts  per account: how far it has been read (an opaque cursor, see
               utils/mail_sources.py), how the last check went and, for
               Outlook.com, the sign-in token.
mail_seen      every message looked at, what came of it and why (`detail`, JSON,
               shown on the Email page). `body` is the text the model reads;
               it is dropped a month after the email was dealt with.
mail_problems  what went wrong and when: a mailbox, the model or the calendar
               not answering. The same thing over and over is one row.
mail_events    every event found, keyed by what identifies the booking
               (`source_key`), so a later update or cancellation finds it.
               'pending' rows are the review queue. The id is also the secret
               in the push's link, so it is random.

Plain blocking sqlite3, like the other stores.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Optional

from utils import db

KEEP_BODY_SECONDS = 30 * 24 * 60 * 60
KEEP_PROBLEMS_SECONDS = 90 * 24 * 60 * 60

_EVENT_FIELDS = (
    "account", "message_id", "source_key", "action", "status", "origin", "title", "start", "end", "all_day",
    "location", "quote", "time_guessed", "type", "ics", "calendar_uid", "sequence", "sender", "subject", "link",
)


def init_db() -> None:
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mail_accounts (
                account TEXT PRIMARY KEY,
                cursor TEXT,
                token TEXT,
                last_checked INTEGER,
                last_ok INTEGER,
                error TEXT,
                failures INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mail_seen (
                account TEXT NOT NULL,
                message_id TEXT NOT NULL,
                received_at INTEGER NOT NULL,
                sender TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                link TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '{}',
                body TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                handled_at INTEGER NOT NULL,
                PRIMARY KEY (account, message_id)
            )
            """
        )
        # Made by the first version of this table, before it kept reasons.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(mail_seen)")}
        if "detail" not in columns:
            conn.execute("ALTER TABLE mail_seen ADD COLUMN detail TEXT NOT NULL DEFAULT '{}'")
            conn.execute("ALTER TABLE mail_seen ADD COLUMN handled_at INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE mail_seen SET handled_at = received_at")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mail_seen_received ON mail_seen(received_at)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mail_problems (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                message TEXT NOT NULL,
                first_at INTEGER NOT NULL,
                last_at INTEGER NOT NULL,
                times INTEGER NOT NULL DEFAULT 1,
                solved_at INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mail_events (
                id TEXT PRIMARY KEY,
                account TEXT NOT NULL,
                message_id TEXT NOT NULL,
                source_key TEXT NOT NULL,
                action TEXT NOT NULL,
                status TEXT NOT NULL,
                origin TEXT NOT NULL,
                title TEXT NOT NULL,
                start TEXT NOT NULL,
                end TEXT NOT NULL,
                all_day INTEGER NOT NULL DEFAULT 0,
                location TEXT NOT NULL DEFAULT '',
                quote TEXT NOT NULL DEFAULT '',
                time_guessed INTEGER NOT NULL DEFAULT 0,
                type TEXT,
                ics TEXT NOT NULL,
                calendar_uid TEXT NOT NULL,
                sequence INTEGER NOT NULL DEFAULT 0,
                sender TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                link TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                decided_at INTEGER
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mail_events_key ON mail_events(source_key)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mail_events_status ON mail_events(status)")


# --- accounts ---------------------------------------------------------------

def get_account(account: str) -> dict:
    with db.connect() as conn:
        conn.execute("INSERT OR IGNORE INTO mail_accounts (account) VALUES (?)", (account,))
        return dict(conn.execute("SELECT * FROM mail_accounts WHERE account = ?", (account,)).fetchone())


def _set_account(account: str, **values) -> None:
    get_account(account)
    with db.connect() as conn:
        conn.execute(
            f"UPDATE mail_accounts SET {', '.join(f'{k} = ?' for k in values)} WHERE account = ?",
            (*values.values(), account),
        )


def set_cursor(account: str, cursor: str) -> None:
    _set_account(account, cursor=cursor)


def set_token(account: str, token: Optional[str]) -> None:
    _set_account(account, token=token)


def forget_account(account: str) -> None:
    """Signed out: the token and the reading position go, what was found stays."""
    _set_account(account, token=None, cursor=None, error=None, failures=0, last_checked=None, last_ok=None)


def note_success(account: str) -> None:
    now = int(time.time())
    _set_account(account, last_checked=now, last_ok=now, error=None, failures=0)


def note_failure(account: str, error: str) -> int:
    """Returns how many checks in a row have failed."""
    failures = get_account(account)["failures"] + 1
    _set_account(account, last_checked=int(time.time()), error=error, failures=failures)
    return failures


# --- messages ---------------------------------------------------------------

def is_seen(account: str, message_id: str) -> bool:
    with db.connect() as conn:
        return conn.execute(
            "SELECT 1 FROM mail_seen WHERE account = ? AND message_id = ?", (account, message_id)
        ).fetchone() is not None


def record_seen(
    account: str, message_id: str, outcome: str, *, received_at: int, sender: str = "", subject: str = "",
    link: str = "", body: Optional[str] = None, detail: Optional[dict] = None,
) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO mail_seen (account, message_id, received_at, sender, subject, link, outcome, "
            "body, detail, handled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (account, message_id, received_at, sender, subject, link, outcome, body, json.dumps(detail or {}),
             int(time.time())),
        )


def list_waiting(limit: int) -> list[dict]:
    """Messages waiting for the model, oldest first."""
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM mail_seen WHERE outcome = 'waiting' ORDER BY received_at LIMIT ?", (limit,)
        ).fetchall()]


def count_waiting() -> int:
    with db.connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM mail_seen WHERE outcome = 'waiting'").fetchone()[0]


def update_detail(account: str, message_id: str, **values) -> None:
    """Adds to what is known about how a message was dealt with."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT detail FROM mail_seen WHERE account = ? AND message_id = ?", (account, message_id)
        ).fetchone()
        conn.execute(
            "UPDATE mail_seen SET detail = ? WHERE account = ? AND message_id = ?",
            (json.dumps({**json.loads(row["detail"]), **values}), account, message_id),
        )


def finish_waiting(account: str, message_id: str, outcome: str, **detail) -> None:
    update_detail(account, message_id, **detail)
    with db.connect() as conn:
        conn.execute(
            "UPDATE mail_seen SET outcome = ?, handled_at = ? WHERE account = ? AND message_id = ?",
            (outcome, int(time.time()), account, message_id),
        )


def note_attempt(account: str, message_id: str, error: str) -> int:
    """Counts one failed model read; returns the total."""
    update_detail(account, message_id, error=error)
    with db.connect() as conn:
        conn.execute(
            "UPDATE mail_seen SET attempts = attempts + 1 WHERE account = ? AND message_id = ?", (account, message_id)
        )
        return conn.execute(
            "SELECT attempts FROM mail_seen WHERE account = ? AND message_id = ?", (account, message_id)
        ).fetchone()[0]


def list_seen(outcomes: tuple[str, ...] = (), limit: int = 50, offset: int = 0) -> list[dict]:
    """Messages looked at, newest first; all of them if no outcomes are named."""
    where = f"WHERE outcome IN ({', '.join('?' * len(outcomes))}) " if outcomes else ""
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM mail_seen {where}ORDER BY received_at DESC, rowid DESC LIMIT ? OFFSET ?",
            (*outcomes, limit, offset),
        ).fetchall()
    return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]


def count_seen() -> dict[str, int]:
    """Outcome -> how many messages."""
    with db.connect() as conn:
        return {r[0]: r[1] for r in conn.execute("SELECT outcome, COUNT(*) FROM mail_seen GROUP BY outcome")}


def prune() -> None:
    now = int(time.time())
    with db.connect() as conn:
        conn.execute("UPDATE mail_seen SET body = NULL WHERE body IS NOT NULL AND outcome != 'waiting' "
                     "AND handled_at < ?", (now - KEEP_BODY_SECONDS,))
        conn.execute("DELETE FROM mail_problems WHERE last_at < ?", (now - KEEP_PROBLEMS_SECONDS,))


# --- problems ---------------------------------------------------------------

def note_problem(source: str, message: str) -> None:
    now = int(time.time())
    with db.connect() as conn:
        repeated = conn.execute(
            "UPDATE mail_problems SET last_at = ?, times = times + 1 "
            "WHERE source = ? AND message = ? AND solved_at IS NULL", (now, source, message),
        ).rowcount
        if not repeated:
            conn.execute("INSERT INTO mail_problems (source, message, first_at, last_at) VALUES (?, ?, ?, ?)",
                         (source, message, now, now))


def solve_problems(source: str) -> None:
    """The source answered, so whatever was wrong with it is over."""
    with db.connect() as conn:
        conn.execute("UPDATE mail_problems SET solved_at = ? WHERE source = ? AND solved_at IS NULL",
                     (int(time.time()), source))


def list_problems(limit: int = 20) -> list[dict]:
    """Ongoing ones first, then the latest."""
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM mail_problems ORDER BY solved_at IS NOT NULL, last_at DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()]


# --- events -----------------------------------------------------------------

def _event(row) -> dict:
    return {**dict(row), "all_day": bool(row["all_day"]), "time_guessed": bool(row["time_guessed"])}


def add_event(**fields) -> str:
    event_id = uuid.uuid4().hex
    values = {name: fields[name] for name in _EVENT_FIELDS if name in fields}
    now = int(time.time())
    with db.connect() as conn:
        conn.execute(
            f"INSERT INTO mail_events (id, created_at, decided_at, {', '.join(values)}) "
            f"VALUES (?, ?, ?, {', '.join('?' * len(values))})",
            (event_id, now, None if fields["status"] == "pending" else now, *values.values()),
        )
    return event_id


def update_event(event_id: str, **fields) -> None:
    with db.connect() as conn:
        conn.execute(
            f"UPDATE mail_events SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
            (*fields.values(), event_id),
        )


def decide(event_id: str, status: str) -> None:
    update_event(event_id, status=status, decided_at=int(time.time()))


def get_event(event_id: str) -> Optional[dict]:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM mail_events WHERE id = ?", (event_id,)).fetchone()
        return _event(row) if row else None


def find_by_key(source_key: str, action: str = "add") -> Optional[dict]:
    """The latest event found for this booking."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM mail_events WHERE source_key = ? AND action = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (source_key, action),
        ).fetchone()
        return _event(row) if row else None


def list_events(*statuses: str, action: Optional[str] = None, since: int = 0) -> list[dict]:
    """Soonest first. `since` is by when the event was found or decided."""
    query = f"SELECT * FROM mail_events WHERE status IN ({', '.join('?' * len(statuses))}) " \
            "AND COALESCE(decided_at, created_at) >= ?"
    values: list = [*statuses, since]
    if action:
        query += " AND action = ?"
        values.append(action)
    with db.connect() as conn:
        return [_event(r) for r in conn.execute(query + " ORDER BY start, rowid", values).fetchall()]

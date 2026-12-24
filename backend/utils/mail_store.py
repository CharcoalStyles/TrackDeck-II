"""
utils/mail_store.py
-------------------
What jobs/mail_ingest.py remembers about email. Three tables in app.db:

mail_accounts  per account: how far it has been read (an opaque cursor, see
               utils/mail_sources.py), how the last check went and, for
               Outlook.com, the sign-in token.
mail_seen      every message looked at and what came of it. A message waiting
               for the model keeps its text in `body` until it is read.
mail_events    every event found, keyed by what identifies the booking
               (`source_key`), so a later update or cancellation finds it.
               'pending' rows are the review queue. The id is also the secret
               in the push's link, so it is random.

Plain blocking sqlite3, like the other stores.
"""
from __future__ import annotations

import time
import uuid
from typing import Optional

from utils import db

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
                body TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (account, message_id)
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
    link: str = "", body: Optional[str] = None,
) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO mail_seen (account, message_id, received_at, sender, subject, link, outcome, body) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (account, message_id, received_at, sender, subject, link, outcome, body),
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


def list_failed(since: int) -> list[dict]:
    """Emails nothing could be made of, newest first."""
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT account, sender, subject, link, received_at FROM mail_seen "
            "WHERE outcome = 'failed' AND received_at >= ? ORDER BY received_at DESC", (since,)
        ).fetchall()]


def finish_waiting(account: str, message_id: str, outcome: str) -> None:
    with db.connect() as conn:
        conn.execute(
            "UPDATE mail_seen SET outcome = ?, body = NULL WHERE account = ? AND message_id = ?",
            (outcome, account, message_id),
        )


def note_attempt(account: str, message_id: str) -> int:
    """Counts one failed model read; returns the total."""
    with db.connect() as conn:
        conn.execute(
            "UPDATE mail_seen SET attempts = attempts + 1 WHERE account = ? AND message_id = ?", (account, message_id)
        )
        return conn.execute(
            "SELECT attempts FROM mail_seen WHERE account = ? AND message_id = ?", (account, message_id)
        ).fetchone()[0]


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

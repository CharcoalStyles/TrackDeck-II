"""
utils/db.py
-----------
The app's one database, data/app.db: captures, check-ins, day plans, reviews,
reminders, event alarms, settings, the task library, alert-sound metadata, device state and
errors, and the writer log, each owned by one store module. LangGraph's thread
checkpoints stay in their own memory.db because they are disposable
(reset_knowledge.sh deletes that file).

Plain stdlib sqlite3 with blocking calls: async call sites wrap the store
functions in asyncio.to_thread.
"""
from __future__ import annotations

import sqlite3

# Relative to the working directory, so local dev and Docker both land in data/.
DB_PATH = "data/app.db"


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

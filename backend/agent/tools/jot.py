"""
agent/tools/jot.py
--------------------
jot_note: save what the user just said as a line in today's capture
list. Takes no arguments on purpose — the app stores the user's raw
message (handed over through the run config), so a small tool model can't
paraphrase, truncate or invent the text; its only job is to choose this tool.
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agent.settings import settings
from utils import captures_store, due_dates, event_log


def save_capture(text: str, source: str, via: str, due: str | None = None) -> dict:
    """Append `text` to today's captures and log its provenance. `via` says
    how it got there: "tool" (the model chose jot_note), "fallback" (a
    one-shot turn where no tool was chosen) or "form" (the dashboard). The
    due day is `due` when given, else whatever the text itself says."""
    now = datetime.now(settings.zoneinfo())
    if not due:
        found = due_dates.find_due(text, now.date())
        due = found.isoformat() if found else None
    capture_id = captures_store.append_capture(now, text, due)
    flat = " ".join(text.split())
    event_log.log_event(
        "capture", capture_id=capture_id, source=source, via=via, text=flat, due=due,
        origin_interaction_id=event_log.current_interaction_id(),
    )
    event_log.note_artifact("capture", capture_id, "create", log=False, text=flat)
    return {"id": capture_id, "time": f"{now:%H:%M}", "text": flat, "done": False, "due": due}


def saved_reply(capture: dict) -> str:
    if not capture["due"]:
        return "Saved to today's captures."
    today = datetime.now(settings.zoneinfo()).date()
    return f"Saved to today's captures, due {due_dates.human(date.fromisoformat(capture['due']), today)}."


@tool
def jot_note(config: RunnableConfig) -> str:
    """Save the user's message as a quick note on today's capture list.
    Use it when they want something remembered or written down — a thought,
    an idea, something to do later or by some day with no clock time ("pick up
    nappies before the end of the week"), "note that...", "remember to..." —
    and it is not a calendar event, a timed reminder or a timer. Takes no
    arguments: the app saves their exact words and works out the due day."""
    cfg = (config or {}).get("configurable", {})
    text = str(cfg.get("user_text") or "").strip()
    if not text:
        return "Error: there was no message to save."
    try:
        capture = save_capture(text, source=str(cfg.get("source") or "unknown"), via="tool")
    except sqlite3.Error as e:
        return f"Error: could not save the note ({e})."
    return saved_reply(capture)

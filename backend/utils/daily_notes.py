"""
utils/daily_notes.py
----------------------
Vault capture list: one markdown file per local day at
Daily Notes/YYYY-MM-DD.md, one checklist line per capture:

    - [ ] 14:32 text of the capture ^a1b2c3d4
    - [ ] 14:40 pick up nappies by Friday 📅 2026-12-25 ^e5f6a7b8

The optional 📅 date is the day it is due (utils/due_dates.py), in the format
Obsidian's Tasks plugin uses.

Flat append only. Captures are single lines (newlines in the raw text are
folded to spaces), so a line's structure can't be broken by what was said.
The trailing ^id is an Obsidian block id, which also lets the dashboard tick
a capture off or convert it later.
"""
from __future__ import annotations

import re
import threading
from datetime import date, datetime
from pathlib import Path

from utils import vault

DAILY_NOTES_DIRNAME = "Daily Notes"
_lock = threading.Lock()
_LINE_RE = re.compile(r"^- \[( |x)\] (\d{2}:\d{2}) (.*?)(?: 📅 (\d{4}-\d{2}-\d{2}))? \^(\w+)\s*$")


def daily_notes_file(date_str: str) -> Path:
    return vault.vault_root() / DAILY_NOTES_DIRNAME / f"{date_str}.md"


def _parse_line(raw: str) -> dict | None:
    m = _LINE_RE.match(raw)
    if not m:
        return None
    text, due = m[3], m[4]
    if due:
        try:
            date.fromisoformat(due)
        except ValueError:  # hand-typed in the vault; keep it as text
            text, due = f"{text} 📅 {due}", None
    return {"id": m[5], "time": m[2], "text": text, "done": m[1] == "x", "due": due}


def _format_line(c: dict) -> str:
    due = f" 📅 {c['due']}" if c["due"] else ""
    return f"- [{'x' if c['done'] else ' '}] {c['time']} {c['text']}{due} ^{c['id']}"


def append_capture(local_dt: datetime, text: str, due: str | None = None) -> str:
    """Add one capture to its day's file (created on first use) and return
    its id. `due` is an optional "YYYY-MM-DD". Raises ValueError on empty text."""
    flat = " ".join(text.split())
    if not flat:
        raise ValueError("empty capture")
    capture_id = vault.generate_id()
    date_str = f"{local_dt:%Y-%m-%d}"
    path = daily_notes_file(date_str)
    line = _format_line({"id": capture_id, "time": f"{local_dt:%H:%M}", "text": flat, "done": False, "due": due})
    with _lock:
        if path.exists():
            content = path.read_text(encoding="utf-8")
        else:
            content = (
                f"---\ntype: daily-notes\ndate: {date_str}\n---\n\n"
                f"# Daily Notes — {local_dt:%A} {local_dt.day} {local_dt:%B %Y}\n"
            )
        has_captures = any(_LINE_RE.match(raw) for raw in content.splitlines())
        sep = "\n" if has_captures else "\n\n"
        vault.write_note_atomic(path, content.rstrip("\n") + sep + line + "\n")
    return capture_id


def read_captures(date_str: str) -> list[dict]:
    """Captures for one day, in file order: id, time ("HH:MM"), text, done, due."""
    path = daily_notes_file(date_str)
    if not path.exists():
        return []
    return [c for raw in path.read_text(encoding="utf-8").splitlines() if (c := _parse_line(raw))]


def open_captures(up_to: str) -> list[dict]:
    """Every unticked capture from any day up to and including `up_to`
    ("YYYY-MM-DD"), oldest day first, each with its "date". Unticked
    captures roll forward until they are ticked off or deleted."""
    folder = vault.vault_root() / DAILY_NOTES_DIRNAME
    if not folder.exists():
        return []
    out = []
    for path in sorted(folder.glob("????-??-??.md")):
        if path.stem <= up_to:
            out.extend({**c, "date": path.stem} for c in read_captures(path.stem) if not c["done"])
    return out


def update_capture(
    date_str: str, capture_id: str, *, text: str | None = None, done: bool | None = None, due: str | None = None
) -> dict | None:
    """Change one capture's text, tick state and/or due day ("" clears it) in place; returns the
    updated capture, or None when that day or id doesn't exist. Raises
    ValueError on empty replacement text."""
    flat = None
    if text is not None:
        flat = " ".join(text.split())
        if not flat:
            raise ValueError("empty capture")
    path = daily_notes_file(date_str)
    with _lock:
        if not path.exists():
            return None
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, raw in enumerate(lines):
            c = _parse_line(raw)
            if not c or c["id"] != capture_id:
                continue
            if done is not None:
                c["done"] = done
            if flat is not None:
                c["text"] = flat
            if due is not None:
                c["due"] = due or None
            lines[i] = _format_line(c)
            vault.write_note_atomic(path, "\n".join(lines) + "\n")
            return c
    return None


def delete_capture(date_str: str, capture_id: str) -> dict | None:
    """Remove one capture's line; returns what was removed, or None when that
    day or id doesn't exist."""
    path = daily_notes_file(date_str)
    with _lock:
        if not path.exists():
            return None
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, raw in enumerate(lines):
            c = _parse_line(raw)
            if c and c["id"] == capture_id:
                del lines[i]
                vault.write_note_atomic(path, "\n".join(lines) + "\n")
                return c
    return None

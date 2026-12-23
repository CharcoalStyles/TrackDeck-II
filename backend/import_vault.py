"""
import_vault.py
----------------
One-off: copy the notes TrackDeck used to keep in its Obsidian vault folder
into app.db. Only reads the folder; safe to run again (anything already in the
database is left as it is). Run from backend/, or in the container's /app:

    uv run python import_vault.py [vault folder, default data/vault]
"""
from __future__ import annotations

import re
import sys
from datetime import date, datetime
from pathlib import Path

from agent.settings import apply_persisted, settings
from utils import captures_store, checkins_store, db, plans_store, reviews, settings_store
from utils.planning import REFLECTION_FIELDS

DAY_FILE = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].md"

CAPTURE = re.compile(r"^- \[([ xX])\] (\d{2}:\d{2}) (.*?)(?: 📅 (\d{4}-\d{2}-\d{2}))? \^(\w+)\s*$")
CHECKIN_ID = re.compile(r"<!-- ci:([\w-]+) -->")
TASK = re.compile(r"^- \[ \] (?:Task\s*\d+:\s*)?(.+?)\s*[-—]+\s*Est:?\s*(\d+)\s*min\w*(?:\s*[-—]+\s*after\s+(\S.*?))?\s*$", re.I)
FIXED_BLOCK = re.compile(r"^- \[ \] (.+?)\s*[-—]+\s*(\d{1,2}:\d{2})\s*to\s*(\d{1,2}:\d{2})\s*$", re.I)
SCHEDULE_LINE = re.compile(r"^- \[[ xX]\] (?:Block: (\S+) (.*)|Break: (\S+))$")
REFLECTION = re.compile(r"^- \*\*([^*]+)\*\*:\s*(.*)$")


def body_of(path: Path) -> str:
    """The file's text without its frontmatter block."""
    text = path.read_text(encoding="utf-8")
    if text.startswith("---\n"):
        text = text[4:].partition("\n---\n")[2]
    return text.strip()


def sections(body: str) -> dict[str, list[str]]:
    """"## Heading" -> the lines under it."""
    found: dict[str, list[str]] = {}
    lines: list[str] = []
    for line in body.splitlines():
        if line.startswith("## "):
            lines = found.setdefault(line[3:].strip().lower(), [])
        else:
            lines.append(line)
    return found


def import_captures(conn, path: Path) -> tuple[int, list[str]]:
    added, unread = 0, []
    for line in body_of(path).splitlines():
        match = CAPTURE.match(line)
        if not match:
            if line.strip() and not line.startswith("# "):
                unread.append(line)
            continue
        done, time, text, due, capture_id = match.groups()
        try:
            if due:
                date.fromisoformat(due)
        except ValueError:
            text, due = f"{text} {due}", None
        added += conn.execute(
            "INSERT OR IGNORE INTO captures (id, date, time, text, done, due) VALUES (?, ?, ?, ?, ?, ?)",
            (capture_id, path.stem, time, text, int(done != " "), due),
        ).rowcount
    return added, unread


def import_checkins(conn, path: Path) -> int:
    """Answers only: the checkins table already has when each one fired. A
    check-in that table doesn't know (a database started afresh) is added."""
    added = 0
    for section in re.split(r"^## ", body_of(path), flags=re.M)[1:]:
        head, _, rest = section.partition("\n")
        lines = rest.splitlines()
        answer = "\n".join(line[1:].removeprefix(" ") for line in lines if line.startswith(">")).strip()
        time, _, status = head.partition(" · ")
        if status.strip() != "answered" or not answer:
            continue
        prompt = next((line[len("**Prompt:** "):] for line in lines if line.startswith("**Prompt:** ")), "")
        found = CHECKIN_ID.search(rest)
        checkin_id = found[1] if found else f"vault-{path.stem}-{time}"
        fired = int(
            datetime.fromisoformat(f"{path.stem} {time.strip()}").replace(tzinfo=settings.zoneinfo()).timestamp()
        )
        added += conn.execute(
            "INSERT OR IGNORE INTO checkins (id, category, prompt_text, scheduled_at, fired_at, status, "
            "resolved_at, created_at, answer) VALUES (?, 'low', ?, ?, ?, 'answered', ?, ?, ?)",
            (checkin_id, prompt, fired, fired, fired, fired, answer),
        ).rowcount or conn.execute(
            "UPDATE checkins SET answer = ? WHERE id = ? AND status = 'answered' AND answer IS NULL",
            (answer, checkin_id),
        ).rowcount
    return added


def import_review(conn, kind: str, path: Path) -> int:
    title, body = path.stem, body_of(path)
    if body.startswith("# "):
        heading, _, body = body.partition("\n")
        title = heading[2:].strip()
    return conn.execute(
        "INSERT OR IGNORE INTO reviews (kind, period, title, body, created_at) VALUES (?, ?, ?, ?, ?)",
        (kind, path.stem, title, body.strip(), int(path.stat().st_mtime)),
    ).rowcount


def import_plan(conn, path: Path) -> int:
    day = path.stem.removeprefix("planning-")
    if conn.execute("SELECT 1 FROM plans WHERE date = ?", (day,)).fetchone():
        return 0
    note = sections(body_of(path))
    schedule = []
    for line in note.get("generated schedule & sprints", []):
        match = SCHEDULE_LINE.match(line)
        if match:
            line = f"{match[1]} {match[2]}" if match[1] else f"{match[3]} Break"
        schedule.append(line.replace("**", ""))

    keys = {label.lower(): key for key, label in REFLECTION_FIELDS}
    reflection = {key: "" for key in keys.values()}
    current = None
    for line in note.get("end of day reflection", []):
        match = REFLECTION.match(line)
        if match:
            current = keys.get(match[1].strip().lower())
            line = match[2]
        if current:  # an answer can run over several lines
            reflection[current] += line + "\n"

    conn.execute(
        f"INSERT INTO plans (date, schedule, {', '.join(reflection)}) VALUES (?, ?, ?, ?, ?, ?)",
        (day, "\n".join(schedule).strip() or None, *(text.strip() or None for text in reflection.values())),
    )
    for line in note.get("tasks", []):
        if match := TASK.match(line):
            conn.execute("INSERT INTO plan_tasks (date, task, minutes, after) VALUES (?, ?, ?, ?)", (day, *match.groups()))
    for line in note.get("fixed blocks", []):
        if match := FIXED_BLOCK.match(line):
            conn.execute(
                "INSERT INTO plan_fixed_blocks (date, name, start_time, end_time) VALUES (?, ?, ?, ?)",
                (day, *match.groups()),
            )
    return 1


def import_vault(root: Path) -> dict[str, int]:
    for store in (settings_store, captures_store, checkins_store, plans_store, reviews):
        store.init_db()
    apply_persisted(settings_store.load_all())  # for the timezone
    counts = dict.fromkeys(("captures", "check-in answers", "day plans", "reviews"), 0)
    with db.connect() as conn:  # one transaction: all of it or none
        for path in sorted((root / "Daily Notes").glob(DAY_FILE)):
            added, unread = import_captures(conn, path)
            counts["captures"] += added
            for line in unread:
                print(f"Not a capture, left out ({path.name}): {line}")
        for path in sorted((root / "Check-ins").glob(DAY_FILE)):
            counts["check-in answers"] += import_checkins(conn, path)
        for path in sorted(root.glob(f"planning-{DAY_FILE}")):
            counts["day plans"] += import_plan(conn, path)
        for kind, pattern in (
            ("daily", DAY_FILE), ("weekly", "[0-9][0-9][0-9][0-9]-W[0-9][0-9].md"), ("monthly", "[0-9][0-9][0-9][0-9]-[0-9][0-9].md"),
        ):
            for path in sorted((root / "Reviews" / kind.capitalize()).glob(pattern)):
                counts["reviews"] += import_review(conn, kind, path)
    return counts


if __name__ == "__main__":
    folder = Path(sys.argv[1] if len(sys.argv) > 1 else "data/vault")
    if not folder.is_dir():
        sys.exit(f"No folder at {folder}")
    if not Path("data").is_dir():
        sys.exit("Run this from backend/ (or /app in the container), where data/ is")
    print("Imported " + ", ".join(f"{n} {what}" for what, n in import_vault(folder).items()) + ".")

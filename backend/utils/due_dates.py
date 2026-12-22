"""
utils/due_dates.py
------------------
Finds the day a capture is due in the user's own words: "pick up nappies
before the end of the week", "send the form by Friday". Plain code rather
than a tool argument, because the small tool model gets dates wrong and
jot_note deliberately takes no arguments.

Only a phrase that clearly sets a deadline ("by", "before", "due",
"sometime this week") counts; a bare "Friday" in a note does not.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
# No "wed", "sat" or "sun": too often ordinary words.
_DAY = r"(?P<day>mon(?:day)?|tue(?:s(?:day)?)?|wednesday|thu(?:rs(?:day)?)?|fri(?:day)?|saturday|sunday)"
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_CUE = r"\b(?P<cue>by|before|due(?:\s+(?:by|on))?)\s+(?:(?:about\s+)?\d{1,2}(?:[:.]\d{2})?\s*(?:[ap]\.?m\.?)?\s+(?:on\s+)?)?"

_CUED = [
    ("end_week", rf"{_CUE}(?:the\s+)?end\s+of\s+(?:the|this)\s+week\b"),
    ("end_month", rf"{_CUE}(?:the\s+)?end\s+of\s+(?:the|this)\s+month\b"),
    ("weekend", rf"{_CUE}(?:the|this)\s+weekend\b"),
    ("tomorrow", rf"{_CUE}tomorrow\b"),
    ("today", rf"{_CUE}(?:today|tonight|this\s+(?:morning|afternoon|arvo|evening)|the\s+end\s+of\s+the\s+day)\b"),
    ("iso", rf"{_CUE}(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})\b"),
    # Tried before the weekday, so "by Friday 8 January" uses the date.
    ("dom_month", rf"{_CUE}(?:the\s+)?(?:{_DAY},?\s+(?:the\s+)?)?(?P<dom>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<month>{_MONTH})\b"),
    ("month_dom", rf"{_CUE}(?:{_DAY},?\s+)?(?P<month>{_MONTH})\s+(?:the\s+)?(?P<dom>\d{{1,2}})(?:st|nd|rd|th)?\b"),
    ("dom", rf"{_CUE}(?:{_DAY}\s+)?the\s+(?P<dom>\d{{1,2}})(?:st|nd|rd|th)\b"),
    ("next_day", rf"{_CUE}next\s+{_DAY}\b"),
    ("day", rf"{_CUE}(?:this\s+)?{_DAY}\b"),
    ("end_week", r"\bsome\s?time\s+this\s+week\b"),
    ("end_month", r"\bsome\s?time\s+this\s+month\b"),
]
_PATTERNS = [(kind, re.compile(p, re.IGNORECASE)) for kind, p in _CUED]


def _month_end(day: date) -> date:
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def _next_on(today: date, dom: int, month: int | None) -> date | None:
    """The next date (today included) with that day of the month, and month
    when one is given."""
    for offset in range(0, 366 * 4 + 1):
        d = today + timedelta(days=offset)
        if d.day == dom and month in (None, d.month):
            return d
    return None


def _resolve(kind: str, m: re.Match, today: date) -> date | None:
    if kind == "today":
        return today
    if kind == "tomorrow":
        return today + timedelta(days=1)
    if kind == "end_week":  # weeks end on Sunday, like the weekly review
        return today + timedelta(days=6 - today.weekday())
    if kind == "end_month":
        return _month_end(today)
    if kind == "weekend":
        return max(today, today + timedelta(days=5 - today.weekday()))
    if kind == "iso":
        try:
            return date.fromisoformat(m["iso"])
        except ValueError:
            return None
    if kind in ("dom_month", "month_dom"):
        return _next_on(today, int(m["dom"]), _MONTHS.index(m["month"][:3].lower()) + 1)
    if kind == "dom":
        return _next_on(today, int(m["dom"]), None)
    ahead = (_DAYS.index(m["day"][:3].lower()) - today.weekday()) % 7
    if kind == "next_day":  # "next Friday": the one in next week
        monday = today + timedelta(days=7 - today.weekday())
        return monday + timedelta(days=_DAYS.index(m["day"][:3].lower()))
    return today + timedelta(days=ahead)


def find_due(text: str, today: date) -> date | None:
    """The due day `text` states, or None. "before Friday" means Thursday is
    the last good day; "before the end of the week" still means its end."""
    for kind, pattern in _PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        due = _resolve(kind, m, today)
        if due is None:
            return None
        cue = (m.groupdict().get("cue") or "").lower()
        if cue == "before" and kind == "day" and due == today:
            due += timedelta(days=7)  # said on a Friday, "before Friday" is next week's
        if cue == "before" and kind not in ("today", "end_week", "end_month"):
            due -= timedelta(days=1)
        return max(due, today)
    return None


def human(due: date, today: date) -> str:
    if due == today:
        return "today"
    if due == today + timedelta(days=1):
        return "tomorrow"
    return f"{due:%A} {due.day} {due:%B}"

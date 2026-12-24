"""
utils/event_types.py
--------------------
What kind of thing a calendar event is, and how long before it the alarms go
off. The type is guessed from words in the title and location, in code; the
Upcoming page can override it per event, and the Settings page sets the default
alerts per type.

Alerts are minutes before the start, longest first.
"""
from __future__ import annotations

import re

MAX_ALERTS = 6
MAX_ALERT_MINUTES = 14 * 24 * 60

OTHER = "other"

# id -> label, in the order the dashboard lists them.
LABELS = {
    "appointment": "Appointment",
    "show": "Show or film",
    "gig": "Gig",
    "social": "Social",
    "travel": "Travel",
    "work": "Work",
    OTHER: "Other",
}

DEFAULT_ALERTS: dict[str, list[int]] = {
    "appointment": [120, 30],
    "show": [1440, 120, 45],
    "gig": [1440, 120, 45],
    "social": [120, 30],
    "travel": [1440, 180, 60],
    "work": [15],
    OTHER: [120, 15],
}

# First match wins, so the more specific kinds come first ("work drinks" is
# social, "comedy show" a show).
_KEYWORDS = (
    ("travel", r"flights?|fly to|airport|train to|bus to|ferry|check[- ]?in at|qantas|jetstar|virgin australia|rex airlines"),
    ("gig", r"gigs?|concerts?|festival|live music|band|dj set|recital|orchestra|symphony"),
    ("show", r"films?|movies?|cinema|screening|theatre|theater|musical|comedy|show|ballet|opera|premiere|"
             r"exhibition|sound archive|nfsa|playhouse|dendy|hoyts|palace electric"),
    ("appointment", r"appointments?|appt|dentist|dental|doctor|dr|gp|physio\w*|psych\w*|therap\w+|optometrist|"
                    r"specialist|clinic|hospital|vet|haircut|hairdresser|barber|mechanic|car service|"
                    r"blood test|scan|x-?ray|vaccin\w+|inspection"),
    ("social", r"birthday|party|dinner|lunch|brunch|breakfast|drinks|bbq|barbecue|picnic|catch[- ]?up|coffee|"
               r"wedding|playdate|play date"),
    ("work", r"work|meeting|stand-?up|retro|sprint|1:1|one on one|interview|workshop|client|office"),
)
_PATTERNS = [(kind, re.compile(rf"(?<!\w)(?:{words})(?!\w)", re.IGNORECASE)) for kind, words in _KEYWORDS]


def guess_type(title: str, location: str = "") -> str:
    """The title decides if it can; the location only settles a title that says nothing."""
    for text in (title, location):
        for kind, pattern in _PATTERNS:
            if pattern.search(text or ""):
                return kind
    return OTHER


def clean_alerts(minutes: list[int]) -> list[int]:
    """Sorted and de-duplicated; ValueError if any is out of range."""
    cleaned = sorted(set(minutes), reverse=True)
    if len(cleaned) > MAX_ALERTS:
        raise ValueError(f"at most {MAX_ALERTS} alerts")
    if any(not 0 <= m <= MAX_ALERT_MINUTES for m in cleaned):
        raise ValueError("alerts must be between 0 minutes and 14 days before the start")
    return cleaned


def clean_default_alerts(values: dict[str, list[int]]) -> dict[str, list[int]]:
    unknown = set(values) - set(LABELS)
    if unknown:
        raise ValueError(f"unknown event type: {', '.join(sorted(unknown))}")
    return {kind: clean_alerts(minutes) for kind, minutes in values.items()}

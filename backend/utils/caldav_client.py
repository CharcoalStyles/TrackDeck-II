import logging
import os
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from typing import Callable, Optional

import recurring_ical_events
import requests
from dateutil.rrule import rrulestr
from icalendar import Calendar
from requests.auth import HTTPBasicAuth

from agent.settings import settings

logger = logging.getLogger(__name__)

# ==========================================
# CONFIGURATION
# ==========================================
# CALDAV_URL is the full URL of one calendar collection, exactly as your
# CalDAV server presents it — works with any standards-compliant CalDAV
# server (the bundled Radicale service, Nextcloud, Baikal, Fastmail, etc.),
# since nothing below assumes a particular server's URL path shape.
CALDAV_URL = os.getenv("CALDAV_URL")
USERNAME = os.getenv("CALDAV_USERNAME")
PASSWORD = os.getenv("CALDAV_PASSWORD")

BASE_URL = CALDAV_URL if (CALDAV_URL or "").endswith("/") else f"{CALDAV_URL}/"
AUTH = HTTPBasicAuth(USERNAME, PASSWORD)

_ICS_UTC_FORMAT = "%Y%m%dT%H%M%SZ"
_EDGE = timedelta(days=1)

# Called after every change this app makes to the calendar, so an event's
# alarms are worked out at once rather than at the next poll (main.py sets it).
on_change: Optional[Callable[[], None]] = None


def _changed() -> None:
    if on_change is None:
        return
    try:
        on_change()
    except Exception:
        logger.exception("Calendar change hook failed")

# ==========================================
# HELPER UTILITIES
# ==========================================
def _to_utc(value: datetime) -> datetime:
    """A time with no zone at all ("floating", RFC 5545 3.3.5) means local
    time wherever you are, so it is read in the Settings timezone."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=settings.zoneinfo())
    return value.astimezone(timezone.utc)


def _local_midnight(day: date) -> datetime:
    return datetime.combine(day, dtime.min, tzinfo=settings.zoneinfo())


def _alarm_minutes(component, start: datetime, end: datetime) -> list[int]:
    """The event's own reminders as minutes before its start, longest first.
    One set for after the start is dropped: it can't warn of anything."""
    minutes = set()
    for alarm in component.walk("VALARM"):
        trigger = alarm.get("TRIGGER")
        if trigger is None:
            continue
        if isinstance(trigger.dt, timedelta):
            base = end if str(trigger.params.get("RELATED", "")).upper() == "END" else start
            due = base + trigger.dt
        else:
            due = _to_utc(trigger.dt)
        before = round((start - due).total_seconds() / 60)
        if before >= 0:
            minutes.add(before)
    return sorted(minutes, reverse=True)


def _event_dict(component) -> dict:
    """One VEVENT as the plain dict the rest of the app uses.

    Timed events have "start"/"end" as UTC "YYYYMMDDTHHMMSSZ" strings whatever
    zone the calendar app wrote them in. All-day events have "all_day": True
    and "YYYYMMDD" dates, where "end" is the day after the last one."""
    event = {
        "alarm_minutes": [],
        "all_day": False,
        # X-GENERATED-BLOCK marks a sprint/break block written by
        # agent/tools/planning.py, as opposed to a real appointment.
        "generated": str(component.get("X-GENERATED-BLOCK", "")).strip().upper() == "TRUE",
    }
    for key in ("SUMMARY", "DESCRIPTION", "LOCATION", "UID"):
        if key in component:
            event[key.lower()] = str(component[key])
    if "RRULE" in component:
        event["rrule"] = component["RRULE"].to_ical().decode()

    start = component.start
    end = component.end
    if not isinstance(start, datetime):
        event["all_day"] = True
        event["start"], event["end"] = f"{start:%Y%m%d}", f"{end:%Y%m%d}"
        begins, finishes = _local_midnight(start), _local_midnight(end)
    else:
        begins, finishes = _to_utc(start), _to_utc(end)
        event["start"], event["end"] = begins.strftime(_ICS_UTC_FORMAT), finishes.strftime(_ICS_UTC_FORMAT)
    event["alarm_minutes"] = _alarm_minutes(component, begins, finishes)
    return event


def parse_ics(ics_text) -> dict:
    """The event in one calendar resource, as a plain dict (see _event_dict).
    For a repeating event this is the series itself, not one occurrence."""
    events = Calendar.from_ical(ics_text).walk("VEVENT")
    master = next((e for e in events if "RECURRENCE-ID" not in e), events[0])
    return _event_dict(master)


def event_bounds(event: dict) -> tuple[datetime, datetime]:
    """(start, end) of an event dict as aware datetimes; an all-day event runs
    from local midnight to local midnight."""
    if event.get("all_day"):
        first, last = (datetime.strptime(event[k], "%Y%m%d").date() for k in ("start", "end"))
        return _local_midnight(first), _local_midnight(last)
    start = _parse_ics_datetime(event["start"])
    return start, _parse_ics_datetime(event.get("end")) or start


def _events_in_resource(ics_text: str, range_start: datetime, range_end: datetime) -> list[dict]:
    """Every occurrence in one calendar resource that overlaps the range.
    CalDAV returns a repeating event once, as the whole series, so its
    occurrences (with any moved or skipped ones) are worked out here."""
    calendar = Calendar.from_ical(ics_text)
    rules = {str(e.get("UID")): e["RRULE"] for e in calendar.walk("VEVENT") if "RRULE" in e}
    found = []
    # A day either side: all-day and floating events have no zone, so the
    # library places them by UTC. event_bounds then decides precisely.
    for component in recurring_ical_events.of(calendar).between(range_start - _EDGE, range_end + _EDGE):
        if str(component.get("STATUS", "")).upper() == "CANCELLED":
            continue
        event = _event_dict(component)
        rule = rules.get(event.get("uid"))
        if rule is not None:
            event["rrule"] = rule.to_ical().decode()
        start, end = event_bounds(event)
        if start < range_end and (end > range_start or start >= range_start):
            found.append(event)
    return found


def _parse_ics_datetime(value: Optional[str]) -> Optional[datetime]:
    """An event dict's UTC start/end as an aware datetime; None for an all-day
    event's date."""
    try:
        return datetime.strptime(value, _ICS_UTC_FORMAT).replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


# ==========================================
# CALENDAR CRUD & QUERY FUNCTIONS
# ==========================================

def ensure_collection_exists():
    """
    Creates the calendar collection at BASE_URL if it doesn't already exist,
    via the CalDAV MKCALENDAR method (RFC 4791 section 5.3.1) with an empty body
    (server defaults). Meant to be called once at app startup so a fresh
    Radicale instance (or any other compliant CalDAV server) doesn't need a
    separate manual "create the calendar" step — every other function here
    only ever does PUT/GET/DELETE/REPORT against an *existing* collection.

    Best-effort: 201 (created) and 409 (already exists — confirmed against
    Radicale, whose MKCALENDAR returns 409 with a `resource-must-be-null`
    precondition on a path that's already provisioned) both count as
    success. Anything else — including CALDAV_URL being unset/misconfigured,
    or the server not being reachable yet (e.g. still starting up) — is
    reported but never raised, since a caller runs this at app startup and
    a calendar problem shouldn't take down the whole app; the collection
    can always be created manually as before.
    """
    try:
        response = requests.request("MKCALENDAR", BASE_URL, auth=AUTH, timeout=10)
    except requests.exceptions.RequestException as e:
        return {"success": False, "error": str(e)}
    if response.status_code in (201, 409):
        return {"success": True, "status_code": response.status_code}
    return {"success": False, "status_code": response.status_code, "error": response.text}


def _escape_ics_text(value):
    """Escapes a value for use in an RFC5545 TEXT property (SUMMARY/DESCRIPTION/LOCATION)."""
    return (
        value.replace("\\", "\\\\")
        .replace(",", "\\,")
        .replace(";", "\\;")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def create_or_update_event(uid, summary, start_iso, end_iso, description="", location="", rrule=None, generated=False, alarm_minutes=()):
    """
    Creates or updates an event. `rrule` is an RFC 5545 RRULE value (e.g.
    "FREQ=WEEKLY;BYDAY=MO,WE,FR") for a repeating event, or None for a
    one-off. Like description/location, this is a full replace — updating
    an existing event without passing `rrule` again drops any recurrence
    it previously had.

    `generated` marks the event as created by agent/tools/planning.py's
    generate_schedule_blocks (a sprint/break block) rather than a real
    appointment — written as a custom X-GENERATED-BLOCK property, read
    back by parse_ics. Never pass True for a user-requested event
    (add_calendar_event never sets it).

    `alarm_minutes` are the event's own reminders, in minutes before it
    starts. An update should pass the ones the event already has, or they are
    dropped like any other omitted field.
    """
    url = f"{BASE_URL}{uid}.ics"

    # Callers may pass explicit None (overriding these defaults) when the
    # user didn't provide a description/location — without this they'd be
    # written into the ICS as the literal string "None".
    description = description or ""
    location = location or ""

    if rrule:
        dtstart = _parse_ics_datetime(start_iso) or datetime.now(timezone.utc)
        try:
            rrulestr(f"RRULE:{rrule}", dtstart=dtstart)
        except (ValueError, TypeError) as e:
            return {"success": False, "error": f"Invalid recurrence rule '{rrule}': {e}"}

    # Base event structure
    ics_lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//TRACKdeck-backend//CalDAV Client//EN",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTART:{start_iso}",
        f"DTEND:{end_iso}",
        f"SUMMARY:{_escape_ics_text(summary)}",
        f"DESCRIPTION:{_escape_ics_text(description)}",
        f"LOCATION:{_escape_ics_text(location)}"
    ]
    if rrule:
        ics_lines.append(f"RRULE:{rrule}")
    if generated:
        ics_lines.append("X-GENERATED-BLOCK:TRUE")

    for minutes in alarm_minutes:
        ics_lines.extend([
            "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_escape_ics_text(summary)}",
            f"TRIGGER:-PT{minutes}M", "END:VALARM",
        ])

    ics_lines.extend(["END:VEVENT", "END:VCALENDAR"])
    
    ics_body = "\r\n".join(ics_lines)  # iCalendar spec prefers CRLF line endings

    headers = {"Content-Type": "text/calendar; charset=utf-8"}
    response = requests.put(url, data=ics_body, headers=headers, auth=AUTH)
    
    if response.status_code in [201, 204]:
        _changed()
        return {"success": True, "message": "Event saved successfully."}
    return {"success": False, "error": response.text}


def save_ics(uid: str, ics_text: str) -> None:
    """Writes a whole iCalendar resource as it is, time zones and all, for an
    event that came from elsewhere (jobs/mail_ingest.py). Unlike the functions
    around it, raises when the calendar doesn't take it."""
    response = requests.put(
        f"{BASE_URL}{uid}.ics", data=ics_text.encode("utf-8"),
        headers={"Content-Type": "text/calendar; charset=utf-8"}, auth=AUTH, timeout=30,
    )
    if response.status_code not in (200, 201, 204):
        raise RuntimeError(f"the calendar refused the event ({response.status_code}): {response.text[:200]}")
    _changed()


def get_ics(uid: str) -> Optional[str]:
    """The stored iCalendar text, or None if there is no such event."""
    response = requests.get(f"{BASE_URL}{uid}.ics", auth=AUTH, timeout=30)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.content.decode("utf-8")


def merge_occurrence(series_ics: str, occurrence_ics: str) -> str:
    """The series with one occurrence changed (or cancelled, which is how
    _events_in_resource knows to skip it)."""
    series = Calendar.from_ical(series_ics)
    for changed in Calendar.from_ical(occurrence_ics).walk("VEVENT"):
        when = changed["RECURRENCE-ID"].dt
        series.subcomponents = [
            c for c in series.subcomponents
            if not (c.name == "VEVENT" and "RECURRENCE-ID" in c and c["RECURRENCE-ID"].dt == when)
        ]
        series.add_component(changed)
    return series.to_ical().decode()


def next_end(ics_text: str, after: datetime) -> Optional[datetime]:
    """When the event, or for a repeating one its next occurrence within two
    years, ends; None if it is all over by `after`."""
    try:
        events = _events_in_resource(ics_text, after, after + timedelta(days=730))
    except Exception:
        logger.exception("Could not work out when an event is on")
        return None
    return min((event_bounds(e)[1] for e in events), default=None)


def get_event(uid):
    """
    [READ]
    Fetches a single event by its unique ID.
    Returns a parsed dictionary or None if not found.
    """
    url = f"{BASE_URL}{uid}.ics"
    response = requests.get(url, auth=AUTH)
    
    if response.status_code == 200:
        return {"success": True, "event": parse_ics(response.text)}
    elif response.status_code == 404:
        return {"success": False, "message": "Event not found."}
    return {"success": False, "status_code": response.status_code, "error": response.text}


def delete_event(uid):
    """
    [DELETE]
    Removes an event from the calendar using its unique ID.
    """
    url = f"{BASE_URL}{uid}.ics"
    response = requests.delete(url, auth=AUTH)

    # 204 No Content is the plain RFC 7231 success response; 200 is what
    # Radicale actually returns instead (a WebDAV multistatus body
    # describing the one deleted resource) — confirmed against a live
    # instance, both mean the delete succeeded.
    if response.status_code in (200, 204):
        _changed()
        return {"success": True, "message": "Event deleted successfully."}
    elif response.status_code == 404:
        return {"success": False, "message": "Event did not exist."}
    return {"success": False, "status_code": response.status_code, "error": response.text}


def get_events_in_range(start_iso, end_iso):
    """
    [QUERY RANGE]
    Queries the calendar for any events falling within a specific time range.
    Timestamps must be in UTC format: 'YYYYMMDDTHHMMSSZ'

    Repeating events come back as one entry per occurrence. Events marked
    cancelled are left out. The result is unsorted.
    """
    range_start = _parse_ics_datetime(start_iso)
    range_end = _parse_ics_datetime(end_iso)
    # The server also places zoneless events by UTC, so ask for a day either
    # side and let _events_in_resource apply the real range.
    query_start = (range_start - _EDGE).strftime(_ICS_UTC_FORMAT)
    query_end = (range_end + _EDGE).strftime(_ICS_UTC_FORMAT)

    # WebDAV REPORT XML payload targeting specific time-ranges
    xml_payload = f"""<?xml version="1.0" encoding="utf-8" ?>
    <C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
        <D:prop>
            <D:getetag />
            <C:calendar-data />
        </D:prop>
        <C:filter>
            <C:comp-filter name="VCALENDAR">
                <C:comp-filter name="VEVENT">
                    <C:time-range start="{query_start}" end="{query_end}"/>
                </C:comp-filter>
            </C:comp-filter>
        </C:filter>
    </C:calendar-query>"""

    headers = {
        "Content-Type": "application/xml; charset=utf-8",
        "Depth": "1"
    }

    # Custom HTTP verb 'REPORT' is required for CalDAV filtering
    response = requests.request("REPORT", BASE_URL, data=xml_payload, headers=headers, auth=AUTH)
    
    if response.status_code != 207:  # 207 Multi-Status is standard WebDAV success
        return {"success": False, "status_code": response.status_code, "error": response.text}

    # Parse WebDAV multi-status XML response
    root = ET.fromstring(response.content)
    namespaces = {
        'd': 'DAV:',
        'c': 'urn:ietf:params:xml:ns:caldav'
    }
    
    events_list = []
    for response_node in root.findall('d:response', namespaces):
        node = response_node.find('.//c:calendar-data', namespaces)
        if node is None or not node.text:
            continue
        try:
            events_list.extend(_events_in_resource(node.text, range_start, range_end))
        except Exception:
            # One unreadable entry must not hide the rest of the calendar.
            href = response_node.findtext('d:href', namespaces=namespaces)
            logger.exception("Skipping a calendar entry that could not be read: %s", href)

    return {"success": True, "events": events_list}

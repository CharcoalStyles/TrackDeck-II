"""
utils/mail_parse.py
-------------------
Reads one email and finds the events it states exactly, with no model:
calendar attachments, and the schema.org booking data most ticket, airline and
hotel emails carry (JSON-LD or microdata). utils/mail_extract.py handles the
rest.

Whatever the source, an event ends up as a FoundEvent holding a one-event
iCalendar text, ready for caldav_client.save_ics.
"""
from __future__ import annotations

import email
import email.policy
import hashlib
import json
import logging
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import Iterator, Optional
from urllib.parse import quote

from dateutil import parser as dateparser
from icalendar import Calendar, Event

from agent.settings import settings
from utils.caldav_client import parse_ics

logger = logging.getLogger(__name__)

UID_PREFIX = "mail-"
DEFAULT_LENGTH = timedelta(hours=2)
_PRODID = "-//TRACKdeck-backend//Mail//EN"


@dataclass(frozen=True)
class ParsedEmail:
    message_id: str
    sender: str  # "Name <address>"
    sender_address: str
    recipients: frozenset[str]
    subject: str
    sent: datetime
    text: str
    html: str
    calendars: tuple[str, ...]  # iCalendar attachments
    bulk: bool  # a newsletter or other list mail


@dataclass(frozen=True)
class FoundEvent:
    key: str  # what identifies the booking, the same in a later change or cancellation
    origin: str  # "attachment", "booking", "listing" (an event described, not booked) or "text"
    title: str
    start: str  # as caldav_client's event dicts: UTC stamp, or a bare date if all_day
    end: str
    all_day: bool
    ics: str
    location: str = ""
    sequence: int = 0
    cancelled: bool = False
    occurrence: bool = False  # only one occurrence of a repeating event
    type: Optional[str] = None  # an utils/event_types.py id, when the source says
    quote: str = ""
    time_guessed: bool = False

    @property
    def uid(self) -> str:
        return calendar_uid(self.key)


def calendar_uid(key: str) -> str:
    """Our own calendar id for a booking: always the same one, and safe in a URL."""
    return UID_PREFIX + hashlib.sha256(key.encode()).hexdigest()[:32]


# --- the message ---------------------------------------------------------------

def _part_text(part) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
    except (LookupError, ValueError, KeyError):  # unknown charset or type
        content = part.get_payload(decode=True) or b""
    return bytes(content).decode("utf-8", errors="replace")


def _header(message, name: str) -> str:
    try:
        return " ".join(str(message.get(name) or "").split())
    except Exception:  # a header too malformed for the email package
        return ""


def _addresses(message, *names: str) -> frozenset[str]:
    found = set()
    for name in names:
        found.update(a.lower() for a in re.findall(r"[^\s<>,;:\"]+@[^\s<>,;:\"]+", _header(message, name)))
    return frozenset(found)


def parse_email(raw: bytes) -> ParsedEmail:
    message = email.message_from_bytes(raw, policy=email.policy.default)
    plain, html, calendars = [], [], []
    for part in message.walk():
        if part.is_multipart():
            continue
        kind = part.get_content_type()
        name = (part.get_filename() or "").lower()
        if kind in ("text/calendar", "application/ics") or name.endswith(".ics"):
            text = _part_text(part)
            if text not in calendars:  # often sent both inline and attached
                calendars.append(text)
        elif part.get_content_disposition() == "attachment":
            continue
        elif kind == "text/plain":
            plain.append(_part_text(part))
        elif kind == "text/html":
            html.append(_part_text(part))

    try:
        sent = dateparser.parse(_header(message, "Date"))
        sent = sent if sent.tzinfo else sent.replace(tzinfo=timezone.utc)
        sent.timestamp()
    except (ValueError, OverflowError, TypeError):
        sent = datetime.now(timezone.utc)
    html_text = "\n".join(html)
    text = "\n".join(plain).strip()
    readable = html_to_text(html_text) if html_text else ""
    # The plain part is often a stub ("view this in your browser").
    if len(readable) > 2 * len(text):
        text = readable
    sender = _header(message, "From")
    return ParsedEmail(
        message_id=_header(message, "Message-ID") or "sha256:" + hashlib.sha256(raw).hexdigest(),
        sender=sender, sender_address=parseaddr(sender)[1].lower(),
        recipients=_addresses(message, "To", "Cc", "Delivered-To"),
        subject=_header(message, "Subject"), sent=sent, text=text, html=html_text,
        calendars=tuple(calendars),
        bulk=bool(message.get("List-Unsubscribe") or message.get("List-Id")
                  or _header(message, "Precedence").lower() in ("bulk", "list")),
    )


class _TextExtractor(HTMLParser):
    _BLOCKS = {"p", "div", "br", "tr", "li", "table", "h1", "h2", "h3", "h4", "h5", "h6", "section", "td", "th"}
    _HIDDEN = {"style", "script", "head", "title"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._HIDDEN:
            self._hidden += 1
        elif tag in self._BLOCKS:
            self.out.append(" " if tag in ("td", "th") else "\n")

    def handle_endtag(self, tag):
        if tag in self._HIDDEN:
            self._hidden = max(0, self._hidden - 1)
        elif tag in self._BLOCKS:
            self.out.append(" " if tag in ("td", "th") else "\n")

    def handle_data(self, data):
        if not self._hidden:
            self.out.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.out).splitlines())
    return "\n".join(line for line in lines if line)


# --- building an event ------------------------------------------------------------

def _wrap(components: list, timezones: list = ()) -> str:
    calendar = Calendar()
    calendar.add("PRODID", _PRODID)
    calendar.add("VERSION", "2.0")
    for component in (*timezones, *components):
        calendar.add_component(component)
    return calendar.to_ical().decode()


def _from_ics(ics: str, **fields) -> FoundEvent:
    event = parse_ics(ics)
    return FoundEvent(
        title=" ".join((event.get("summary") or "").split()) or "(untitled)",
        start=event["start"], end=event["end"], all_day=event["all_day"],
        location=" ".join((event.get("location") or "").split()), ics=ics, **fields,
    )


def build_event(
    key: str, origin: str, title: str, start: datetime | date, end: Optional[datetime | date] = None,
    location: str = "", description: str = "", tentative: bool = False, **fields,
) -> FoundEvent:
    """`start` is an aware datetime, or a date for an event lasting all day
    (`end` is then the last day, not the one after)."""
    event = Event()
    event.add("UID", calendar_uid(key))
    event.add("DTSTAMP", datetime.now(timezone.utc))
    event.add("SUMMARY", title)
    if isinstance(start, datetime):
        start = start.astimezone(timezone.utc)
        end = end.astimezone(timezone.utc) if isinstance(end, datetime) else None
        if end is None or end <= start:
            end = start + DEFAULT_LENGTH
    else:
        end = max(start, end if end and not isinstance(end, datetime) else start) + timedelta(days=1)
    event.add("DTSTART", start)
    event.add("DTEND", end)
    if location:
        event.add("LOCATION", location)
    if description:
        event.add("DESCRIPTION", description)
    if tentative:
        event.add("STATUS", "TENTATIVE")
    return _from_ics(_wrap([event]), key=key, origin=origin, **fields)


def add_source_note(ics: str, mail_subject: str, mail_sender: str, link: str) -> str:
    """Notes in the event's description which email it came from."""
    calendar = Calendar.from_ical(ics)
    note = "\n".join(filter(None, [f'From email: "{mail_subject}" from {mail_sender}', link]))
    for event in calendar.walk("VEVENT"):
        before = str(event.pop("DESCRIPTION", "")).strip()
        event.add("DESCRIPTION", f"{before}\n\n{note}" if before else note)
        if "CATEGORIES" not in event:
            event.add("CATEGORIES", ["From email"])
    return calendar.to_ical().decode()


def message_link(message: ParsedEmail, account: str) -> str:
    if account == "gmail" and "@" in message.message_id:
        return f"https://mail.google.com/mail/u/0/#search/rfc822msgid:{quote(message.message_id.strip('<>'), safe='')}"
    return ""


# --- calendar attachments ------------------------------------------------------------

# Copied to our calendar these could make its server email the organiser.
_DROPPED = ("ATTENDEE", "ORGANIZER", "METHOD", "REQUEST-STATUS")


def events_in_calendar(ics: str) -> list[FoundEvent]:
    calendar = Calendar.from_ical(ics)
    method = str(calendar.get("METHOD", "PUBLISH")).strip().upper()
    if method not in ("PUBLISH", "REQUEST", "ADD", "CANCEL"):
        return []  # someone's answer to an invitation, not an event
    timezones = [c for c in calendar.subcomponents if c.name == "VTIMEZONE"]
    groups: dict[str, list] = {}
    for event in calendar.walk("VEVENT"):
        if "DTSTART" not in event:
            continue
        uid = str(event.get("UID", "")).strip()
        groups.setdefault(uid or f"{event.get('SUMMARY')}|{event['DTSTART'].to_ical().decode()}", []).append(event)

    found = []
    for uid, events in groups.items():
        key = f"ics:{uid}"
        for event in events:
            for name in _DROPPED:
                event.pop(name, None)
            event.pop("UID", None)
            event.add("UID", calendar_uid(key))
        master = next((e for e in events if "RECURRENCE-ID" not in e), None)
        # Without the series itself, each entry changes one occurrence of it.
        for batch in ([events] if master is not None else [[e] for e in events]):
            head = master if master is not None else batch[0]
            found.append(_from_ics(
                _wrap(batch, timezones), key=key, origin="attachment",
                sequence=int(head.get("SEQUENCE", 0)), occurrence=master is None,
                cancelled=method == "CANCEL" or str(head.get("STATUS", "")).upper() == "CANCELLED",
            ))
    return found


def standalone(found: FoundEvent) -> FoundEvent:
    """One occurrence of a repeating event as an event of its own."""
    calendar = Calendar.from_ical(found.ics)
    event = calendar.walk("VEVENT")[0]
    key = f"{found.key}:{event.pop('RECURRENCE-ID').to_ical().decode()}"
    event.pop("UID")
    event.add("UID", calendar_uid(key))
    return replace(found, key=key, ics=calendar.to_ical().decode(), occurrence=False)


# --- schema.org booking data --------------------------------------------------------------

class _JsonLd(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._inside = False

    def handle_starttag(self, tag, attrs):
        if tag == "script" and (dict(attrs).get("type") or "").split(";")[0].strip().lower() == "application/ld+json":
            self._inside = True
            self.blocks.append("")

    def handle_endtag(self, tag):
        if tag == "script":
            self._inside = False

    def handle_data(self, data):
        if self._inside:
            self.blocks[-1] += data


_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class _Microdata(HTMLParser):
    """The same data written as itemscope/itemprop attributes, turned into the
    shape JSON-LD has."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[dict] = []
        self._open: list[tuple[str, Optional[dict], Optional[list]]] = []  # tag, item, [owner, prop, text]

    def _owner(self) -> Optional[dict]:
        return next((item for _, item, _ in reversed(self._open) if item is not None), None)

    @staticmethod
    def _put(owner: dict, prop: str, value) -> None:
        for name in prop.split():
            owner.setdefault(name, value)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        prop, owner = a.get("itemprop"), self._owner()
        item = text = None
        if "itemscope" in a:
            item = {"@type": (a.get("itemtype") or "").rstrip("/").rsplit("/", 1)[-1]}
            if prop and owner is not None:
                self._put(owner, prop, item)
            else:
                self.items.append(item)
        elif prop and owner is not None:
            value = a.get("content") or a.get("datetime") or (a.get("href") if tag in ("link", "a") else None)
            if value:
                self._put(owner, prop, value.strip())
            elif tag not in _VOID:
                text = [owner, prop, ""]
        if tag not in _VOID:
            self._open.append((tag, item, text))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        for _, _, text in self._open:
            if text is not None:
                text[2] += data

    def handle_endtag(self, tag):
        if not any(open_tag == tag for open_tag, _, _ in self._open):
            return
        while self._open:
            open_tag, _, text = self._open.pop()
            if text is not None and text[2].strip():
                self._put(text[0], text[1], " ".join(text[2].split()))
            if open_tag == tag:
                return


def _type(node) -> str:
    kind = node.get("@type") if isinstance(node, dict) else None
    if isinstance(kind, list):
        kind = kind[0] if kind else None
    return str(kind or "").rstrip("/").rsplit("/", 1)[-1]


def _first(value):
    return value[0] if isinstance(value, list) and value else value


def _node(value) -> dict:
    value = _first(value)
    return value if isinstance(value, dict) else {}


def _text(value) -> str:
    value = _first(value)
    if isinstance(value, dict):
        value = value.get("name") or value.get("@value") or value.get("@id")
    return " ".join(str(value).split()) if isinstance(value, (str, int)) else ""


def _nodes(data) -> Iterator[dict]:
    """The top-level things described, through lists and @graph."""
    if isinstance(data, list):
        for item in data:
            yield from _nodes(item)
    elif isinstance(data, dict):
        if "@graph" in data:
            yield from _nodes(data["@graph"])
        else:
            yield data


def _place(value) -> str:
    """"Arc Cinema, McCoy Circuit, Acton" from a Place, or whatever is there."""
    node = _node(value)
    if not node:
        return _text(value)
    address = _node(node.get("address"))
    parts = [_text(node.get("name"))]
    if address:
        parts += [_text(address.get("streetAddress")), _text(address.get("addressLocality"))]
    else:
        parts.append(_text(node.get("address")))
    return ", ".join(dict.fromkeys(p for p in parts if p))


def _when(value) -> Optional[datetime | date]:
    text = _text(value)
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return date.fromisoformat(text)
    try:
        found = datetime.fromisoformat(text)
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=settings.zoneinfo())


_EVENT_KINDS = {
    "ScreeningEvent": "show", "TheaterEvent": "show", "ComedyEvent": "show", "DanceEvent": "show",
    "ExhibitionEvent": "show", "VisualArtsEvent": "show", "MusicEvent": "gig", "Festival": "gig",
    "SocialEvent": "social", "FoodEvent": "social", "BusinessEvent": "work",
}
_TRIPS = {  # reservation type -> (word, number field, from, to, leaves, arrives)
    "FlightReservation": ("Flight", "flightNumber", "departureAirport", "arrivalAirport", "departureTime", "arrivalTime"),
    "TrainReservation": ("Train", "trainNumber", "departureStation", "arrivalStation", "departureTime", "arrivalTime"),
    "BusReservation": ("Bus", "busNumber", "departureBusStop", "arrivalBusStop", "departureTime", "arrivalTime"),
    "BoatReservation": ("Ferry", "", "departureBoatTerminal", "arrivalBoatTerminal", "departureTime", "arrivalTime"),
}


def _is_event(kind: str) -> bool:
    return kind.endswith("Event") or kind == "Festival"


def _reservation(node: dict) -> Optional[FoundEvent]:
    kind = _type(node)
    thing = _node(node.get("reservationFor"))
    number = _text(node.get("reservationNumber") or node.get("reservationId"))
    event_type, end = None, None
    details = [f"Booking number: {number}"] if number else []

    if kind in _TRIPS:
        word, number_field, origin, target, leaves, arrives = _TRIPS[kind]
        carrier = _node(thing.get("airline") or thing.get("provider") or thing.get("busCompany"))
        code = _text(thing.get(number_field)) if number_field else ""
        if kind == "FlightReservation" and code and code[0].isdigit():
            code = _text(carrier.get("iataCode")) + code
        stops = [
            _text(_node(thing.get(end_)).get("iataCode")) or _text(thing.get(end_)) for end_ in (origin, target)
        ]
        title = f"{word} {code}".strip() + (f": {stops[0]} to {stops[1]}" if all(stops) else "")
        start, end = _when(thing.get(leaves)), _when(thing.get(arrives))
        location, event_type = _place(thing.get(origin)), "travel"
        identity = f"{code}|{stops[0]}|{stops[1]}"
    elif kind == "LodgingReservation":
        name = _text(thing.get("name"))
        title, location, event_type = f"Check in at {name}", _place(thing), "travel"
        start = _when(node.get("checkinTime") or node.get("checkinDate"))
        leave = _when(node.get("checkoutTime") or node.get("checkoutDate"))
        if leave:
            local = leave.astimezone(settings.zoneinfo()) if isinstance(leave, datetime) else leave
            details.append(f"Check out: {local:%A} {local.day} {local:%B}"
                           + (f", {local:%-I:%M %p}" if isinstance(leave, datetime) else ""))
        if isinstance(start, datetime):
            end = start + timedelta(hours=1)
        identity = name
    elif kind in ("RentalCarReservation", "TaxiReservation"):
        name = _text(_node(node.get("provider")) or thing.get("rentalCompany") or thing.get("name"))
        title = ("Pick up the hire car" if kind == "RentalCarReservation" else "Taxi") + (f": {name}" if name else "")
        location, event_type = _place(node.get("pickupLocation")), "travel"
        start = _when(node.get("pickupTime"))
        identity = name
    elif kind == "FoodEstablishmentReservation":
        name = _text(thing.get("name"))
        title, location, event_type = f"Table at {name}", _place(thing), "social"
        start = _when(node.get("startTime"))
        identity = name
    elif kind.endswith("Reservation") or kind == "Ticket":
        title, location = _text(thing.get("name")), _place(thing.get("location"))
        start, end = _when(thing.get("startDate") or node.get("startTime")), _when(thing.get("endDate") or node.get("endTime"))
        event_type = _EVENT_KINDS.get(_type(thing))
        identity = title
    else:
        return None
    if start is None or not identity.strip("|"):
        return None
    # Without a booking number the day has to tell two bookings apart.
    key = f"booking:{kind}:{number or f'{start:%Y-%m-%d}'}:{identity}".lower()
    return build_event(
        key, "booking", title, start, end, location, "\n".join(details), type=event_type,
        cancelled=_text(node.get("reservationStatus")).lower().rsplit("/", 1)[-1] in ("reservationcancelled", "cancelled")
        or _text(thing.get("eventStatus")).lower().endswith("eventcancelled"),
    )


def _listing(node: dict) -> Optional[FoundEvent]:
    title, start = _text(node.get("name")), _when(node.get("startDate"))
    if not title or start is None:
        return None
    return build_event(
        f"listing:{title}|{start:%Y-%m-%d}".lower(), "listing", title, start, _when(node.get("endDate")),
        _place(node.get("location")), type=_EVENT_KINDS.get(_type(node)),
        cancelled=_text(node.get("eventStatus")).lower().endswith("eventcancelled"),
    )


def events_in_html(html: str) -> list[FoundEvent]:
    data: list = []
    if "ld+json" in html:
        scripts = _JsonLd()
        scripts.feed(html)
        scripts.close()
        for block in scripts.blocks:
            try:
                data.append(json.loads(block, strict=False))
            except ValueError:
                logger.info("Skipping booking data that is not valid JSON")
    if "itemscope" in html:
        microdata = _Microdata()
        microdata.feed(html)
        microdata.close()
        data.append(microdata.items)
    found = []
    for node in _nodes(data):
        kind = _type(node)
        try:
            event = _listing(node) if _is_event(kind) else _reservation(node)
        except (ValueError, OverflowError, TypeError, AttributeError):
            logger.info("Skipping booking data that could not be read: %s", kind)
            continue
        if event:
            found.append(event)
    return found


def exact_events(message: ParsedEmail) -> list[FoundEvent]:
    """Everything the email states in a machine-readable way, one per booking.
    An event merely described is left out when there is an actual booking."""
    found = []
    for ics in message.calendars:
        try:
            found += events_in_calendar(ics)
        except Exception:
            logger.exception("Skipping a calendar attachment that could not be read")
    found += events_in_html(message.html)
    if any(e.origin != "listing" for e in found):
        found = [e for e in found if e.origin != "listing"]
    unique: dict[tuple, FoundEvent] = {}
    for event in found:
        unique.setdefault((event.key, event.start if event.occurrence else ""), event)
    return list(unique.values())


def with_note(event: FoundEvent, message: ParsedEmail, link: str) -> FoundEvent:
    return replace(event, ics=add_source_note(event.ics, message.subject, message.sender, link))

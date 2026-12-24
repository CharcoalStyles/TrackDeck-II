"""
jobs/mail_ingest.py
-------------------
Finds events in email and puts them on the calendar. Every 15 minutes, for
each mailbox (utils/mail_sources.py):

1. Read what is new since last time (90 days back on the first run).
2. An event stated exactly, by a calendar attachment or booking data
   (utils/mail_parse.py), goes straight on the calendar. A later email about
   the same booking updates it; a cancellation is only suggested.
3. Anything else that looks like a booking waits for the writer model
   (utils/mail_extract.py). What the model finds, and events that an email
   describes without a booking, wait for the user's yes or no, given on the
   dashboard or from the push.

Once on the calendar an event rings like any other (jobs/calendar_sync.py).

Reading mail and asking the model are separate steps, so with LM Studio off
nothing is lost: the emails wait in mail_seen until it is back. The same goes
for the calendar: a mailbox is not read past an email that could not be dealt with.

Every email's outcome and the reason for it are kept in mail_seen, and every
failure in mail_problems, for the dashboard's Email page.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import NamedTuple, Optional

import openai
import requests
from icalendar import Calendar

from agent.scheduler import scheduler
from agent.settings import settings
from utils import alarms_store, caldav_client, event_log, mail_extract, mail_parse, mail_sources, mail_store
from utils.caldav_client import event_bounds
from utils.event_types import OTHER, guess_type
from utils.mail_parse import FoundEvent, ParsedEmail
from utils.notify import notify_error, send_gotify

logger = logging.getLogger(__name__)

JOB_ID = "mail_ingest"
MODEL_READS_PER_RUN = 20  # the rest wait for the next run, so a backlog doesn't hog the Mac Mini
MODEL_ATTEMPTS = 5
MAX_ANSWER = 4000  # characters of the model's reply kept
FAILURES_BEFORE_PUSH = 4  # about an hour
REVIEW_PRIORITY = 5
ADDED_PRIORITY = 3
SAME_EVENT_WINDOW = timedelta(minutes=30)
_ICS_UTC_FORMAT = "%Y%m%dT%H%M%SZ"

# Outcomes in mail_seen, the most telling first when an email had several.
_OUTCOMES = ("added", "updated", "review", "known", "past")

_run_lock = asyncio.Lock()
# One at a time: the job and an answer from the dashboard both write events.
_event_lock = threading.RLock()


class CalendarDown(Exception):
    """The calendar can't be reached, so nothing can be decided right now."""


class Decision(NamedTuple):
    outcome: str
    why: str


MODEL, CALENDAR = "Writer model", "Calendar"  # sources in mail_problems, beside the mailboxes


@dataclass
class Report:
    """What a run found, for the push at its end."""

    added: list[str] = field(default_factory=list)
    review: list[str] = field(default_factory=list)  # mail_events ids


def _calendar(call, *args):
    try:
        answer = call(*args)
    except (requests.RequestException, RuntimeError) as e:
        raise CalendarDown(str(e)) from e
    mail_store.solve_problems(CALENDAR)
    return answer


# --- telling events apart -------------------------------------------------------

def _title_words(title: str) -> str:
    return " ".join(re.findall(r"\w+", title.lower()))


def _similar_title(a: str, b: str) -> bool:
    a, b = _title_words(a), _title_words(b)
    if not a or not b:
        return False
    shorter, longer = sorted((a, b), key=len)
    return f" {shorter} " in f" {longer} " or SequenceMatcher(None, a, b).ratio() >= 0.6


def same_event(a: dict, b: dict) -> bool:
    """Whether two event dicts (caldav_client's shape) are the same thing
    reached by different emails: alike in title, and starting within half an
    hour of each other, or on the same day if one has no time."""
    if not _similar_title(a.get("summary") or "", b.get("summary") or ""):
        return False
    start_a, start_b = event_bounds(a)[0], event_bounds(b)[0]
    if a.get("all_day") or b.get("all_day"):
        zone = settings.zoneinfo()
        return start_a.astimezone(zone).date() == start_b.astimezone(zone).date()
    return abs(start_a - start_b) <= SAME_EVENT_WINDOW


def _as_dict(event) -> dict:
    """A FoundEvent, or a mail_events row, as caldav_client's event dict."""
    get = event.get if isinstance(event, dict) else lambda name: getattr(event, name)
    return {"summary": get("title"), "start": get("start"), "end": get("end"), "all_day": get("all_day")}


def _on_calendar(found: FoundEvent) -> bool:
    """Whether the calendar already has this event, from any source."""
    start, _ = event_bounds(_as_dict(found))
    result = _calendar(
        caldav_client.get_events_in_range,
        (start - timedelta(days=1)).strftime(_ICS_UTC_FORMAT), (start + timedelta(days=1)).strftime(_ICS_UTC_FORMAT),
    )
    if not result.get("success"):
        raise CalendarDown(str(result.get("error") or "no answer"))
    return any(
        same_event(_as_dict(found), e) for e in result["events"]
        if e.get("uid") != found.uid and not e.get("generated")
    )


# --- what to do with one event ----------------------------------------------------

def _row(found: FoundEvent) -> dict:
    return {
        "origin": found.origin, "title": found.title, "start": found.start, "end": found.end,
        "all_day": int(found.all_day), "location": found.location, "quote": found.quote,
        "time_guessed": int(found.time_guessed), "type": found.type, "ics": found.ics, "sequence": found.sequence,
    }


def _record(found: FoundEvent, mail: dict, status: str, action: str = "add") -> str:
    return mail_store.add_event(
        source_key=found.key, calendar_uid=found.uid, status=status, action=action, **mail, **_row(found)
    )


def _put_on_calendar(event: dict) -> None:
    """Writes a mail_events row's event to the calendar."""
    uid = event["calendar_uid"]
    _calendar(caldav_client.save_ics, uid, event["ics"])
    # A type the booking data states helps only where the title says nothing.
    if event["type"] and uid not in alarms_store.get_overrides() \
            and guess_type(event["title"], event["location"]) == OTHER:
        alarms_store.set_override(uid, event["type"], None, False)
        if caldav_client.on_change:
            caldav_client.on_change()


def _log_change(kind_op: str, uid: str, event) -> None:
    get = event.get if isinstance(event, dict) else lambda name: getattr(event, name)
    if kind_op == "create":
        event_log.log_event("artifact", type="calendar_event", id=uid, op="create", title=get("title"),
                            start=get("start"), end=get("end"), source="email", origin_interaction_id=None)
    else:
        event_log.log_event("edit", artifact_type="calendar_event", action=kind_op, id=uid, source="email",
                            after=None if kind_op == "delete" else {"title": get("title"), "start": get("start"),
                                                                    "end": get("end"), "location": get("location")},
                            origin_interaction_id=event_log.origin_of("calendar_event", uid))


def _is_over(found: FoundEvent) -> bool:
    now = datetime.now(timezone.utc)
    if "RRULE" in found.ics or "RDATE" in found.ics:
        return caldav_client.next_end(found.ics, now) is None
    return event_bounds(_as_dict(found))[1] <= now


def _suggest_cancelling(found: FoundEvent, known: Optional[dict], mail: dict, report: Report) -> Decision:
    if known is None:
        return Decision("known", "Cancelled, but it was never on your calendar.")
    if known["status"] == "pending":
        if not found.occurrence:
            mail_store.decide(known["id"], "superseded")
        return Decision("known", "Cancelled before you had answered, so the question was dropped.")
    earlier = mail_store.find_by_key(found.key, "cancel")
    if earlier and earlier["created_at"] >= known["created_at"] and earlier["start"] == found.start:
        return Decision("known", "You were already asked about this cancellation.")
    if known["status"] != "added" or _calendar(caldav_client.get_ics, found.uid) is None:
        return Decision("known", "Cancelled, and no longer on your calendar.")
    report.review.append(_record(found, mail, "pending", "cancel"))
    return Decision("review", "Cancelled, so you were asked whether to take it off.")


def _change_occurrence(found: FoundEvent, report: Report) -> Decision:
    """One occurrence of a series we have is moved."""
    series = _calendar(caldav_client.get_ics, found.uid)
    if series is None:
        return Decision("known", "Changes a repeating event you took off the calendar.")
    merged = caldav_client.merge_occurrence(series, found.ics)
    _calendar(caldav_client.save_ics, found.uid, merged)
    _log_change("update", found.uid, found)
    report.added.append(f"Changed: {describe(_as_dict(found))}")
    return Decision("updated", "One date of a repeating event changed.")


def _update_known(found: FoundEvent, known: dict, mail: dict, report: Report) -> Decision:
    """Another exact email about a booking we already have."""
    changed = any(known[name] != getattr(found, name) for name in ("title", "start", "end", "all_day", "location")) \
        or ("RRULE" in found.ics) != ("RRULE" in known["ics"])
    if not changed:
        return Decision("known", "Same details as an earlier email about it.")
    if found.sequence < known["sequence"]:
        return Decision("known", "Older than the version already used.")
    if known["status"] == "added":
        # Taken off the calendar by the user: an update doesn't bring it back.
        if _calendar(caldav_client.get_ics, found.uid) is None:
            return Decision("known", "You took it off the calendar, so this change was ignored.")
        _put_on_calendar({**known, **_row(found)})
        _log_change("update", found.uid, found)
        report.added.append(f"Changed: {describe(_as_dict(found))}")
    elif known["status"] != "pending":
        return Decision("known", f"Already {known['status']}.")
    mail_store.update_event(known["id"], **mail, **_row(found))
    return Decision("updated", "The details changed since an earlier email about it.")


def handle_event(found: FoundEvent, mail: dict, report: Report) -> Decision:
    """Deals with one event found; `mail` is the email's account, message_id,
    sender, subject and link. Raises CalendarDown before
    anything is recorded, so the email can be tried again."""
    with _event_lock:
        known = mail_store.find_by_key(found.key)
        if found.occurrence and known is None:
            # Invited to one occurrence of a series we never saw: an event of its own.
            found = mail_parse.standalone(found)
            known = mail_store.find_by_key(found.key)
        if _is_over(found) and not (known and known["status"] == "added"):
            return Decision("past", "Already over.")
        if found.cancelled:
            return Decision("past", "Already over.") if _is_over(found) else _suggest_cancelling(found, known, mail, report)
        if found.occurrence:
            if known["status"] != "added":
                return Decision("known", "Changes a repeating event that is not on your calendar.")
            return _change_occurrence(found, report)
        if known:
            return _update_known(found, known, mail, report)

        exact = found.origin in ("attachment", "booking")
        earlier = [e for e in mail_store.list_events("pending", "dismissed", action="add")
                   if same_event(_as_dict(e), _as_dict(found))]
        if not exact and earlier:
            return Decision("known", "You were already asked about this one."
                            if any(e["status"] == "pending" for e in earlier) else "You already dismissed this one.")
        if _on_calendar(found):
            return Decision("known", "Something like it is already on your calendar at that time.")
        if not exact:
            report.review.append(_record(found, mail, "pending"))
            return Decision("review", "The email describes it without a booking, so you were asked."
                            if found.origin == "listing" else "Read from ordinary text, so you were asked.")
        _put_on_calendar({"calendar_uid": found.uid, **_row(found)})
        _record(found, mail, "added")
        for guess in earlier:
            if guess["status"] == "pending":
                mail_store.decide(guess["id"], "superseded")
                if guess["id"] in report.review:
                    report.review.remove(guess["id"])
        _log_change("create", found.uid, found)
        report.added.append(describe(_as_dict(found)))
        return Decision("added", "From a calendar attachment." if found.origin == "attachment"
                        else "From the booking data in the email.")


# --- the user's answer --------------------------------------------------------------

class AlreadyDecided(Exception):
    pass


def _pending(event_id: str) -> dict:
    event = mail_store.get_event(event_id)
    if event is None:
        raise KeyError(event_id)
    if event["status"] != "pending":
        raise AlreadyDecided(event["status"])
    return event


def approve(event_id: str, title: Optional[str] = None, start: Optional[datetime] = None,
            location: Optional[str] = None) -> None:
    """Yes to a suggestion, with any corrections. Blocking."""
    with _event_lock:
        event = _pending(event_id)
        uid = event["calendar_uid"]
        if event["action"] == "cancel":
            if "RECURRENCE-ID" in event["ics"]:
                series = _calendar(caldav_client.get_ics, uid)
                if series is not None:
                    gone = event["ics"]
                    if "STATUS:CANCELLED" not in gone:
                        gone = _mark_cancelled(gone)
                    _calendar(caldav_client.save_ics, uid, caldav_client.merge_occurrence(series, gone))
                    _log_change("update", uid, event)
            else:
                result = _calendar(caldav_client.delete_event, uid)
                if not result.get("success") and result.get("message") != "Event did not exist.":
                    raise CalendarDown(str(result.get("error")))
                _log_change("delete", uid, event)
                booked = mail_store.find_by_key(event["source_key"])
                if booked:
                    mail_store.decide(booked["id"], "cancelled")
            mail_store.decide(event_id, "added")
            return
        if title is not None or start is not None or location is not None:
            event = {**event, **_corrected(event, title, start, location)}
        _put_on_calendar(event)
        mail_store.update_event(event_id, **{k: event[k] for k in ("title", "start", "end", "all_day", "location", "ics")})
        mail_store.decide(event_id, "added")
        _log_change("create", uid, event)


def _mark_cancelled(ics: str) -> str:
    calendar = Calendar.from_ical(ics)
    for component in calendar.walk("VEVENT"):
        component.pop("STATUS", None)
        component.add("STATUS", "CANCELLED")
    return calendar.to_ical().decode()


def _corrected(event: dict, title: Optional[str], start: Optional[datetime], location: Optional[str]) -> dict:
    calendar = Calendar.from_ical(event["ics"])
    component = calendar.walk("VEVENT")[0]

    def put(name, value):
        component.pop(name, None)
        if value:
            component.add(name, value)

    if title is not None:
        put("SUMMARY", title)
    if location is not None:
        put("LOCATION", location)
    if start is not None:
        begins, ends = event_bounds(event)
        length = mail_parse.DEFAULT_LENGTH if event["all_day"] else ends - begins
        put("DTSTART", start.astimezone(timezone.utc))
        put("DTEND", (start + length).astimezone(timezone.utc))
        component.pop("DURATION", None)
        component.pop("STATUS", None)  # the user has set the time, so it is no longer tentative
    ics = calendar.to_ical().decode()
    parsed = caldav_client.parse_ics(ics)
    return {
        "ics": ics, "title": parsed.get("summary") or event["title"], "location": parsed.get("location") or "",
        "start": parsed["start"], "end": parsed["end"], "all_day": int(parsed["all_day"]),
    }


def dismiss(event_id: str) -> None:
    with _event_lock:
        _pending(event_id)
        mail_store.decide(event_id, "dismissed")


def waiting_for_answer() -> list[dict]:
    """The review queue, soonest first. One whose time has passed drops out."""
    now = datetime.now(timezone.utc)
    return [e for e in mail_store.list_events("pending")
            if "RRULE" in e["ics"] or event_bounds(e)[1] > now]


# --- wording ------------------------------------------------------------------------

def describe(event: dict) -> str:
    """"Metropolis, Saturday 6 March, 7:00 PM" for a push or the morning message."""
    start = event_bounds(event)[0].astimezone(settings.zoneinfo())
    text = f"{event.get('summary') or event.get('title')}, {start:%A} {start.day} {start:%B}"
    if start.year != datetime.now(settings.zoneinfo()).year:
        text += f" {start.year}"
    return text if event.get("all_day") else f"{text}, {start:%-I:%M %p}"


def _question(event: dict) -> str:
    if event["action"] == "cancel":
        return f"Cancelled? {describe(event)}"
    return describe(event) + (" (time is a guess)" if event["time_guessed"] else "")


def morning_section(now: Optional[datetime] = None) -> str:
    """What email put on the calendar in the last day, and what still waits."""
    now = now or datetime.now(timezone.utc)
    added = [e for e in mail_store.list_events("added", action="add", since=int(now.timestamp()) - 24 * 60 * 60)
             if event_bounds(e)[1] > now]
    waiting = waiting_for_answer()
    lines = [f"- {describe(e)}" for e in added]
    if waiting:
        lines.append(f"- {len(waiting)} waiting for your yes or no: " + "; ".join(_question(e) for e in waiting[:3])
                     + ("; ..." if len(waiting) > 3 else ""))
    return "\n".join(lines)


def _push(report: Report) -> None:
    if report.added:
        shown = report.added[:10]
        if len(report.added) > len(shown):
            shown.append(f"and {len(report.added) - len(shown)} more")
        send_gotify("On your calendar from email", "\n".join(f"- {line}" for line in shown), ADDED_PRIORITY)
    events = [e for e in map(mail_store.get_event, report.review) if e and e["status"] == "pending"]
    if not events:
        return
    base = settings.public_base_url.rstrip("/")
    if len(events) <= 3:  # one push each, opening that event's yes/no page
        for e in events:
            title = "Take this off your calendar?" if e["action"] == "cancel" else "Is this one of yours?"
            text = describe(e) + (" (time is a guess)" if e["time_guessed"] else "")
            if e["location"]:
                text += f"\n{e['location']}"
            text += f"\nFrom {e['sender']}: {e['subject']}"
            send_gotify(title, text, REVIEW_PRIORITY, f"{base}/static/mail-event.html?id={e['id']}" if base else None)
    else:
        lines = [f"- {_question(e)}" for e in events[:10]]
        if len(events) > 10:
            lines.append(f"- and {len(events) - 10} more")
        send_gotify(f"{len(events)} events from email to check", "\n".join(lines), REVIEW_PRIORITY,
                    f"{base}/upcoming" if base else None)


# --- one run ------------------------------------------------------------------------

def _mail_fields(account: str, message_id: str, sender: str, subject: str, link: str) -> dict:
    return {"account": account, "message_id": message_id, "sender": sender, "subject": subject, "link": link}


def _handle_all(events: list[FoundEvent], mail: dict, report: Report) -> tuple[str, list[dict]]:
    """The email's outcome, and what was decided about each event in it."""
    found = []
    for event in events:
        decision = handle_event(event, mail, report)
        found.append({"what": describe(_as_dict(event)), "quote": event.quote, **decision._asdict()})
    outcome = min((f["outcome"] for f in found), key=_OUTCOMES.index) if found else "nothing"
    return outcome, found


def _process_message(source, ref, raw: bytes, report: Report) -> None:
    account = source.account
    message = mail_parse.parse_email(raw)
    if mail_store.is_seen(account, message.message_id):
        return
    seen = {"received_at": int(message.sent.timestamp()), "sender": message.sender, "subject": message.subject,
            "link": ref.link or mail_parse.message_link(message, account)}

    def record(outcome: str, why: str = "", body: Optional[str] = None, **detail) -> None:
        mail_store.record_seen(account, message.message_id, outcome, body=body, detail={"why": why, **detail}, **seen)

    # All Mail holds what the user sent as well. Mail to oneself still counts.
    if source.address and message.sender_address == source.address.lower() \
            and message.sender_address not in message.recipients:
        return record("sent", "You sent it.")
    events = [mail_parse.with_note(e, message, seen["link"]) for e in mail_parse.exact_events(message)]
    if events:
        mail = _mail_fields(account, message.message_id, message.sender, message.subject, seen["link"])
        outcome, found = _handle_all(events, mail, report)
        return record(outcome, found=found)
    triage = mail_extract.looks_like_booking(message.subject, message.text, message.bulk)
    if triage.worth_reading:
        record("waiting", triage.why, mail_extract.excerpt(message.text))
    else:
        record("nothing", triage.why)


def _read_account(source, report: Report) -> None:
    with source.session():
        for ref in source.list_new(mail_store.get_account(source.account)["cursor"]):
            if not (ref.message_id and mail_store.is_seen(source.account, ref.message_id)):
                raw = source.get(ref)
                problem = "It is over 25 MB, or was deleted before it could be read." if raw is None else None
                if raw is not None:
                    try:
                        _process_message(source, ref, raw, report)
                    except (CalendarDown, mail_sources.MailError):
                        raise
                    except Exception as e:
                        # One strange email must not stop all the mail after it.
                        logger.exception("Skipping an email in %s that could not be read", source.account)
                        problem = f"{type(e).__name__}: {e}"
                if problem:
                    mail_store.record_seen(source.account, ref.message_id or f"{ref.cursor}/{ref.id}", "failed",
                                           received_at=int(time.time()), link=ref.link,
                                           detail={"why": "The email itself could not be read.", "error": problem})
            mail_store.set_cursor(source.account, ref.cursor)


def _read_accounts(report: Report) -> None:
    for source in mail_sources.configured_sources():
        label = mail_sources.LABELS[source.account]
        try:
            _read_account(source, report)
        except Exception as e:
            reason = f"The calendar did not answer: {e}" if isinstance(e, CalendarDown) else str(e)
            if not isinstance(e, (CalendarDown, mail_sources.MailError)):
                logger.exception("Checking %s mail failed", label)
                reason = f"{type(e).__name__}: {e}"
            logger.warning("Checking %s mail failed: %s", label, reason)
            mail_store.note_problem(CALENDAR if isinstance(e, CalendarDown) else label, reason)
            if mail_store.note_failure(source.account, reason) == FAILURES_BEFORE_PUSH:
                notify_error(f"{label} email has not been readable for an hour, so events in it are being missed",
                             RuntimeError(reason))
        else:
            mail_store.note_success(source.account)
            mail_store.solve_problems(label)


def _read_waiting(report: Report) -> None:
    """Has the model read the emails waiting for it. Stops at the first sign
    that LM Studio is off; they are still there next time."""
    for row in mail_store.list_waiting(MODEL_READS_PER_RUN):
        where = (row["account"], row["message_id"])
        started = time.monotonic()
        try:
            sent = datetime.fromtimestamp(row["received_at"], tz=timezone.utc)
            reading = mail_extract.read_events(
                f"{row['account']}:{row['message_id']}", row["sender"], row["subject"], row["body"] or "", sent
            )
        except openai.APIConnectionError as e:
            if not isinstance(e, openai.APITimeoutError):
                logger.warning("LM Studio is not reachable; %d email(s) wait for it.", mail_store.count_waiting())
                mail_store.note_problem(MODEL, "LM Studio is not reachable. The emails wait until it is.")
                return
            mail_store.note_problem(MODEL, "LM Studio took too long to answer.")
            _failed_read(where, e)
            return
        except openai.OpenAIError as e:  # e.g. the model would not load
            mail_store.note_problem(MODEL, f"LM Studio gave an error: {e}")
            _failed_read(where, e)
            return
        except Exception as e:
            _failed_read(where, e)
            continue
        mail_store.solve_problems(MODEL)
        mail = _mail_fields(*where, row["sender"], row["subject"], row["link"])
        noted = [replace(e, ics=mail_parse.add_source_note(e.ics, row["subject"], row["sender"], row["link"]))
                 for e in reading.events]
        outcome, found = _handle_all(noted, mail, report)
        mail_store.finish_waiting(
            *where, outcome, found=found, rejected=reading.rejected, note=reading.note, answer=reading.answer[:MAX_ANSWER],
            model=settings.lmstudio_writer_model or settings.lmstudio_chat_model,
            seconds=round(time.monotonic() - started, 1), error=None,
        )


def _failed_read(where: tuple[str, str], error: Exception) -> None:
    attempts = mail_store.note_attempt(*where, f"{type(error).__name__}: {error}")
    if isinstance(error, mail_extract.UnreadableAnswer):
        mail_store.update_detail(*where, answer=error.answer[:MAX_ANSWER])
    logger.warning("The model could not read an email (attempt %d): %s", attempts, error)
    if attempts >= MODEL_ATTEMPTS:
        mail_store.finish_waiting(*where, "failed")


def _run() -> None:
    report = Report()
    try:
        mail_store.prune()
        _read_accounts(report)
        _read_waiting(report)
    except CalendarDown as e:
        logger.warning("The calendar did not answer; the remaining emails wait: %s", e)
        mail_store.note_problem(CALENDAR, f"The calendar did not answer: {e}")
    finally:
        _push(report)


async def check_mail() -> None:
    async with _run_lock:
        try:
            await asyncio.to_thread(_run)
        except Exception as e:
            logger.exception("Checking email for events failed")
            await asyncio.to_thread(notify_error, "Checking email for events failed", e)


def is_running() -> bool:
    return _run_lock.locked()


def request_check() -> None:
    """Check now, in the background."""
    if scheduler.get_job(JOB_ID) is not None:
        scheduler.modify_job(JOB_ID, next_run_time=datetime.now(timezone.utc))

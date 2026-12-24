"""
routes/mail.py
--------------
Events from email: the log of every email looked at, the mailboxes and how their last check went, signing in to
Outlook.com, and the queue of found events waiting for a yes or no.

The /mail/link/{id} routes are the same yes or no for static/mail-event.html,
opened from a push with no login. Like the check-in links they are gated only
by the id, which is random, and stop working once the event is decided.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

import auth
from jobs import mail_ingest
from utils import mail_sources, mail_store
from utils.caldav_client import event_bounds
from utils.datetime import parse_local_datetime

router = APIRouter()
private = APIRouter(dependencies=[Depends(auth.require_session_or_token)])

# How the Email page sorts the outcomes in mail_seen.
MailGroup = Literal["event", "asked", "known", "nothing", "waiting", "failed"]
GROUPS: dict[MailGroup, tuple[str, ...]] = {
    "event": ("added", "updated"),
    "asked": ("review",),
    "known": ("known", "past"),
    "nothing": ("nothing", "sent"),
    "waiting": ("waiting",),
    "failed": ("failed",),
}


class MailAccount(BaseModel):
    id: str
    label: str
    configured: bool  # its settings are in the environment file
    signed_in: bool
    last_ok: Optional[int]  # epoch seconds
    error: Optional[str]


class Problem(BaseModel):
    id: int
    source: str  # a mailbox, "Writer model" or "Calendar"
    message: str
    first_at: int
    last_at: int
    times: int
    solved_at: Optional[int]


class DecidedEvent(BaseModel):
    what: str  # title and time
    outcome: str
    why: str
    quote: str = ""


class RejectedEvent(BaseModel):
    title: str
    date: str
    quote: str
    why: str


class LoggedMail(BaseModel):
    """One email and how it was dealt with."""

    account: str
    message_id: str
    received_at: int
    handled_at: int
    sender: str
    subject: str
    link: str
    outcome: str  # added, updated, review, known, past, nothing, sent, waiting or failed
    why: str = ""
    found: list[DecidedEvent] = []
    # The rest only if the writer model read it.
    rejected: list[RejectedEvent] = []
    note: str = ""  # its own reason
    answer: str = ""
    model: str = ""
    seconds: Optional[float] = None
    error: Optional[str] = None
    attempts: int
    body: Optional[str]  # what it was given to read


class MailLog(BaseModel):
    counts: dict[MailGroup, int]
    mails: list[LoggedMail]


class MailStatus(BaseModel):
    accounts: list[MailAccount]
    checking: bool
    waiting: int  # emails the model has still to read
    problems: list[Problem]  # ongoing ones first


class FoundEvent(BaseModel):
    id: str
    action: Literal["add", "cancel"]
    title: str
    start: int  # epoch seconds; local midnight for an all-day event
    end: int
    all_day: bool
    time_guessed: bool
    location: str
    quote: str
    account: str
    sender: str
    subject: str
    link: str


class Correction(BaseModel):
    title: Optional[str] = None
    start: Optional[str] = None  # local "YYYY-MM-DD HH:MM"
    location: Optional[str] = None


class SignInCode(BaseModel):
    user_code: str
    verification_uri: str
    interval: int  # seconds between calls to /mail/outlook/sign-in/finish


class SignInState(BaseModel):
    signed_in: bool


class Done(BaseModel):
    status: str


def _status() -> dict:
    accounts = []
    for account, label in mail_sources.LABELS.items():
        state = mail_store.get_account(account)
        configured = mail_sources.is_configured(account)
        accounts.append({
            "id": account, "label": label, "configured": configured,
            "signed_in": configured and (account != "outlook" or bool(state["token"])),
            "last_ok": state["last_ok"], "error": state["error"] if configured else None,
        })
    return {
        "accounts": accounts, "checking": mail_ingest.is_running(), "waiting": mail_store.count_waiting(),
        "problems": mail_store.list_problems(),
    }


def _shown(event: dict) -> dict:
    start, end = event_bounds(event)
    return {**event, "start": int(start.timestamp()), "end": int(end.timestamp()),
            "account": mail_sources.LABELS.get(event["account"], event["account"])}


async def _decide(call, *args) -> dict:
    try:
        await asyncio.to_thread(call, *args)
    except KeyError:
        raise HTTPException(status_code=404, detail="There is no such event.")
    except mail_ingest.AlreadyDecided:
        raise HTTPException(status_code=409, detail="This one has already been answered.")
    except mail_ingest.CalendarDown:
        raise HTTPException(status_code=502, detail="The calendar did not answer. Try again in a minute.")
    return {"status": "saved"}


@private.get("/mail", response_model=MailStatus)
async def mail_status():
    return await asyncio.to_thread(_status)


def _log(group: Optional[MailGroup], limit: int, offset: int) -> dict:
    seen = mail_store.count_seen()
    mails = mail_store.list_seen(GROUPS[group] if group else (), limit, offset)
    return {
        "counts": {name: sum(seen.get(o, 0) for o in outcomes) for name, outcomes in GROUPS.items()},
        "mails": [{**m, **m["detail"], "account": mail_sources.LABELS.get(m["account"], m["account"])} for m in mails],
    }


@private.get("/mail/log", response_model=MailLog)
async def mail_log(
    group: Optional[MailGroup] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """Every email looked at, newest first, with what was decided and why."""
    return await asyncio.to_thread(_log, group, limit, offset)


@private.post("/mail/check", response_model=Done, status_code=202)
async def check_now():
    mail_ingest.request_check()
    return {"status": "started"}


@private.get("/mail/events", response_model=list[FoundEvent])
async def events_to_review():
    return [_shown(e) for e in await asyncio.to_thread(mail_ingest.waiting_for_answer)]


@private.post("/mail/events/{event_id}/approve", response_model=Done)
async def approve_event(event_id: str, correction: Correction):
    start = None
    if correction.start is not None:
        try:
            start = parse_local_datetime(correction.start)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"couldn't understand the time '{correction.start}'")
        if start <= datetime.now(timezone.utc):
            raise HTTPException(status_code=422, detail="that time has already passed")
    title = correction.title.strip() if correction.title is not None else None
    if title == "":
        raise HTTPException(status_code=422, detail="title cannot be empty")
    location = correction.location.strip() if correction.location is not None else None
    return await _decide(mail_ingest.approve, event_id, title, start, location)


@private.post("/mail/events/{event_id}/dismiss", response_model=Done)
async def dismiss_event(event_id: str):
    return await _decide(mail_ingest.dismiss, event_id)


# --- Outlook.com sign-in ---------------------------------------------------------

@private.post("/mail/outlook/sign-in", response_model=SignInCode)
async def start_outlook_sign_in():
    if not mail_sources.is_configured("outlook"):
        raise HTTPException(status_code=409, detail="OUTLOOK_CLIENT_ID is not set.")
    try:
        started = await asyncio.to_thread(mail_sources.start_sign_in)
    except mail_sources.MailError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"user_code": started.user_code, "verification_uri": started.verification_uri, "interval": started.interval}


@private.post("/mail/outlook/sign-in/finish", response_model=SignInState)
async def finish_outlook_sign_in():
    """Asks Microsoft whether the code has been entered yet."""
    try:
        signed_in = await asyncio.to_thread(mail_sources.finish_sign_in)
    except mail_sources.MailError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if signed_in:
        mail_ingest.request_check()
    return {"signed_in": signed_in}


@private.post("/mail/outlook/sign-out", response_model=Done)
async def sign_out_of_outlook():
    await asyncio.to_thread(mail_store.forget_account, "outlook")
    return {"status": "signed out"}


# --- from the push ----------------------------------------------------------------

@router.get("/mail/link/{event_id}", response_model=FoundEvent)
async def linked_event(event_id: str):
    event = await asyncio.to_thread(mail_store.get_event, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="There is no such event.")
    if event["status"] != "pending":
        raise HTTPException(status_code=409, detail="This one has already been answered.")
    return _shown(event)


@router.post("/mail/link/{event_id}/approve", response_model=Done)
async def approve_linked(event_id: str):
    return await _decide(mail_ingest.approve, event_id)


@router.post("/mail/link/{event_id}/dismiss", response_model=Done)
async def dismiss_linked(event_id: str):
    return await _decide(mail_ingest.dismiss, event_id)


router.include_router(private)

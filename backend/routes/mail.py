"""
routes/mail.py
--------------
Events from email: the mailboxes and how their last check went, signing in to
Outlook.com, and the queue of found events waiting for a yes or no.

The /mail/link/{id} routes are the same yes or no for static/mail-event.html,
opened from a push with no login. Like the check-in links they are gated only
by the id, which is random, and stop working once the event is decided.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import auth
from jobs import mail_ingest
from utils import mail_sources, mail_store
from utils.caldav_client import event_bounds
from utils.datetime import parse_local_datetime

router = APIRouter()
private = APIRouter(dependencies=[Depends(auth.require_session_or_token)])

FAILED_SHOWN_SECONDS = 14 * 24 * 60 * 60


class MailAccount(BaseModel):
    id: str
    label: str
    configured: bool  # its settings are in the environment file
    signed_in: bool
    last_ok: Optional[int]  # epoch seconds
    error: Optional[str]


class UnreadMail(BaseModel):
    account: str
    sender: str
    subject: str
    link: str


class MailStatus(BaseModel):
    accounts: list[MailAccount]
    checking: bool
    waiting: int  # emails the model has still to read
    failed: list[UnreadMail]  # recent ones it could not make sense of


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
        "failed": mail_store.list_failed(int(time.time()) - FAILED_SHOWN_SECONDS),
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

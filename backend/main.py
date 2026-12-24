"""
Personal Assistant — FastAPI + LangGraph
----------------------------------------
"""
import os
import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

import uvicorn
from apscheduler.jobstores.base import JobLookupError
from apscheduler.triggers.date import DateTrigger
from dotenv import load_dotenv
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Request,
)
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel, model_validator
from starlette.middleware.sessions import SessionMiddleware

# Load .env before anything that reads os.environ (i.e. before agent imports)
load_dotenv()

from utils.logging import configure_logging

# Configured before any other app module is imported, so every logger
# created at import time (module-level `logging.getLogger(__name__)`
# calls) already has the right level/handler via the root logger.
configure_logging()

logger = logging.getLogger(__name__)

# .env.example documents these same strings as the sample values — so an
# unedited value isn't just "unset", it's a real, publicly-known
# credential/key. Refuse to start rather than silently running with any
# of them.
_PLACEHOLDER_API_TOKEN = "YOUR_SUPER_SECRET_SECURE_TOKEN"
_PLACEHOLDER_DASHBOARD_PASSWORD = "CHANGE_ME_DASHBOARD_PASSWORD"
_PLACEHOLDER_SESSION_SECRET_KEY = "CHANGE_ME_SESSION_SECRET_KEY"
if os.environ.get("API_TOKEN") == _PLACEHOLDER_API_TOKEN:
    raise RuntimeError(
        "API_TOKEN is still set to the placeholder value from .env.example. "
        "Set it to a real, private secret before starting the app."
    )
if os.environ.get("DASHBOARD_PASSWORD") == _PLACEHOLDER_DASHBOARD_PASSWORD:
    raise RuntimeError(
        "DASHBOARD_PASSWORD is still set to the placeholder value from .env.example. "
        "Set it to a real, private password before starting the app."
    )
if os.environ.get("SESSION_SECRET_KEY") in (None, _PLACEHOLDER_SESSION_SECRET_KEY):
    raise RuntimeError(
        "SESSION_SECRET_KEY is unset or still the placeholder value from .env.example. "
        "Set it to a real, private random string before starting the app."
    )

import auth
from agent.graph import build_graph
from agent.runtime import (
    app_state,
    clear_thread,
    create_new_thread,
    get_thread_messages,
    get_thread_size,
    run_agent,
)
from agent.scheduler import (
    bedtime_trigger,
    captures_due_trigger,
    calendar_sync_trigger,
    checkin_start_trigger,
    evening_trigger,
    mail_trigger,
    monthly_trigger,
    morning_trigger,
    reschedule_time_jobs,
    scheduler,
    weekly_trigger,
)
from agent.settings import (
    apply_persisted,
    is_valid_clock_time,
    is_valid_monthly_review_timing,
    is_valid_poll_interval_seconds,
    is_valid_max_history_tokens,
    is_valid_sync_interval_minutes,
    is_valid_timezone,
    settings,
)
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from jobs import checkin as checkin_jobs
from jobs.bedtime import send_bedtime_reminder
from jobs.captures_due import nudge_due_captures
from jobs.calendar_sync import SYNC_JOB_ID, request_sync, sync_event_alarms
from jobs.day_start import start_of_day_setup
from jobs.device_sync import build_sync_payload
from jobs.evening import send_evening_message
from jobs.mail_ingest import JOB_ID as MAIL_JOB_ID, check_mail
from jobs.morning import send_morning_message
from jobs.reviews import send_monthly_review, send_weekly_review
from jobs.reminders import fire_reminder

from utils import (
    alarms_store,
    alert_sounds_store,
    captures_store,
    checkins_store,
    device_errors_store,
    device_state,
    mail_store,
    plans_store,
    reminders_store,
    settings_store,
    reviews,
    task_library_store,
    writer_log,
)
from utils import caldav_client, transcription
from utils.caldav_client import ensure_collection_exists
from utils.datetime import parse_local_datetime
from utils.event_types import clean_default_alerts
from utils.lmstudio_client import LmStudioModel, fetch_models as fetch_lmstudio_models
from utils.notify import notify_device_error

from voice import router as voice_router
from routes.transcribe import router as transcribe_router
from routes.alert_sounds import router as alert_sounds_router
from routes.reflection import router as reflection_router
from routes.day_planning import router as day_planning_router
from routes.task_library import router as task_library_router
from routes.captures import router as captures_router
from routes.today import router as today_router
from routes.history import router as history_router
from routes.calendar_events import router as calendar_events_router
from routes.upcoming import router as upcoming_router
from routes.mail import router as mail_router
from routes.admin import router as admin_router
from routes.firmware import router as firmware_router

# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

async def _warm_whisper() -> None:
    try:
        await asyncio.to_thread(transcription.get_model)
    except Exception:
        logger.exception("Could not load the Whisper model; voice requests will retry on first use.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # app.db (utils/db.py) and memory.db resolve their paths as "data/<name>" relative to cwd — local dev and Docker
    # alike (see docker-compose.yml's matching bind-mount targets) — so
    # this has to exist before the very first one connects.
    Path("data").mkdir(exist_ok=True)

    # Warm the Whisper model in the background so the first voice request
    # doesn't pay for the load (or the first-run download).
    asyncio.create_task(_warm_whisper())

    # Load saved settings before anything below reads one — in
    # particular before the cron jobs are registered further down, since
    # the trigger builders bake the configured times in at add_job() time.
    for store in (
        settings_store, reminders_store, checkins_store, task_library_store,
        alert_sounds_store, device_state, device_errors_store, writer_log,
        captures_store, plans_store, reviews, alarms_store, mail_store,
    ):
        await asyncio.to_thread(store.init_db)
    apply_persisted(await asyncio.to_thread(settings_store.load_all))
    # The scheduler is built at import with the default zone; adopt the saved one.
    scheduler.configure(timezone=settings.zoneinfo())

    # Best-effort: creates the calendar collection at CALDAV_URL if it
    # doesn't exist yet (fresh Radicale instance, or a first-run against
    # any other compliant CalDAV server), so there's no separate manual
    # "create the calendar" step. Never blocks startup — some servers may
    # not support bare MKCALENDAR, in which case the collection still needs
    # to be created manually as before, but that's opt-in on failure, not
    # fatal.
    caldav_setup = await asyncio.to_thread(ensure_collection_exists)
    if not caldav_setup["success"]:
        logger.warning(
            "Could not auto-create the CalDAV collection at startup (status %s): %s. "
            "If this is a fresh calendar, create it manually via your CalDAV server's "
            "own tools before the agent's calendar tools will work.",
            caldav_setup.get("status_code"),
            caldav_setup.get("error"),
        )

    async with AsyncSqliteSaver.from_conn_string("data/memory.db") as checkpointer:
        app_state.graph = build_graph(checkpointer)

        scheduler.add_job(
            send_morning_message,
            trigger=morning_trigger(),
            id="morning_message",
            replace_existing=True,
        )
        scheduler.add_job(
            send_evening_message,
            trigger=evening_trigger(),
            id="evening_message",
            replace_existing=True,
        )
        scheduler.add_job(
            send_weekly_review,
            trigger=weekly_trigger(),
            id="weekly_review",
            replace_existing=True,
        )
        scheduler.add_job(
            send_monthly_review,
            trigger=monthly_trigger(),
            id="monthly_review",
            replace_existing=True,
        )
        scheduler.add_job(
            send_bedtime_reminder,
            trigger=bedtime_trigger(),
            id="bedtime_reminder",
            replace_existing=True,
        )
        scheduler.add_job(
            nudge_due_captures,
            trigger=captures_due_trigger(),
            id="captures_due",
            replace_existing=True,
        )
        # next_run_time=now: also runs once immediately at startup, so an
        # event added/changed/removed manually (directly in a calendar app, not through
        # the agent) while the app was down gets picked up right away
        # rather than waiting up to settings.calendar_sync_interval_minutes.
        scheduler.add_job(
            sync_event_alarms,
            trigger=calendar_sync_trigger(),
            id=SYNC_JOB_ID,
            replace_existing=True,
            # Two, so a run asked for while one is going (request_sync) waits
            # for it instead of being dropped.
            max_instances=2,
            next_run_time=datetime.now(timezone.utc),
        )

        caldav_client.on_change = request_sync

        # Two instances for the same reason: "Check now" may land mid-run.
        scheduler.add_job(
            check_mail,
            trigger=mail_trigger(),
            id=MAIL_JOB_ID,
            replace_existing=True,
            max_instances=2,
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30),
        )

        # Re-hydrate ad-hoc reminders (agent/tools/alerts.py's set_reminder/
        # set_timer) across restarts — the DB is the source of truth, the
        # scheduler's in-memory jobs are not. Anything already overdue (the
        # app was down past its fire time) fires now rather than being
        # silently dropped.
        for reminder in await asyncio.to_thread(reminders_store.list_pending):
            due_local = datetime.fromtimestamp(reminder["due_at"], tz=timezone.utc)
            if due_local <= datetime.now(timezone.utc):
                await fire_reminder(reminder["id"])
            else:
                scheduler.add_job(
                    fire_reminder,
                    trigger=DateTrigger(run_date=due_local),
                    args=[reminder["id"]],
                    id=f"reminder:{reminder['id']}",
                    replace_existing=True,
                )

        scheduler.add_job(
            start_of_day_setup,
            trigger=checkin_start_trigger(),
            id="day_start",
            replace_existing=True,
        )

        # Re-hydrate mental-health check-in jobs (jobs/checkin.py) across
        # restarts, same reasoning as the reminders block above — the DB is
        # the source of truth. Expiry timers first, then not-yet-fired
        # one-shots, then a startup catch-up call in case the app was down
        # through today's checkin_start_time (start_of_day_setup is idempotent).
        for fired in await asyncio.to_thread(checkins_store.list_fired_awaiting_response):
            expire_at = datetime.fromtimestamp(fired["fired_at"], tz=timezone.utc) + checkin_jobs.CHECKIN_EXPIRY
            if expire_at <= datetime.now(timezone.utc):
                await checkin_jobs.expire_checkin(fired["id"])
            else:
                scheduler.add_job(
                    checkin_jobs.expire_checkin,
                    trigger=DateTrigger(run_date=expire_at),
                    args=[fired["id"]],
                    id=f"checkin_expire:{fired['id']}",
                    replace_existing=True,
                )
        for pending in await asyncio.to_thread(checkins_store.list_pending_unfired):
            due = datetime.fromtimestamp(pending["scheduled_at"], tz=timezone.utc)
            if due <= datetime.now(timezone.utc):
                await checkin_jobs.fire_checkin(pending["id"])
            else:
                scheduler.add_job(
                    checkin_jobs.fire_checkin,
                    trigger=DateTrigger(run_date=due),
                    args=[pending["id"]],
                    id=f"checkin:{pending['id']}",
                    replace_existing=True,
                )
        await start_of_day_setup()

        scheduler.start()

        yield

        scheduler.shutdown(wait=False)


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ["SESSION_SECRET_KEY"],
    session_cookie="TRACKdeck_session",
    max_age=int(os.environ.get("SESSION_MAX_AGE_DAYS", "30")) * 24 * 60 * 60,
    # "strict" (not "lax") since this is a single-user dashboard with no
    # legitimate cross-site-linking-in use case — the cookie mechanism's
    # strongest built-in CSRF mitigation, at the cost of one click's worth
    # of re-auth flash if you follow a link to the dashboard from another
    # origin while already logged in (the session cookie doesn't ride
    # along on that first cross-site navigation; a same-origin request
    # right after re-attaches it normally).
    same_site="strict",
    https_only=os.environ.get("SESSION_COOKIE_SECURE", "false").strip().lower() in ("1", "true", "yes", "on"),
)


# A handful of SPA client routes happen to share an exact path with an
# existing JSON API route — GET /settings, /reminders, /projects,
# /activity-log all serve data at that path *and* are top-level React
# Router routes. A plain top-level browser navigation to one of these
# (typed in the address bar, a bookmark, a page refresh) needs the SPA
# shell, not the JSON the same path returns to a fetch() call — and
# since both are plain GETs, method alone can't disambiguate them.
# Browsers reliably mark a real navigation via `Accept: text/html`,
# which fetch() doesn't send (it defaults to `*/*`), so branch on that
# instead of renaming either side's routes — this runs as middleware
# (before routing) rather than per-route, since it needs to win against
# routes that would otherwise match first by registration order.
# The built dashboard (dashboard/ in this repo, `npm run build`). Docker sets
# DASHBOARD_DIST to where the image copies it; local dev finds the sibling
# folder next to backend/.
DASHBOARD_DIST = Path(os.environ.get("DASHBOARD_DIST") or Path(__file__).resolve().parent.parent / "dashboard" / "dist")
_SPA_INDEX = DASHBOARD_DIST / "index.html"

_SPA_PASSTHROUGH_PREFIXES = ("/static", "/assets", "/docs", "/redoc", "/openapi.json")


@app.middleware("http")
async def prefer_spa_for_html_navigation(request: Request, call_next):
    if (
        request.method == "GET"
        and "text/html" in request.headers.get("accept", "")
        and not request.url.path.startswith(_SPA_PASSTHROUGH_PREFIXES)
    ):
        # Without these the browser may keep the page under a URL such as
        # /settings and hand it back to the page's own JSON request for it.
        return FileResponse(_SPA_INDEX, headers={"Cache-Control": "no-cache", "Vary": "Accept"})
    return await call_next(request)


app.include_router(voice_router)  # /voice
app.include_router(transcribe_router)  # /transcribe
app.include_router(alert_sounds_router)  # /alert-sounds, /device/alert-sounds/{id}
app.include_router(reflection_router)  # /reflection
app.include_router(day_planning_router)  # /day-plans/run
app.include_router(task_library_router)  # /task-library
app.include_router(captures_router)  # /captures
app.include_router(today_router)  # /today
app.include_router(history_router)  # /history/days, /history/reviews
app.include_router(calendar_events_router)  # /calendar-events
app.include_router(upcoming_router)  # /upcoming
app.include_router(mail_router)  # /mail
app.include_router(admin_router)  # /admin/jobs, /admin/device, /admin/device-errors, /admin/writer-log
app.include_router(firmware_router)  # /admin/firmware


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class TextRequest(BaseModel):
    text: str
    # Optional manual override for testing conversation continuity from the
    # browser UI. The ESP32 never sends this — its calls always go through
    # agent.runtime.resolve_thread_id()'s automatic session logic.
    thread_id: str | None = None
    # For testing the ESP32's eventual behavior: forces the agent to never
    # end on a clarifying question, since real hardware has no way to hear
    # a follow-up.
    one_shot: bool = False
    # "day_planning" | None — switches to a different active system-prompt
    # mode. Used by the dashboard's day-planning page, which also passes a
    # fixed thread_id ("day_planning:<date>") so those conversations stay
    # continuous across visits.
    mode: str | None = None


class AssistantResponse(BaseModel):
    reply: str
    thread_id: str


class NewThreadResponse(BaseModel):
    thread_id: str


class ThreadMessage(BaseModel):
    role: str
    content: str


class ThreadMessagesResponse(BaseModel):
    messages: list[ThreadMessage]


class ThreadSizeResponse(BaseModel):
    message_count: int
    estimated_tokens: int
    budget_tokens: int


class Reminder(BaseModel):
    id: str
    message: str
    due_at: int
    status: str
    created_at: int
    event_uid: str | None
    alert_sound_id: str | None


class RemindersResponse(BaseModel):
    reminders: list[Reminder]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

# static/ holds the two pages opened from a push, checkin.html and
# mail-event.html (same reasoning for both), and the assets they depend on
# (css/theme.css, js/voiceInput.js) — the magic-link check-in page is
# deliberately excluded from the React SPA (see dashboard/ and the plan's
# §4/§7: it's reached from a bare Gotify push link, possibly in a bad
# moment, so it stays minimal/dependency-free rather than pulling in
# React/Query/Router). Keeping its exact URL means already-delivered
# push notifications never break.
app.mount("/static", StaticFiles(directory="static"), name="static")


class LoginRequest(BaseModel):
    password: str


@app.post("/login")
async def login(body: LoginRequest, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    auth.check_login_rate_limit(client_ip)
    if not auth.verify_password(body.password):
        auth.record_failed_login(client_ip)
        raise HTTPException(status_code=401, detail="Incorrect password")
    request.session["authenticated"] = True
    request.session["last_seen"] = time.time()
    return {"status": "ok"}


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return {"status": "ok"}


@app.post("/text", response_model=AssistantResponse)
async def handle_text(
    request: TextRequest, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    result = await run_agent(
        request.text,
        thread_id=request.thread_id,
        one_shot=request.one_shot,
        mode=request.mode,
    )
    return AssistantResponse(reply=result.reply, thread_id=result.thread_id)


@app.post("/threads/new", response_model=NewThreadResponse)
async def new_thread(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Start a fresh conversation (the chat page's "New chat" button)."""
    return {"thread_id": create_new_thread()}


@app.get("/threads/{thread_id}/messages", response_model=ThreadMessagesResponse)
async def thread_messages(
    thread_id: str, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    return {"messages": await get_thread_messages(thread_id)}


@app.get("/threads/{thread_id}/size", response_model=ThreadSizeResponse)
async def thread_size(
    thread_id: str, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    """Rough context-load readout so the dashboard can warn before a thread's
    history grows past what agent/graph.py's call_llm will trim it to."""
    return await get_thread_size(thread_id)


@app.delete("/threads/{thread_id}/messages")
async def clear_thread_route(
    thread_id: str, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    """Wipes this thread's checkpoint history so its next turn starts fresh
    — a deliberate reset, as opposed to call_llm's automatic gradual trim."""
    await clear_thread(thread_id)
    return {"status": "cleared"}


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "graph_ready": app_state.graph is not None,
        "scheduler_running": scheduler.running,
    }


class SettingsUpdate(BaseModel):
    # Fallback location for weather tools when none is named in the request.
    default_location: str | None = None
    # IANA timezone name — must be a valid zoneinfo key.
    timezone: str | None = None
    # "HH:MM" 24-hour local time the evening message fires. Changing this
    # reschedules the live APScheduler job, no restart needed.
    evening_time: str | None = None
    # "HH:MM" local time of the Sunday weekly review (also the monthly review's time).
    weekly_review_time: str | None = None
    # "last_evening" (evening of the month's last day) or "first_morning"
    # (morning of the 1st, covering the month just ended), each with its own time.
    monthly_review_timing: str | None = None
    monthly_review_evening_time: str | None = None
    monthly_review_morning_time: str | None = None
    # Recipient for the morning/evening/weekly/monthly emails (blank = none).
    email_to: str | None = None
    # Also save the evening message under Reviews/Daily/ (trial).
    daily_commentary: bool | None = None
    # Include the forecast in the morning message.
    weather_enabled: bool | None = None
    # "HH:MM" 24-hour local time the bedtime reminder fires. Same
    # rescheduling behavior as evening_time, separate job.
    bedtime: str | None = None
    # Minutes between calendar reminder-sync polls (jobs/calendar_sync.py).
    # Same rescheduling behavior as evening_time/bedtime, separate job.
    calendar_sync_interval_minutes: int | None = None
    # Event type -> minutes before the start its alarms ring
    # (utils/event_types.py). Types left out keep their current alerts.
    default_event_alerts: dict[str, list[int]] | None = None
    # "HH:MM" 24-hour local time the morning message goes out. Same
    # rescheduling behavior as evening_time, separate job.
    morning_time: str | None = None
    # "HH:MM" 24-hour local time the check-in window opens (see
    # jobs/checkin.py, jobs/day_start.py). Reschedules the day_start job.
    checkin_start_time: str | None = None
    # "HH:MM" 24-hour local time you get up; only the default start of a
    # generated day schedule (agent/tools/planning.py). No job to reschedule.
    wake_time: str | None = None
    # "HH:MM" 24-hour local time check-in prompts must stop firing by (see
    # jobs/checkin.py) — independent from bedtime, read fresh at
    # schedule-time so no APScheduler reschedule is needed.
    latest_checkin_time: str | None = None
    # Seconds between the ESP32-S3's deep-sleep wake/poll cycles (see
    # main.py's POST /device/sync). No APScheduler job to reschedule —
    # the device reads this on its next sync and self-schedules its own
    # sleep duration.
    device_poll_interval_seconds: int | None = None
    # Base URL for check-in magic links (jobs/checkin.py). Blank is a
    # valid "no click-through link" state, same as today.
    public_base_url: str | None = None
    # Self-hosted Gotify server URL (utils/notify.py). Blank is a valid
    # "not configured yet" state.
    gotify_url: str | None = None
    # Gotify app token (utils/notify.py). A real credential — GET
    # /settings never echoes it back, only whether one is set
    # (_current_settings' gotify_token_set). Sending it here replaces the
    # stored value; omit it entirely to leave the existing token alone.
    gotify_token: str | None = None
    # Approximate token budget for message history sent to the LLM each
    # turn (agent/graph.py's call_llm, via trim_messages). No rescheduling
    # — read fresh on every agent turn.
    max_history_tokens: int | None = None
    # Alert sound id pinned on generate_schedule_blocks' auto-created
    # boundary reminders (agent/settings.py's chime_alert_sound_id).
    # Blank is a valid "no pinned sound" state.
    chime_alert_sound_id: str | None = None
    # Which LM Studio model get_chat_llm()/call_llm build
    # (utils/lmstudio_client.py, GET /settings/models).
    lmstudio_chat_model: str | None = None
    # LM Studio model for user-read prose (morning/evening messages and reviews); blank = same as chat model.
    lmstudio_writer_model: str | None = None
    @model_validator(mode="after")
    def _check_values(self):
        if self.timezone is not None and not is_valid_timezone(self.timezone):
            raise ValueError(f"'{self.timezone}' is not a recognized IANA timezone name")
        for name in (
            "evening_time", "weekly_review_time",
            "monthly_review_evening_time", "monthly_review_morning_time",
        ):
            value = getattr(self, name)
            if value is not None and not is_valid_clock_time(value):
                raise ValueError(f"'{value}' is not a valid HH:MM 24-hour time")
        if self.monthly_review_timing is not None and not is_valid_monthly_review_timing(
            self.monthly_review_timing
        ):
            raise ValueError("monthly_review_timing must be 'last_evening' or 'first_morning'")
        if self.bedtime is not None and not is_valid_clock_time(self.bedtime):
            raise ValueError(f"'{self.bedtime}' is not a valid HH:MM 24-hour time")
        if self.calendar_sync_interval_minutes is not None and not is_valid_sync_interval_minutes(
            self.calendar_sync_interval_minutes
        ):
            raise ValueError("calendar_sync_interval_minutes must be between 1 and 1440")
        if self.default_event_alerts is not None:
            self.default_event_alerts = clean_default_alerts(self.default_event_alerts)
        for name in ("morning_time", "checkin_start_time", "wake_time"):
            value = getattr(self, name)
            if value is not None and not is_valid_clock_time(value):
                raise ValueError(f"'{value}' is not a valid HH:MM 24-hour time")
        if self.latest_checkin_time is not None and not is_valid_clock_time(self.latest_checkin_time):
            raise ValueError(f"'{self.latest_checkin_time}' is not a valid HH:MM 24-hour time")
        if self.device_poll_interval_seconds is not None and not is_valid_poll_interval_seconds(
            self.device_poll_interval_seconds
        ):
            raise ValueError("device_poll_interval_seconds must be between 30 and 86400")
        if self.default_location is not None and not self.default_location.strip():
            raise ValueError("default_location cannot be blank")
        if self.max_history_tokens is not None and not is_valid_max_history_tokens(
            self.max_history_tokens
        ):
            raise ValueError("max_history_tokens must be between 500 and 200000")
        return self


class SettingsResponse(BaseModel):
    default_location: str
    timezone: str
    evening_time: str
    weekly_review_time: str
    monthly_review_timing: str
    monthly_review_evening_time: str
    monthly_review_morning_time: str
    email_to: str
    daily_commentary: bool
    weather_enabled: bool
    bedtime: str
    calendar_sync_interval_minutes: int
    default_event_alerts: dict[str, list[int]]
    morning_time: str
    checkin_start_time: str
    wake_time: str
    latest_checkin_time: str
    device_poll_interval_seconds: int
    public_base_url: str
    gotify_url: str
    # Never the raw token — see _current_settings()'s comment.
    gotify_token_set: bool
    max_history_tokens: int
    chime_alert_sound_id: str
    lmstudio_chat_model: str
    lmstudio_writer_model: str


def _current_settings() -> dict:
    return {
        "default_location": settings.default_location,
        "timezone": settings.timezone,
        "evening_time": settings.evening_time,
        "weekly_review_time": settings.weekly_review_time,
        "monthly_review_timing": settings.monthly_review_timing,
        "monthly_review_evening_time": settings.monthly_review_evening_time,
        "monthly_review_morning_time": settings.monthly_review_morning_time,
        "email_to": settings.email_to,
        "daily_commentary": settings.daily_commentary,
        "weather_enabled": settings.weather_enabled,
        "bedtime": settings.bedtime,
        "calendar_sync_interval_minutes": settings.calendar_sync_interval_minutes,
        "default_event_alerts": settings.default_event_alerts,
        "morning_time": settings.morning_time,
        "checkin_start_time": settings.checkin_start_time,
        "wake_time": settings.wake_time,
        "latest_checkin_time": settings.latest_checkin_time,
        "device_poll_interval_seconds": settings.device_poll_interval_seconds,
        "public_base_url": settings.public_base_url,
        "gotify_url": settings.gotify_url,
        # Never echo the raw token back to the browser — just whether one
        # is configured, enough for the Settings page's placeholder text.
        "gotify_token_set": bool(settings.gotify_token),
        "max_history_tokens": settings.max_history_tokens,
        "chime_alert_sound_id": settings.chime_alert_sound_id,
        "lmstudio_chat_model": settings.lmstudio_chat_model,
        "lmstudio_writer_model": settings.lmstudio_writer_model,
    }


@app.get("/settings", response_model=SettingsResponse)
async def get_settings(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Current standing app-level toggles (as opposed to per-request
    options like one_shot)."""
    return _current_settings()


async def _apply_settings_update(update: SettingsUpdate) -> None:
    """Applies a SettingsUpdate to the live settings singleton, reschedules
    any affected APScheduler jobs, and persists changed fields to
    app.db."""
    changed: dict[str, str] = {}

    if update.default_location is not None:
        settings.default_location = update.default_location.strip()
        changed["default_location"] = settings.default_location

    reschedule_ids: set[str] = set()
    if update.timezone is not None:
        reschedule_ids.update(
            ["morning_message", "evening_message", "weekly_review", "monthly_review",
             "bedtime_reminder", "captures_due", "day_start"]
        )
    reschedule_calendar_sync = update.calendar_sync_interval_minutes is not None
    if update.timezone is not None:
        settings.timezone = update.timezone
        changed["timezone"] = update.timezone
    if update.evening_time is not None:
        settings.evening_time = update.evening_time
        changed["evening_time"] = update.evening_time
        reschedule_ids.add("evening_message")
    if update.weekly_review_time is not None:
        settings.weekly_review_time = update.weekly_review_time
        changed["weekly_review_time"] = update.weekly_review_time
        reschedule_ids.add("weekly_review")
    for name in ("monthly_review_timing", "monthly_review_evening_time", "monthly_review_morning_time"):
        value = getattr(update, name)
        if value is not None:
            setattr(settings, name, value)
            changed[name] = value
            reschedule_ids.add("monthly_review")
    if update.email_to is not None:
        settings.email_to = update.email_to.strip()
        changed["email_to"] = settings.email_to
    if update.daily_commentary is not None:
        settings.daily_commentary = update.daily_commentary
        changed["daily_commentary"] = "1" if update.daily_commentary else "0"
    if update.weather_enabled is not None:
        settings.weather_enabled = update.weather_enabled
        changed["weather_enabled"] = "1" if update.weather_enabled else "0"
    if update.bedtime is not None:
        settings.bedtime = update.bedtime
        changed["bedtime"] = update.bedtime
        reschedule_ids.add("bedtime_reminder")
    if update.calendar_sync_interval_minutes is not None:
        settings.calendar_sync_interval_minutes = update.calendar_sync_interval_minutes
        changed["calendar_sync_interval_minutes"] = str(update.calendar_sync_interval_minutes)
    if update.default_event_alerts is not None:
        settings.default_event_alerts = {**settings.default_event_alerts, **update.default_event_alerts}
        changed["default_event_alerts"] = json.dumps(settings.default_event_alerts)
    if update.morning_time is not None:
        settings.morning_time = update.morning_time
        changed["morning_time"] = update.morning_time
        reschedule_ids.add("morning_message")
    if update.checkin_start_time is not None:
        settings.checkin_start_time = update.checkin_start_time
        changed["checkin_start_time"] = update.checkin_start_time
        reschedule_ids.add("day_start")
    if update.wake_time is not None:
        settings.wake_time = update.wake_time
        changed["wake_time"] = update.wake_time
    if update.latest_checkin_time is not None:
        settings.latest_checkin_time = update.latest_checkin_time
        changed["latest_checkin_time"] = update.latest_checkin_time
    if update.device_poll_interval_seconds is not None:
        settings.device_poll_interval_seconds = update.device_poll_interval_seconds
        changed["device_poll_interval_seconds"] = str(update.device_poll_interval_seconds)
    if update.public_base_url is not None:
        settings.public_base_url = update.public_base_url.strip()
        changed["public_base_url"] = settings.public_base_url
    if update.gotify_url is not None:
        settings.gotify_url = update.gotify_url.strip()
        changed["gotify_url"] = settings.gotify_url
    if update.gotify_token is not None:
        settings.gotify_token = update.gotify_token
        changed["gotify_token"] = update.gotify_token
    if update.max_history_tokens is not None:
        settings.max_history_tokens = update.max_history_tokens
        changed["max_history_tokens"] = str(update.max_history_tokens)
    if update.chime_alert_sound_id is not None:
        settings.chime_alert_sound_id = update.chime_alert_sound_id.strip()
        changed["chime_alert_sound_id"] = settings.chime_alert_sound_id
    if update.lmstudio_chat_model is not None:
        settings.lmstudio_chat_model = update.lmstudio_chat_model.strip()
        changed["lmstudio_chat_model"] = settings.lmstudio_chat_model
    if update.lmstudio_writer_model is not None:
        settings.lmstudio_writer_model = update.lmstudio_writer_model.strip()
        changed["lmstudio_writer_model"] = settings.lmstudio_writer_model

    if reschedule_ids:
        reschedule_time_jobs(*sorted(reschedule_ids))
    if reschedule_calendar_sync:
        scheduler.reschedule_job(SYNC_JOB_ID, trigger=calendar_sync_trigger())
    if changed:
        await asyncio.to_thread(settings_store.set_many, changed)
    # These decide when event alarms ring (an all-day event's at the morning message).
    if changed.keys() & {"default_event_alerts", "morning_time", "timezone"}:
        request_sync()


@app.post("/settings", response_model=SettingsResponse)
async def update_settings(
    update: SettingsUpdate, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    """Update standing app-level toggles. Only fields present in the
    request body are changed. Takes effect immediately — settings are
    read fresh on every agent turn, no restart needed. Every changed
    field is also write-through persisted to app.db
    (utils/settings_store.py) so it survives a restart.

    timezone/evening_time/bedtime/calendar_sync_interval_minutes/morning_time/checkin_start_time
    also live-reschedule their APScheduler jobs, since they're registered
    as fixed triggers rather than being read fresh like the other settings.
    latest_checkin_time needs no reschedule — jobs/checkin.py reads it
    fresh at schedule-time, same as bedtime's use there today.
    """
    await _apply_settings_update(update)
    return _current_settings()


class LmStudioModelsResponse(BaseModel):
    models: list[LmStudioModel]
    management_configured: bool


@app.get("/settings/models", response_model=LmStudioModelsResponse)
async def get_lmstudio_models(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Every chat-capable model LM Studio currently has downloaded
    (utils/lmstudio_client.py, live, uncached — a local LAN call to
    LMSTUDIO_MANAGEMENT_URL, the same management API surface used for
    live context-length lookups). Backs the Settings page's Models card.
    Empty models list (management_configured: false) if
    LMSTUDIO_MANAGEMENT_URL isn't set."""
    models = await fetch_lmstudio_models()
    return {
        "models": models,
        "management_configured": bool(os.environ.get("LMSTUDIO_MANAGEMENT_URL")),
    }


class ReminderUpdate(BaseModel):
    message: str | None = None
    due_at: str | None = None  # local datetime string, e.g. "2026-08-08T09:00"


@app.get("/reminders", response_model=RemindersResponse)
async def list_reminders_route(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Pending reminders, soonest first — backs the dashboard's To-Dos page."""
    return {"reminders": await asyncio.to_thread(reminders_store.list_pending)}


@app.patch("/reminders/{reminder_id}", response_model=Reminder)
async def update_reminder_route(
    reminder_id: str, update: ReminderUpdate, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    """Partial update of a reminder's message/due time. Only fields present
    in the request body are changed. Also reschedules the live APScheduler
    job when due_at changes on a still-pending reminder — the DB row alone
    doesn't control fire time, same as agent/tools/alerts.py's
    _create_reminder."""
    existing = await asyncio.to_thread(reminders_store.get_reminder, reminder_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Reminder not found")

    due_epoch = None
    if update.due_at is not None:
        due_local = parse_local_datetime(update.due_at)
        due_epoch = int(due_local.astimezone(timezone.utc).timestamp())

    updated = await asyncio.to_thread(
        reminders_store.update_reminder, reminder_id, update.message, due_epoch
    )

    if due_epoch is not None and existing["status"] == "pending":
        due_local = datetime.fromtimestamp(due_epoch, tz=timezone.utc).astimezone(settings.zoneinfo())
        scheduler.add_job(
            fire_reminder,
            trigger=DateTrigger(run_date=due_local),
            args=[reminder_id],
            id=f"reminder:{reminder_id}",
            replace_existing=True,
        )
    return updated


@app.delete("/reminders/{reminder_id}")
async def delete_reminder_route(
    reminder_id: str, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    """Cancels a reminder (mark_status, not a hard delete — same convention
    as agent/tools/alerts.py's cancel_reminder) and unschedules its
    APScheduler job if still pending."""
    existing = await asyncio.to_thread(reminders_store.get_reminder, reminder_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Reminder not found")

    await asyncio.to_thread(reminders_store.mark_status, reminder_id, "cancelled")
    try:
        scheduler.remove_job(f"reminder:{reminder_id}")
    except JobLookupError:
        pass
    return {"status": "cancelled"}


class DeviceTelemetry(BaseModel):
    battery_mv: int | None = None
    wake_reason: str | None = None
    firmware_version: str | None = None
    rssi_dbm: int | None = None
    # Milliseconds the device was awake this cycle (wifi connect ->
    # response received) — the actual number that validates or refutes
    # the multi-day battery estimate, rather than guessing at it.
    time_awake_ms: int | None = None
    # ESP-IDF's esp_reset_reason() stringified by firmware (e.g.
    # "power_on", "deep_sleep_wake", "brownout", "watchdog", "panic") —
    # the only visibility into a crash/brownout during the beta without
    # a debugger attached.
    reset_reason: str | None = None
    # Sent by firmware that rings from `alarms` and reports the button press.
    # Without it, event alarms are sent in `reminders` instead.
    supports_alarms: bool = False


@app.post("/device/sync")
async def device_sync(
    telemetry: DeviceTelemetry, _: Annotated[None, Depends(auth.require_device_token)]
):
    """
    Polled by the ESP32-S3 on every wake — scheduled deep-sleep interval
    (settings.device_poll_interval_seconds, returned below) or an
    incidental wake for a normal voice command. The server stays
    authoritative on scheduling (jobs/checkin.py, APScheduler); the
    device is a preview/display layer, not the delivery mechanism —
    Gotify pushes still fire regardless of whether this endpoint is ever
    called. Body is optional telemetry (all fields nullable, since early
    firmware may not send everything yet); response is a full 24h
    snapshot (see jobs/device_sync.py's build_sync_payload) covering
    check-ins, reminders, calendar events, weather, and enough
    timezone/scheduling context to keep the device's own clock and
    polling loop correct.
    """
    await asyncio.to_thread(
        device_state.record_sync,
        telemetry.battery_mv,
        telemetry.wake_reason,
        telemetry.firmware_version,
        telemetry.rssi_dbm,
        telemetry.time_awake_ms,
        telemetry.reset_reason,
        int(time.time()),
        telemetry.supports_alarms,
    )
    return await build_sync_payload(telemetry.supports_alarms)


@app.post("/device/alarm/{alarm_id}/ack")
async def acknowledge_alarm(
    alarm_id: str, _: Annotated[None, Depends(auth.require_device_token)]
):
    """BOOT was pressed while this event alarm rang, so the second, louder push
    (jobs/alarms.py) isn't needed. 404 means there is nothing left to
    acknowledge, and the device should forget it."""
    if not await asyncio.to_thread(alarms_store.mark_acked, alarm_id):
        raise HTTPException(status_code=404, detail="Unknown alarm")
    return {"status": "acknowledged"}


class DeviceErrorReport(BaseModel):
    # Short machine-readable tag, e.g. "sync_response_too_large",
    # "wifi_connect_failed", "sd_write_failed" — free text, no enum
    # enforced server-side, so firmware can report any failure it wants
    # through this one generic channel.
    error_type: str
    message: str | None = None
    firmware_version: str | None = None
    reset_reason: str | None = None
    # timer/button/power_on, etc. — same vocabulary as DeviceTelemetry's
    # wake_reason above, helps correlate what kind of cycle hit the error.
    wake_reason: str | None = None
    battery_mv: int | None = None
    battery_pct: int | None = None
    # Signal strength at the time of the error — correlates connectivity
    # failures with a weak link rather than a real network/server problem.
    rssi_dbm: int | None = None
    # heap_caps_get_free_size(MALLOC_CAP_INTERNAL) specifically — not a
    # combined/PSRAM figure. This device leans on PSRAM for anything
    # multi-KB (the sync buffer, WAV chunk buffers, tone buffers)
    # precisely because internal SRAM is scarce (3.5KB main task stack);
    # PSRAM running low is unlikely to ever matter here, internal SRAM
    # running low is the actual crash risk, so that's the number worth
    # capturing.
    free_internal_heap_bytes: int | None = None


@app.post("/device/error")
async def device_error(
    report: DeviceErrorReport, _: Annotated[None, Depends(auth.require_device_token)]
):
    """
    Standalone error-reporting channel for the ESP32-S3 — independent of
    POST /device/sync so it still works when sync itself never succeeds
    (WiFi association failure, a response too large for the device's
    fixed buffer, an SD card write failure, etc.), unlike DeviceTelemetry
    above which only ever rides on a successful sync call. Pushes a
    priority-8 Gotify alert, deduped per error_type via
    notify.notify_device_error so a stuck retry loop doesn't spam Gotify
    every wake.
    """
    detail = " | ".join(filter(None, [
        report.message,
        f"firmware {report.firmware_version}" if report.firmware_version else None,
        f"wake_reason={report.wake_reason}" if report.wake_reason else None,
        f"reset_reason={report.reset_reason}" if report.reset_reason else None,
        f"battery={report.battery_pct}%" if report.battery_pct is not None else None,
        f"battery_mv={report.battery_mv}" if report.battery_mv is not None else None,
        f"rssi={report.rssi_dbm}dBm" if report.rssi_dbm is not None else None,
        f"free_internal_heap={report.free_internal_heap_bytes}B"
        if report.free_internal_heap_bytes is not None else None,
    ])) or "(no further detail provided)"

    sent = await asyncio.to_thread(notify_device_error, report.error_type, detail)
    await asyncio.to_thread(
        device_errors_store.record_error,
        report.error_type,
        report.message,
        report.firmware_version,
        report.reset_reason,
        report.wake_reason,
        report.battery_mv,
        report.battery_pct,
        report.rssi_dbm,
        report.free_internal_heap_bytes,
        sent,
        int(time.time()),
    )
    return {"status": "sent" if sent else "suppressed"}


async def _skip_checkin(checkin_id: str) -> dict:
    checkin = await asyncio.to_thread(checkins_store.get_checkin, checkin_id)
    if checkin is None:
        raise HTTPException(status_code=404, detail="Unknown check-in")
    if checkin["status"] != "pending" or checkin["fired_at"] is None:
        raise HTTPException(
            status_code=409,
            detail=f"Check-in is '{checkin['status']}', not awaiting a response",
        )

    await checkin_jobs.resolve_checkin(checkin_id, outcome="skipped")
    return {"status": "skipped"}


@app.post("/device/checkin/{checkin_id}/skip")
async def skip_checkin(
    checkin_id: str, _: Annotated[None, Depends(auth.require_device_token)]
):
    """
    Called by the check-in device before going back to sleep, in lieu of
    answering — deep sleep means the server can't infer "no reply" from
    silence, so this is an explicit signal. Triggers jobs/checkin.py's
    fallback-retry/cooldown rescheduling.
    """
    return await _skip_checkin(checkin_id)


@app.get("/checkin/{checkin_id}/status")
async def checkin_status(checkin_id: str):
    """
    Lets static/checkin.html check on load whether this check-in is still
    awaiting a response, so a refreshed or reopened magic link shows the
    resolved state instead of re-rendering the reply form — same trust
    model as skip_checkin_public/reply_checkin below (gated only by
    possessing the id).
    """
    checkin = await asyncio.to_thread(checkins_store.get_checkin, checkin_id)
    if checkin is None:
        raise HTTPException(status_code=404, detail="Unknown check-in")
    return {
        "status": checkin["status"],
        "awaiting_response": checkin["status"] == "pending" and checkin["fired_at"] is not None,
    }


@app.post("/checkin/{checkin_id}/skip")
async def skip_checkin_public(checkin_id: str):
    """
    Magic-link counterpart to skip_checkin above, for static/checkin.html
    — gated only by possessing this check-in's own id, not API_TOKEN. See
    jobs/checkin.py's answer_checkin docstring for why that's an
    acceptable trust model for this feature: the id is 122 bits of
    randomness, unguessable, and the window it's valid for is naturally
    short (a check-in resolves or expires within CHECKIN_EXPIRY of
    firing).
    """
    return await _skip_checkin(checkin_id)


class CheckinReplyRequest(BaseModel):
    text: str


@app.post("/checkin/{checkin_id}/reply")
async def reply_checkin(checkin_id: str, request: CheckinReplyRequest):
    """
    Magic-link text reply for static/checkin.html — same trust model as
    skip_checkin_public above.
    """
    if not await checkin_jobs.answer_checkin(checkin_id, request.text):
        raise HTTPException(status_code=409, detail="Check-in is no longer awaiting a reply")
    return {"reply": "Saved."}


# ---------------------------------------------------------------------------
# React SPA (dashboard/) — registered last so Starlette's registration-order
# route matching never lets this shadow a real API route above. Vite emits
# hashed assets under dist/assets/, which can't collide with an API path;
# every other unmatched GET (client-side routes like /history, /settings) falls through to index.html and React Router takes over
# from there. This replaces the old GET "/" / GET "/project/{name}"
# routes' server-side session-gated HTML serving — the SPA's RequireAuth
# guard (dashboard/src/components/RequireAuth.tsx) does that client-side
# now, uniformly with every other route instead of just these two.
# ---------------------------------------------------------------------------

# check_dir=False: the backend (and its tests) start without a built dashboard.
app.mount("/assets", StaticFiles(directory=DASHBOARD_DIST / "assets", check_dir=False), name="spa-assets")


@app.get("/{full_path:path}")
async def serve_spa(full_path: str):
    return FileResponse(_SPA_INDEX)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

"""
Personal Assistant — FastAPI + LangGraph
----------------------------------------
"""
import os
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

import uvicorn
from apscheduler.jobstores.base import JobLookupError
from apscheduler.triggers.date import DateTrigger
from dotenv import load_dotenv
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
)
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse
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
    get_thread_debug,
    get_thread_messages,
    get_thread_size,
    list_checkpoint_thread_ids,
    list_threads,
    rehydrate_threads_from_checkpoints,
    run_agent,
)
from agent.scheduler import (
    bedtime_trigger,
    calendar_sync_trigger,
    checkin_start_trigger,
    evening_trigger,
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
    parse_mcp_servers,
    settings,
)
from agent.tools.all_tools import get_mcp_tools
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from jobs import checkin as checkin_jobs
from jobs.bedtime import send_bedtime_reminder
from jobs.calendar_sync import sync_calendar_reminders
from jobs.day_start import start_of_day_setup
from jobs.device_sync import build_sync_payload
from jobs.evening import send_evening_message
from jobs.morning import send_morning_message
from jobs.reviews import send_monthly_review, send_weekly_review
from jobs.reminders import create_test_reminder, fire_reminder

from utils import (
    alert_sounds_store,
    checkins_store,
    device_errors_store,
    device_state,
    reminders_store,
    settings_store,
    task_library_store,
    vault,
    writer_log,
)
from utils import transcription
from utils.caldav_client import ensure_collection_exists
from utils.datetime import parse_local_datetime
from utils.llm_client import describe_chat_llm
from utils.lmstudio_client import LmStudioModel, fetch_models as fetch_lmstudio_models
from utils.mailer import send_email
from utils.notify import notify_device_error, notify_error, send_gotify

from voice import router as voice_router
from routes.transcribe import router as transcribe_router
from routes.alert_sounds import router as alert_sounds_router
from routes.reflection import router as reflection_router
from routes.day_planning import router as day_planning_router
from routes.task_library import router as task_library_router
from routes.captures import router as captures_router
from routes.today import router as today_router
from routes.calendar_events import router as calendar_events_router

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
    # Every store below (settings.db, memory.db, ...) resolves
    # its path as "data/<name>" relative to cwd — local dev and Docker
    # alike (see docker-compose.yml's matching bind-mount targets) — so
    # this has to exist before the very first one connects.
    Path("data").mkdir(exist_ok=True)

    # Warm the Whisper model in the background so the first voice request
    # doesn't pay for the load (or the first-run download).
    asyncio.create_task(_warm_whisper())

    # Load settings.db before anything below reads a setting — in
    # particular before the cron jobs are registered further down, since
    # the trigger builders bake the configured times in at add_job() time.
    await asyncio.to_thread(settings_store.init_db)
    apply_persisted(await asyncio.to_thread(settings_store.load_all))
    # The scheduler is built at import with the default zone; adopt the saved one.
    scheduler.configure(timezone=settings.zoneinfo())

    vault.ensure_vault_dirs()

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

    # Fetched once at startup, not per-request — settings.mcp_servers
    # changes need a restart to take effect (see its docstring in
    # agent/settings.py). Best-effort per server (get_mcp_tools() isolates
    # failures), so one misbehaving MCP server never blocks the app from
    # starting.
    mcp_tools = await get_mcp_tools()
    if mcp_tools:
        logger.info("Loaded %d tool(s) from MCP servers: %s", len(mcp_tools), [t.name for t in mcp_tools])

    async with AsyncSqliteSaver.from_conn_string("data/memory.db") as checkpointer:
        app_state.graph = build_graph(checkpointer, mcp_tools=mcp_tools)

        # Dashboard sidebar (GET /threads) is sourced from app_state.threads/
        # keywords, which are in-process dicts wiped by every restart even
        # though memory.db itself is untouched — restore same-day threads
        # so the chat page doesn't appear empty after a docker cycle.
        restored = await rehydrate_threads_from_checkpoints()
        if restored:
            logger.info("Rehydrated %d thread(s) from memory.db after restart.", restored)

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
        # next_run_time=now: also runs once immediately at startup, so an
        # event added/changed/removed manually (directly in a calendar app, not through
        # the agent) while the app was down gets picked up right away
        # rather than waiting up to settings.calendar_sync_interval_minutes.
        scheduler.add_job(
            sync_calendar_reminders,
            trigger=calendar_sync_trigger(),
            id="calendar_reminder_sync",
            replace_existing=True,
            next_run_time=datetime.now(timezone.utc),
        )

        # Re-hydrate ad-hoc reminders (agent/tools/alerts.py's set_reminder/
        # set_timer) across restarts — the DB is the source of truth, the
        # scheduler's in-memory jobs are not. Anything already overdue (the
        # app was down past its fire time) fires now rather than being
        # silently dropped.
        await asyncio.to_thread(reminders_store.init_db)
        await asyncio.to_thread(device_state.init_db)
        await asyncio.to_thread(alert_sounds_store.init_db)
        await asyncio.to_thread(device_errors_store.init_db)
        await asyncio.to_thread(writer_log.init_db)
        await asyncio.to_thread(task_library_store.init_db)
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
        await asyncio.to_thread(checkins_store.init_db)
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
        return FileResponse(_SPA_INDEX)
    return await call_next(request)


app.include_router(voice_router)  # /voice
app.include_router(transcribe_router)  # /transcribe
app.include_router(alert_sounds_router)  # /alert-sounds, /device/alert-sounds/{id}
app.include_router(reflection_router)  # /reflection
app.include_router(day_planning_router)  # /day-plans/run
app.include_router(task_library_router)  # /task-library
app.include_router(captures_router)  # /captures
app.include_router(today_router)  # /today
app.include_router(calendar_events_router)  # /calendar-events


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
    keyword: str


class ThreadSummary(BaseModel):
    thread_id: str
    keyword: str
    last_activity: float


class NewThreadResponse(BaseModel):
    thread_id: str
    keyword: str


class ThreadMessage(BaseModel):
    role: str
    content: str


class ThreadMessagesResponse(BaseModel):
    messages: list[ThreadMessage]


class ThreadSizeResponse(BaseModel):
    message_count: int
    estimated_tokens: int
    budget_tokens: int


class CheckinRecord(BaseModel):
    id: str
    category: str
    prompt_text: str
    status: str
    scheduled_at: int
    fired_at: int | None
    resolved_at: int | None
    answer: str | None


class CheckinsTodayResponse(BaseModel):
    checkins: list[CheckinRecord]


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


class DeviceError(BaseModel):
    id: str
    error_type: str
    message: str | None
    firmware_version: str | None
    reset_reason: str | None
    wake_reason: str | None
    battery_mv: int | None
    battery_pct: int | None
    rssi_dbm: int | None
    free_internal_heap_bytes: int | None
    alerted: bool
    created_at: int


class DeviceErrorsResponse(BaseModel):
    errors: list[DeviceError]


class DebugThreadEntry(BaseModel):
    thread_id: str
    latest_checkpoint_id: str


class DebugThreadsResponse(BaseModel):
    threads: list[DebugThreadEntry]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

# static/ now holds only checkin.html and the two assets it depends on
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
    return AssistantResponse(reply=result.reply, thread_id=result.thread_id, keyword=result.keyword)


@app.get("/threads", response_model=list[ThreadSummary])
async def get_threads(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Sidebar thread list, most recently active first. Threads are
    threads regardless of whether they started from a voice command or
    typed here — same keyword addressing, same nightly sweep."""
    return [
        {"thread_id": t.thread_id, "keyword": t.keyword, "last_activity": t.last_activity}
        for t in list_threads()
    ]


@app.post("/threads/new", response_model=NewThreadResponse)
async def new_thread(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Explicitly mint a new thread before any message is sent, so a
    fresh 'New Chat' shows up in the sidebar immediately."""
    info = create_new_thread()
    return {"thread_id": info.thread_id, "keyword": info.keyword}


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


@app.get("/checkins/today", response_model=CheckinsTodayResponse)
async def todays_checkins(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Today's check-in activity — answered, skipped, and expired — for
    the dashboard's Check-Ins page. 'Today' is the user's local calendar
    day (settings.timezone), the same bounds the scheduled jobs uses for the
    nightly recap — not the waking-hours window jobs/checkin.py itself
    schedules within, so a check-in resolved right before midnight still
    counts as today rather than being cut off early.
    """
    local_tz = settings.zoneinfo()
    now_local = datetime.now(local_tz)
    start_local = datetime.combine(now_local.date(), dtime.min, tzinfo=local_tz)
    end_local = datetime.combine(now_local.date(), dtime.max, tzinfo=local_tz)
    start_ts = int(start_local.astimezone(timezone.utc).timestamp())
    end_ts = int(end_local.astimezone(timezone.utc).timestamp())
    reflections = await checkin_jobs.reflections_between(start_ts, end_ts)
    return {"checkins": reflections}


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
    # JSON-encoded {server_name: {enabled, transport, ...}} for MCP
    # servers (agent/settings.py's mcp_servers). Unlike every other field
    # here, this only takes effect on the next app restart — the tool
    # list is fetched once at startup, not read fresh per request.
    mcp_servers: str | None = None
    # Approximate token budget for message history sent to the LLM each
    # turn (agent/graph.py's call_llm, via trim_messages). No rescheduling
    # — read fresh on every agent turn.
    max_history_tokens: int | None = None
    # Vault note id to clone from for a new day's task-planning note
    # (agent/settings.py's planning_template_note_id). Blank is a valid
    # "no template, start with empty headings" state.
    planning_template_note_id: str | None = None
    # Alert sound id pinned on generate_schedule_blocks' auto-created
    # boundary reminders (agent/settings.py's chime_alert_sound_id).
    # Blank is a valid "no pinned sound" state.
    chime_alert_sound_id: str | None = None
    # Which LM Studio model get_chat_llm()/call_llm build
    # (utils/lmstudio_client.py, GET /debug/lmstudio-models).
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
        if self.mcp_servers is not None:
            parse_mcp_servers(self.mcp_servers)  # raises ValueError on anything malformed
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
    morning_time: str
    checkin_start_time: str
    wake_time: str
    latest_checkin_time: str
    device_poll_interval_seconds: int
    public_base_url: str
    gotify_url: str
    # Never the raw token — see _current_settings()'s comment.
    gotify_token_set: bool
    mcp_servers: str
    max_history_tokens: int
    planning_template_note_id: str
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
        "mcp_servers": settings.mcp_servers,
        "max_history_tokens": settings.max_history_tokens,
        "planning_template_note_id": settings.planning_template_note_id,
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
    settings.db."""
    changed: dict[str, str] = {}

    if update.default_location is not None:
        settings.default_location = update.default_location.strip()
        changed["default_location"] = settings.default_location

    reschedule_ids: set[str] = set()
    if update.timezone is not None:
        reschedule_ids.update(
            ["morning_message", "evening_message", "weekly_review", "monthly_review",
             "bedtime_reminder", "day_start"]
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
    if update.mcp_servers is not None:
        settings.mcp_servers = update.mcp_servers
        changed["mcp_servers"] = update.mcp_servers
    if update.max_history_tokens is not None:
        settings.max_history_tokens = update.max_history_tokens
        changed["max_history_tokens"] = str(update.max_history_tokens)
    if update.planning_template_note_id is not None:
        settings.planning_template_note_id = update.planning_template_note_id.strip()
        changed["planning_template_note_id"] = settings.planning_template_note_id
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
        scheduler.reschedule_job("calendar_reminder_sync", trigger=calendar_sync_trigger())
    if changed:
        await asyncio.to_thread(settings_store.set_many, changed)


@app.post("/settings", response_model=SettingsResponse)
async def update_settings(
    update: SettingsUpdate, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    """Update standing app-level toggles. Only fields present in the
    request body are changed. Takes effect immediately — settings are
    read fresh on every agent turn, no restart needed. Every changed
    field is also write-through persisted to settings.db
    (utils/settings_store.py) so it survives a restart.

    timezone/evening_time/bedtime/calendar_sync_interval_minutes/morning_time/checkin_start_time
    also live-reschedule their APScheduler jobs, since they're registered
    as fixed triggers rather than being read fresh like the other settings.
    latest_checkin_time needs no reschedule — jobs/checkin.py reads it
    fresh at schedule-time, same as bedtime's use there today.

    mcp_servers is the one exception to "takes effect immediately" — it's
    persisted right away like everything else, but the agent's tool list
    is only built once at startup (main.py's lifespan), so a changed or
    newly-added MCP server needs an app restart before the agent can use
    it.
    """
    await _apply_settings_update(update)
    return _current_settings()


class LlmProviderResponse(BaseModel):
    model: str | None
    base_url: str | None


class LmStudioModelsResponse(BaseModel):
    models: list[LmStudioModel]
    management_configured: bool


@app.get("/debug/lmstudio-models", response_model=LmStudioModelsResponse)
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


@app.post("/debug/morning")
async def trigger_morning_now(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Fires the morning day-ahead message now (a real Gotify push)."""
    await send_morning_message()
    return {"status": "sent"}


@app.post("/debug/evening")
async def trigger_evening_now(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Fires the evening message now: a real push, the daily commentary file
    when that setting is on, and the nightly thread/keyword sweep."""
    await send_evening_message()
    return {"status": "sent"}


@app.post("/debug/weekly-review")
async def trigger_weekly_review_now(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Writes this week's review to Reviews/Weekly/ now and pushes it."""
    await send_weekly_review()
    return {"status": "sent"}


@app.post("/debug/monthly-review")
async def trigger_monthly_review_now(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Writes the monthly review (month per monthly_review_timing) to Reviews/Monthly/ now and pushes it."""
    await send_monthly_review()
    return {"status": "sent"}


@app.post("/debug/email")
async def trigger_test_email(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """Sends a one-off test email to the email_to setting — confirms the SMTP_* env vars work."""
    await asyncio.to_thread(send_email, "Test email", "This is a test email from the dashboard.")
    return {"status": "sent"}


@app.post("/debug/reminders/fire/{reminder_id}")
async def trigger_reminder_now(
    reminder_id: str, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    """
    Manually fires a specific pending reminder immediately, without waiting
    for its scheduled time — useful for testing delivery without sitting
    around for the real due time.
    """
    await fire_reminder(reminder_id)
    return {"status": "fired"}


@app.post("/debug/calendar-sync")
async def trigger_calendar_sync_now(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """
    Manually runs a calendar reminder sync pass immediately, without
    waiting for the calendar_sync_interval_minutes schedule — useful for
    testing that a manually added/changed/removed calendar event (with a
    native alarm set) picks up correctly.
    """
    await sync_calendar_reminders()
    return {"status": "synced"}


@app.post("/debug/bedtime")
async def trigger_bedtime_reminder_now(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """
    Manually fires the bedtime reminder immediately, without waiting for
    its scheduled time — sends a real Gotify push on every call.
    """
    await send_bedtime_reminder()
    return {"status": "sent"}


@app.post("/debug/checkin")
async def trigger_checkin_now(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """
    Manually creates and immediately fires a test mental-health check-in,
    bypassing the day's 3-5 target and waking-hours window — runs the
    exact same create/schedule/fire path a real check-in takes (real DB
    row, real thread, real Gotify push).
    """
    await checkin_jobs.trigger_test_checkin()
    return {"status": "sent"}


@app.post("/debug/notify")
async def trigger_test_notification(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """
    Sends a one-off test Gotify push — useful for confirming
    GOTIFY_URL/GOTIFY_TOKEN are configured correctly without triggering
    a real job.
    """
    await asyncio.to_thread(
        send_gotify, "Test Notification", "This is a test notification from the dashboard.", 5
    )
    return {"status": "sent"}


@app.post("/debug/reminder")
async def trigger_test_reminder(
    _: Annotated[None, Depends(auth.require_session_or_token)],
    delay_seconds: Annotated[int, Query(ge=1, le=3600)] = 10,
    alert_sound_id: Annotated[str | None, Query()] = None,
):
    """
    Creates a real pending reminder due `delay_seconds` from now (default
    10s) and schedules it on the shared scheduler — exercises the full
    ad-hoc reminder pipeline (store -> scheduler -> fire_reminder ->
    Gotify) end to end, unlike /debug/reminders/fire/{id} which needs an
    existing reminder id. alert_sound_id optionally pins which alert sound
    the device should play (delivered via /device/sync) instead of its
    default random pick.
    """
    reminder_id = await create_test_reminder(delay_seconds, alert_sound_id)
    return {"status": "scheduled", "reminder_id": reminder_id}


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


@app.get("/debug/device-sync")
async def preview_device_sync(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """
    Returns the exact payload POST /device/sync would send the ESP32-S3,
    without recording any telemetry — lets the payload shape be checked
    against firmware expectations without needing real hardware.
    """
    return await build_sync_payload()


@app.get("/debug/device-state")
async def get_device_state(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """
    Last telemetry the ESP32-S3 reported on its most recent POST
    /device/sync call — last sync time, battery, wake reason, firmware
    version. Empty dict if the device hasn't synced yet.
    """
    state = await asyncio.to_thread(device_state.get_state)
    return state or {}


@app.get("/debug/llm-provider", response_model=LlmProviderResponse)
async def get_llm_provider(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """
    Model and base_url get_chat_llm() builds right now. No credentials included.
    """
    return describe_chat_llm()


@app.get("/debug/threads", response_model=DebugThreadsResponse)
async def debug_list_threads(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """
    Every thread_id that has ever run a turn through the graph, straight
    from memory.db's checkpoint table — unlike GET /threads (which only
    lists currently-addressable threads and is swept nightly), this
    includes threads from before today's sweep or a past restart. Backs
    the thread-debug dashboard page's thread picker.
    """
    return {"threads": await list_checkpoint_thread_ids()}


@app.get("/debug/thread/{thread_id}")
async def debug_thread(
    thread_id: str, _: Annotated[None, Depends(auth.require_session_or_token)]
):
    """
    Full, unfiltered per-thread trace for the thread-debug dashboard page:
    the opening message, every turn including tool calls and their
    results (GET /threads/{id}/messages filters these out for chat
    rendering — this doesn't).
    Note: there's no reasoning trace here — the model never emits
    reasoning separate from tool calls or its final reply, so that part
    isn't satisfiable without a reasoning-capable model swap.
    """
    return await get_thread_debug(thread_id)


@app.get("/debug/writer-log")
async def debug_writer_log(
    _: Annotated[None, Depends(auth.require_session_or_token)],
    thread_id: str | None = None,
    limit: int = 100,
):
    """
    Newest-first log of every split-model decision (agent/writer.py): per
    final reply or long note argument, whether the tool model's draft was
    kept or the writer model's text used, why, both texts, and latency.
    """
    return {"entries": await asyncio.to_thread(writer_log.get_writer_log, thread_id, max(1, min(limit, 500)))}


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
    )
    return await build_sync_payload()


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


@app.get("/device/errors", response_model=DeviceErrorsResponse)
async def list_device_errors(_: Annotated[None, Depends(auth.require_session_or_token)]):
    """
    History of device-reported errors (POST /device/error above), most
    recent first, for the dashboard's Errors page. Includes suppressed
    occurrences too (deduped by notify.notify_device_error's per-
    error_type cooldown), not just ones that actually triggered a Gotify
    alert — so a repeatedly-firing condition is visible even while the
    notification channel itself is being throttled.
    """
    errors = await asyncio.to_thread(device_errors_store.list_recent)
    return {"errors": [{**e, "alerted": bool(e["alerted"])} for e in errors]}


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
# every other unmatched GET (client-side routes like /vault, /settings,
# /projects/foo) falls through to index.html and React Router takes over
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

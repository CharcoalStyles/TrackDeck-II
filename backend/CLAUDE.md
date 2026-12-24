# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

trackdeck v2 is a self-hosted day-organiser: it keeps your calendar and reminders, catches
passing thoughts, nudges you with short check-ins, and writes you a morning message, an evening
message and weekly and monthly reviews. FastAPI + LangGraph on the backend, local LLMs through
LM Studio, one SQLite database (`data/app.db`) for everything you would want to keep, and a
push-to-talk ESP32-S3 as the primary hardware interface, with a browser dashboard as a full
alternative.

Everything runs on a Mac Mini M2 (16GB shared memory), which shapes the design: prefer cheap
deterministic logic over extra LLM calls, keep dependencies light, and don't make a small model do
more reasoning than a step needs.

This is the `backend/` folder of the TrackDeck-II monorepo (dashboard in `../dashboard/`, firmware
in `../firmware/`, Docker files at the root). It was carried over from the old TRACKdeck repo's
`podcast` branch, minus the podcast, Piper text-to-speech and the Radicale UI proxy. Phase 1 of the
rebuild then cut web search, page fetching, MCP servers and thread keywords, and the Obsidian vault
and Syncthing went after it.

v2 was built by subtraction from v1 (tag `v1-final`): the profile / About Me / onboarding /
learning-mode system, Chroma recall, the daily digest, the vault watcher and Inbox, OpenRouter /
Gemini providers, the LoRA tool model and markdown files as storage are gone. Don't reintroduce them.

```
ESP32-S3 (push-to-talk) ──┐
                           ├──> FastAPI (main.py) ──> LangGraph agent (agent/graph.py)
Browser dashboard ─────────┘         │                        │
                                      │                        ├──> LM Studio: tool model + writer model
                              APScheduler                      ├──> 17 tools (calendar, reminders, planning,
                              (morning, evening, weekly,        │     weather, notes)
                               monthly, bedtime, reminders,     └──> Event log (data/logs/*.jsonl)
                               check-ins, calendar sync)
                                      │
                                      ├──> Gotify (push)  └──> SMTP (email copy of the messages)
```

`README.md` has the fuller feature writeup; this file covers what is load-bearing and adds nothing
that contradicts it.

## Models

Local only, through LM Studio's OpenAI-compatible API:

- **Tool model** — stock `liquid/lfm2.5-1.2b` (no LoRA): picks tools, handles one-shot voice turns
  and short confirmations. `settings.lmstudio_chat_model` (seeded from `LMSTUDIO_CHAT_MODEL`).
- **Writer model** — `gemma-4-e4b-it`: writes what the user reads (morning / evening / weekly /
  monthly messages, day-planning summaries, replies after tool errors, long or conversational
  answers). `settings.lmstudio_writer_model` (blank = off; the tool model writes everything).

`agent/writer.py` holds the routing rules (`decide()`) and the hooks `agent/graph.py` calls. Reasons
it logs: empty_draft, tool_error, prose_tool, mode:day_planning, one_shot, conversation,
short_draft (<=240 chars for confirmation-only tools, <=500 otherwise), long_draft. Every decision
goes to the `writer_log` table (`GET /admin/writer-log`). Any writer failure falls back to the tool
model's own text. Don't try to fix LFM's prose by training; tune the handoff. There are exactly two
models (tool and writer); there are no per-surface overrides.

## Commands

Package manager is `uv`. No lint tooling is configured.

```bash
uv run pytest -q                                   # backend suite (tests/)
cd ../dashboard && npx tsc --noEmit -p tsconfig.app.json && npm run build

# Local dev, full hot-reload — two processes. Browse http://localhost:5173, not :8000.
uv run uvicorn main:app --reload
cd ../dashboard && npm run dev

# Regenerate the typed API client after any route/model change (needs uvicorn running):
cd ../dashboard && npm run gen:types

# From the repo root: the bundled calendar during dev
docker compose --env-file .env.docker up caldav -d

# From the repo root: full stack (--env-file is required for the host port mappings, or
# export COMPOSE_ENV_FILES=.env.docker once instead)
./setup.sh
docker compose --env-file .env.docker up --build

# From the repo root: wipe thread checkpoints and raw recordings; app.db and logs preserved
./reset_knowledge.sh [--dry-run]

uv add <package>
```

`docker-compose.yml` runs two containers: the app and Radicale (CalDAV). LM Studio,
Gotify and the mail provider are external.

Always sandbox `EVENT_LOG_DIR` and the working directory before booting `main:app`
for a test: stores resolve `data/<name>` relative to cwd and would otherwise touch live data.

## Where state lives

| Content | Home |
|---|---|
| Captures | `captures` table (`utils/captures_store.py`) |
| Check-ins and their answers | `checkins` table (`utils/checkins_store.py`) |
| Day plans and reflections | `plans`, `plan_tasks`, `plan_fixed_blocks` tables (`utils/plans_store.py`) |
| Daily, weekly, monthly reviews | `reviews` table (`utils/reviews.py`) |
| What happened and from where | `data/logs/events-YYYY-MM.jsonl` (`utils/event_log.py`) |
| Emails looked at, events found in them, the Outlook sign-in | `mail_seen`, `mail_events`, `mail_accounts`, `mail_problems` tables (`utils/mail_store.py`) |
| Calendar | CalDAV (Radicale) |

`data/app.db` (`utils/db.py`) holds content as well as configuration, so it is never disposable. It
has one store module per concern; besides the ones above: settings, reminders, the task library, alert
sounds, device state, device errors and the writer log. A new column on an existing table needs an
`ALTER TABLE` in that store's `init_db` (see `checkins_store`). `data/memory.db` is LangGraph's thread
checkpoints, separate so it can be wiped on its own. `tests/conftest.py` points
every test at its own `app.db`; the test calls `init_db()` on the stores it uses.

`import_vault.py` is a one-off that copies an old vault folder into `app.db`. Delete it, and its test,
once no install still has one to import.

Context for the scheduled messages and reviews is gathered by ordinary code that reads the
database by date range (`utils/day_context.py`) and is handed to the writer. Never make that a tool.

## Event log

Append-only, one file per month, `EVENT_LOG_DIR` overrides the default `data/logs`. Kinds:
`interaction` (text, tools called, reply, channel), `capture` (with `source` voice/dashboard and
`via` tool/fallback/form), `artifact` (something created: calendar event, reminder, capture),
`edit` (calendar update/delete, capture update/delete), `convert` (capture turned into an event or
reminder). `log_event`, `events_between`, `origin_of`, `note_artifact`. Logging never raises. It
exists so interactions can be reviewed and scored.

## Threading

A request continues the most recently active thread if it was used within 5 minutes
(`SESSION_TIMEOUT_SECONDS` in `agent/runtime.py`); otherwise it starts a new one. The nightly
evening job also ends the current thread. This state is in memory, so a restart clears it.

## System prompt and modes

`agent/graph.py` builds the system prompt from a base plus one optional addendum chosen per request
through LangGraph's `config` (never persisted into thread state):

| Mode | Trigger | Behaviour |
|---|---|---|
| Default | always | Date/time grounding, multi-part completion, no claims about facts it can't look up |
| `one_shot` | `one_shot=True` on `/text` or `/voice` | Never ends on a clarifying question; assume, state the assumption, finish. Simulates the ESP32's no-follow-up constraint |
| `day_planning` | `mode="day_planning"` | Narrowed tool set (`MODE_TOOL_NAMES`); the writer summarises the schedule |

## The 17 tools

Registry: `agent/tools/all_tools.py`. `tests/test_tool_registry.py`
pins the exact set; changing it means changing that test deliberately.

- Calendar (6): `get_todays_events`, `get_calendar_events`, `add_calendar_event`,
  `update_calendar_event`, `move_calendar_event`, `delete_calendar_event`
- Reminders and timers (4): `set_reminder`, `set_timer`, `list_reminders`, `cancel_reminder`
- Planning (2): `add_planning_task`, `generate_schedule_blocks`
- Weather (3): `get_current_weather`, `get_weather_forecast`, `get_range_forecast`
- Other (2): `get_reflection_prompt`, `jot_note`

`jot_note` takes no arguments on purpose: the app saves the user's raw message from the run config,
so a small model cannot paraphrase or invent text.

**Fallback capture.** For a `one_shot` turn or `source == "voice"` with no mode and no tool calls,
`agent/runtime.py` saves the user's words with `save_capture(..., via="fallback")` and replies
"Saved to today's captures." Spoken words are never lost.

**Due days.** `utils/due_dates.py` reads a deadline out of the capture's own words ("by Friday",
"before the end of the week"; weeks end on Sunday), in code rather than by the model. Only a clear
deadline phrase counts. The day can be set, changed or cleared on the dashboard.

## Calendar and reminder write guards

The 1.2B tool model copies stale dates and invents confirmations, so writes are guarded in code.
Don't loosen these to "let the model decide":

- `add_/move_calendar_event` and `set_reminder` refuse a past start with a corrective error holding
  today's date (`utils/datetime.py`'s `past_start_message`).
- `agent/date_guard.py` fixes a call's date when the user said exactly one of tonight / today /
  tomorrow.
- Successful writes get their reply from `writer.template_reply` (`route=template` in
  `writer_log`); a reply claiming a change with no matching tool is replaced by
  `writer.NO_CHANGE_REPLY`; `writer.unbacked_detail_claim` replaces a claim of extra details when
  no location/description was saved; `writer.event_write_notes` flags a guessed start time.
- `update_calendar_event` keeps location/description the model omits.

## Scheduled jobs

All on the shared APScheduler (`agent/scheduler.py`); times come from settings and reschedule live
when saved. Job ids: `morning_message`, `evening_message`, `weekly_review`, `monthly_review`,
`bedtime_reminder`, `captures_due`, `day_start`, `calendar_reminder_sync`, `mail_ingest`, plus per-item `reminder:<id>`, `alarm:<id>`,
`checkin:<id>`, `checkin_expire:<id>`.

- **Morning** (`jobs/morning.py`, `morning_time`) — day-ahead: today's calendar and reminders,
  today's and tomorrow's weather, every unticked capture (soonest due first), a heads-up on tomorrow.
  `utils/morning_context.py` gathers the snapshot once per day.
- **Evening** (`jobs/evening.py`, `evening_time`) — not a recap (the assistant can't know what you
  did). Built entirely by code, no model call: bedtime, unticked captures, tomorrow. Check-in
  answers are deliberately not in it. Optionally saved as a daily review (`daily_commentary`, default on). Also sweeps
  threads, stale thread locks and old recordings, even if the message failed.
- **Weekly review** (`jobs/reviews.py`, Sunday `weekly_review_time`) and **monthly review**
  (`monthly_review_timing` = `last_evening` or `first_morning`) — written by the writer from what was
  recorded in that period, saved in the `reviews` table, pushed shortened and emailed in full.
- **Due captures** (`jobs/captures_due.py`, 12:00) — one push for unticked captures due today;
  silent when there are none.
- **Bedtime** (`jobs/bedtime.py`) — fixed Gotify nudge at `bedtime`.
- **Check-ins** (`jobs/checkin.py`, `jobs/day_start.py`, `agent/tools/checkin.py`) — short
  reflection prompts at randomised times in `[checkin_start_time, latest_checkin_time)`, delivered through
  `/device/sync` and Gotify magic links. A skip gets one lighter retry before the cooldown; an
  unanswered/expired prompt goes straight to cooldown. Prompts come from `agent/checkin_prompts.py`
  (`random.choice`, no personalisation).
- **Reminders** (`jobs/reminders.py`, `agent/tools/alerts.py`) — `set_reminder`/`set_timer` resolve
  relative language to an absolute local time before persisting to the `reminders` table and scheduling a
  one-shot job. Re-hydrated at startup; anything overdue fires immediately. One-off only.
- **Calendar sync** (`jobs/calendar_sync.py`) — CalDAV has no push, so poll every
  `calendar_sync_interval_minutes` plus at startup, plus 2 s after a write of our own
  (`caldav_client.on_change`). Every event gets alarms, reminder or not: `utils/event_types.py`
  guesses a type from the title and each type has default alert times (`default_event_alerts`);
  the event's own `VALARM`s are added; a type or alert times set on the Upcoming page
  (`event_alerts` table, keyed by UID) win over both. An all-day event gets one quiet alarm at
  `morning_time`; schedule blocks we generated get none; an event added after its last alert
  rings at its start.
- **Event alarms** (`jobs/alarms.py`, `utils/alarms_store.py`) — at `due_at`: a push at priority 7,
  and the device rings from its own cache. No `POST /device/alarm/{id}/ack` within 90 seconds: a
  second push at priority 10. If the device can't answer (old firmware, or no sync for 30 minutes)
  the first push is already priority 10.
- **Events from email** (`jobs/mail_ingest.py`, every 15 minutes) — read-only mailboxes behind one
  interface (`utils/mail_sources.py`: IMAP for personal and Gmail, Microsoft Graph for Outlook.com).
  `utils/mail_parse.py` reads `.ics` attachments and schema.org reservations exactly, and those go
  straight on the calendar; `utils/mail_extract.py` filters the rest in code, has the writer model read
  what is left and checks its quote and date against the email. Model-read events, bare `Event`
  listings and cancellations only ever become `pending` rows the user answers
  (`routes/mail.py`, `static/mail-event.html`). Don't loosen that: email is written by strangers.
  An event's calendar UID is `mail-` plus a hash of what identifies the booking, so writes can be
  repeated. A mailbox's cursor never passes an email the calendar was down for, and emails for the
  model wait in `mail_seen` while LM Studio is off. Every outcome carries a reason (`Decision`,
  `Triage`, `NotBackedUp`) shown on the Email page; a new branch needs one too.
- **Day planning** is ad hoc: `routes/day_planning.py` `POST /day-plans/run` saves the tasks into that
  day's plan (`utils/plans_store.py`) and runs a `day_planning` agent turn. `utils/planning.py` orders tasks from
  task-library order hints ("before X" / "after Y").

Notifications: `utils/notify.py` (Gotify) and `utils/mailer.py` (SMTP), blocking calls through
`asyncio.to_thread`. Gotify priority 3 for routine pushes, 5 for the morning message, 7 for
reminders, event alarms and bedtime, 8 for errors, 10 for an event alarm nobody stopped.

## Other features worth knowing

- **Voice pipeline** (`voice.py`) — `POST /voice` is fire-and-forget: immediate empty `202`;
  transcription (faster-whisper) and the agent turn run in a background task so the ESP32 can drop
  wifi at once. No spoken reply, no HTTP feedback to the device; outcomes surface through Gotify.
  `sync`/`one_shot` form fields exist only for dashboard testing.
- **Device sync** — `POST /device/sync` (`jobs/device_sync.py`) is a 24h display snapshot called on
  each deep-sleep wake. Its `alarms` list is what the device rings for by itself (events until BOOT
  is pressed, reminders once); the rest is for display. Firmware that doesn't send
  `supports_alarms` gets event alarms as `reminders` instead, so it chimes once for each.
  Optional telemetry lands in `utils/device_state.py`. `POST /device/error` is a separate channel so
  failures are reported even when sync never succeeds (30-minute per-type push cooldown; every
  occurrence is still logged).
- **Device firmware** (`routes/firmware.py`, `utils/firmware.py`) — serves the built firmware
  (`FIRMWARE_DIST`, default `../firmware/dist`) and the device's settings as a flash partition; the
  Admin page writes both over USB (`dashboard/src/lib/flashDevice.ts`). The partition format is
  shared with `firmware/components/device_config`. Passwords and tokens are never sent back by
  `GET /admin/firmware`, only inside `config.bin`.
- **Alert sounds** (`routes/alert_sounds.py`, `utils/alert_sounds_store.py`) — uploads are
  transcoded to 16kHz/16-bit mono WAV, catalogued by hash, delivered via metadata-diffing in
  `/device/sync`. Managed on the Settings page.
- **Calendar** — plain CalDAV (`utils/caldav_client.py`), Radicale bundled.
  `routes/calendar_events.py` lets the
  dashboard create/edit/delete events (logged as artifact/edit events). Event dicts carry UTC
  `start`/`end` whatever zone the event was written in (a floating time is in the `timezone`
  setting), or bare dates with `all_day`. `routes/upcoming.py` lists events with their type and
  alarms. Weather is Open-Meteo.
- **Dashboard** (`../dashboard/`) — React + TypeScript SPA (Vite, Tailwind, TanStack Query,
  react-router) served from `DASHBOARD_DIST` (default `../dashboard/dist`) by `main.py`'s `serve_spa` catch-all (registered last). Pages:
  Home (Today pane with day navigation + Captures), Chat (tiny), Upcoming, Email, Reminders, Day planning (with the
  end-of-day reflection), History (read-only, `routes/history.py`), Settings (with alert sounds) and Admin (`routes/admin.py`: run a job now,
  device telemetry, device errors, writer log). `/captures` and `/reflection` redirect.
  `src/api/schema.ts` is generated from the live OpenAPI schema; `static/checkin.html` and
  `static/mail-event.html` are kept outside the SPA (magic links, no session).

## Project structure

```
main.py                    FastAPI app, routes, lifespan (scheduler, job registration)
auth.py                    require_device_token / require_session_or_token, dashboard login
voice.py                   /voice — fire-and-forget ESP32 ingestion
agent/
  graph.py                 LangGraph build, system prompt + mode addendums
  runtime.py               AppState, thread resolution, run_agent(), fallback capture
  writer.py                Split-model routing, template replies, claim guards
  date_guard.py            Date correction
  settings.py              Standing settings (persisted via utils/settings_store.py)
  scheduler.py             Shared APScheduler + cron trigger builders
  checkin_prompts.py       Reflection prompt bank
  tools/                   calendar, alerts, planning, weather, jot, checkin, all_tools
jobs/                      mail_ingest, morning, evening, reviews, bedtime, reminders, calendar_sync, alarms, checkin,
                           day_start, device_sync, captures_due, common (deliver/write helpers)
utils/                     captures_store, plans_store, reviews, history, morning_context, day_context, event_log,
                           planning, due_dates, caldav_client, event_types, datetime, db (app.db), *_store.py, notify, mailer, mail_sources, mail_parse, mail_extract, mail_store,
                           llm_client, lmstudio_client, transcription, writer_log
routes/                    today, history, captures, calendar_events, upcoming, mail, day_planning, task_library,
                           reflection, alert_sounds, transcribe, admin
static/                    checkin.html + mail-event.html + theme.css + voiceInput.js
tests/                     pytest suite
```

## Configuration

See the root `.env.example`. Local dev reads the root `.env` (found by `load_dotenv()` walking up
from `backend/`; a `backend/.env` would shadow it); Docker reads the root `.env.docker`. Notable:

- **LM Studio** — `LMSTUDIO_OPENAI_URL`; `LMSTUDIO_CHAT_MODEL` and `LMSTUDIO_WRITER_MODEL` are
  first-run seeds only (the settings table owns them afterwards, live-switchable on the Settings page);
  nothing embeds anything in v2, so there is no embedding model. `LMSTUDIO_MANAGEMENT_URL` (optional) lets `utils/lmstudio_client.py` read the model's real loaded
  context length for history trimming and list downloaded models.
- **CalDAV** — `CALDAV_URL`, `CALDAV_USERNAME`, `CALDAV_PASSWORD` (bundled Radicale or any server).
- **Gotify / SMTP / email** — `GOTIFY_URL`, `GOTIFY_TOKEN`, `PUBLIC_BASE_URL`, `EMAIL_TO` are
  first-run seeds; the settings table owns them afterwards. `GOTIFY_TOKEN` is never
  echoed back (`gotify_token_set`). SMTP is env-only.
- **Mailboxes** — `PERSONAL_IMAP_*`, `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, `OUTLOOK_CLIENT_ID`; env-only,
  blank = off, never sent to the browser. Setup steps are in `README.md`.
- **Paths** — `EVENT_LOG_DIR`.
- **Auth** — `API_TOKEN` (hardware and scripts: `/voice`, `/device/*`; also accepted
  on every dashboard route), `DASHBOARD_PASSWORD`, `SESSION_SECRET_KEY`, `SESSION_COOKIE_SECURE`,
  `SESSION_MAX_AGE_DAYS`, `SESSION_IDLE_TIMEOUT_DAYS`. Kept separate on purpose so rotating the
  device token doesn't force a dashboard relogin. The app refuses to start with placeholder values.
  Set `SESSION_COOKIE_SECURE=true` only behind HTTPS (a Secure cookie is never sent over plain
  HTTP, so login silently breaks). `static/checkin.html` endpoints are gated by the check-in UUID.
- **Settings (live via GET/POST `/settings`)** — `default_location`, `timezone`,
  `morning_time`, `checkin_start_time`, `wake_time` (default start of a generated day schedule only),
  `evening_time`, `bedtime`, `latest_checkin_time`, `weekly_review_time`,
  `monthly_review_timing`, `monthly_review_evening_time`, `monthly_review_morning_time`,
  `daily_commentary`, `weather_enabled`, `calendar_sync_interval_minutes`, `default_event_alerts`,
  `device_poll_interval_seconds`, `max_history_tokens`, `email_to`, `public_base_url`, `gotify_url`,
  `gotify_token`, `chime_alert_sound_id`,
  `lmstudio_chat_model`, `lmstudio_writer_model`. See `agent/settings.py` for bounds and which
  changes reschedule a job.

## Known limitations (true today, not proposals — don't "fix" without asking)

- Changing one occurrence of a repeating event's alerts changes them for the whole series.
- An all-day event can only be edited in a calendar app.
- Most feature code (check-ins, alert sounds, calendar sync, device sync) is covered only at the
  unit/route level; the full voice and hardware path has been verified by hand, not in the suite.

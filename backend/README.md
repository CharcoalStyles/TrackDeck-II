# trackdeck

A self-hosted day-organiser. It keeps your calendar and reminders, catches passing thoughts as
you speak them, asks a few short reflective questions across the day, and writes you a morning
message, an evening message and weekly and monthly reviews. Everything runs locally: FastAPI and
LangGraph on a Mac Mini, local models through LM Studio, one SQLite database for everything it keeps,
Radicale as the calendar, and a push-to-talk ESP32-S3 as the primary hardware interface. A browser
dashboard does everything the device does, for anyone without the hardware.

This is v2, built from v1 (tag `v1-final`) by subtraction. The profile and onboarding system,
vector recall, the daily digest, the Obsidian vault and hosted-model providers are gone.

```
ESP32-S3 (push-to-talk) ──┐
                           ├──> FastAPI (main.py) ──> LangGraph agent (agent/graph.py)
Browser dashboard ─────────┘         │                        │
                                      │                        ├──> LM Studio: tool model + writer model
                              APScheduler                      ├──> 17 tools
                              (morning, evening, weekly,        └──> Event log (data/logs/*.jsonl)
                               monthly, bedtime, reminders,
                               check-ins, calendar sync)
                                      │
                                      ├──> Gotify (push)  └──> SMTP (email copy)

Radicale (CalDAV) <──────────────────────────────────────── your phone / Thunderbird
```

## What it does

- **Captures.** Say or type something to remember. The tool model saves it to today's
  capture list. If a one-shot or voice turn ends without any tool being chosen, the words are
  saved anyway ("Saved to today's captures."), so nothing spoken is lost. Captures can be ticked
  off, edited, deleted, or converted into a calendar event or reminder from the dashboard. One with a
  deadline in it ("pick up nappies before the end of the week") gets a due day: it shows on the
  dashboard and in every morning message until ticked, with one push at midday on the day itself.
- **Calendar.** Add, move, update, delete and look up events by voice or text (plain CalDAV; any
  server works, Radicale is bundled). The dashboard's Today pane shows any day and edits events
  directly. Every event rings the device before it starts, with no reminder set on it.
- **Reminders and timers.** "Remind me in 10 minutes", "set a 25 minute timer", "30 minutes before
  my dentist appointment". One-off; a recurring need is a calendar event. Pending reminders survive
  restarts; anything overdue fires immediately.
- **Check-ins.** Short reflective prompts at random times between `checkin_start_time`
  and `latest_checkin_time`, answered on the device, by magic link or in the dashboard. Answers can
  be read back on the History page.
- **Day planning.** Give it a list of tasks and the hours you have; it builds schedule blocks
  around your fixed commitments. Ad hoc, run when you want it (the dashboard's Day planning page).
- **Messages.** A morning day-ahead message, an evening message, a Sunday weekly review and a
  monthly review, by Gotify and email.
- **Weather.** Open-Meteo forecasts.

### The messages

All context for these is gathered by ordinary code that reads the database by date range
(`utils/day_context.py`), never by tools; the writer model only ever sees what it is handed.

| Message | When | Contents |
|---|---|---|
| Morning | `morning_time` | Today's calendar and reminders, today's and tomorrow's weather, every unticked capture (soonest due first), a heads-up on tomorrow |
| Evening | `evening_time` | Bedtime, unticked captures (naming any overdue or due by tomorrow), tomorrow. Built by code with no model call. It deliberately does not recap the day: the assistant cannot know what you did, so it would invent |
| Weekly review | Sunday, `weekly_review_time` | What the week held, what stayed open, a couple of things to decide. A pattern counts only if it shows on 3 or more separate days |
| Monthly review | last evening or first morning (`monthly_review_timing`) | Built from the month's weekly reviews and daily commentary |

The evening message is also the nightly housekeeping run: it ends the current thread and clears
stale thread locks and old raw voice recordings, even when the message itself failed. With
`daily_commentary` on (the default) its text is saved too. The History page shows every saved
review; Gotify gets a shortened version, email the full text.
The Admin page runs each on demand.

## Where your data lives

`data/app.db` is the one to back up, along with the Radicale data. Only `memory.db` is disposable.

| What | Where |
|---|---|
| Calendar | CalDAV (Radicale) |
| What happened and where it came from | `data/logs/events-YYYY-MM.jsonl` |
| Captures, check-ins and their answers, day plans and reflections, daily / weekly / monthly reviews | `data/app.db` |
| Settings, reminders, task library, device state and errors, writer log | `data/app.db` |
| Alert sounds | `data/alert_sounds/`, catalogued in `app.db` |
| Thread checkpoints | `data/memory.db` |

The **event log** is an append-only JSON-lines file per month recording each interaction (what was
said, which tools ran, the reply, the channel), each capture (with where it came from: voice or
dashboard, tool or fallback), each artifact created, each edit and each conversion. It exists so
interactions can be reviewed and scored.

## Models

Local only, via LM Studio's OpenAI-compatible endpoint.

- **Tool model**, stock `liquid/lfm2.5-1.2b` with no fine-tuning, chooses tools and handles one-shot
  voice turns and short confirmations.
- **Writer model**, `gemma-4-e4b-it`, writes what you read: the scheduled messages, day-planning
  summaries, replies after tool errors, long and conversational answers.

`agent/writer.py` decides per turn who writes the final reply. Successful calendar and reminder
writes get a reply built in code from the tool result (`route=template`), so the confirmation
always states the date and time that was actually saved. A reply claiming a change that no tool
made is replaced with "I haven't changed anything". Every routing decision is recorded in
the writer log (on the Admin page). Set `lmstudio_writer_model` blank to turn the writer off.

### Guards on writes

A 1.2B model copies stale dates and invents confirmations, so writes are checked in code: a start
time in the past is refused with today's date in the error, a date is corrected when the user said
exactly one of tonight/today/tomorrow, and a guessed start time is called a guess. These are
deliberate; don't loosen them.

## The 17 tools

| Group | Tools |
|---|---|
| Calendar | `get_todays_events`, `get_calendar_events`, `add_calendar_event`, `update_calendar_event`, `move_calendar_event`, `delete_calendar_event` |
| Reminders and timers | `set_reminder`, `set_timer`, `list_reminders`, `cancel_reminder` |
| Planning | `add_planning_task`, `generate_schedule_blocks` |
| Weather | `get_current_weather`, `get_weather_forecast`, `get_range_forecast` |
| Other | `get_reflection_prompt`, `jot_note` |

`jot_note` takes no arguments: the app saves the user's exact words, so the model only has to pick
the tool. `tests/test_tool_registry.py` pins this set.

## Threads

A request joins the most recently used thread if it was active in the last five minutes, otherwise
it starts a new one.

## Voice

`POST /voice` takes an audio upload from the ESP32. It returns an empty `202` at once and does the
rest in the background (faster-whisper transcription, then the agent turn), so the device can drop
wifi immediately. There is no spoken reply and no HTTP feedback to the device: success and failure
reach you by Gotify. The `sync` and `one_shot` form fields exist only for dashboard testing.
`checkin_id` ties a recording to an open check-in as its answer.

## Device sync

`POST /device/sync` is called on every deep-sleep wake at a flat interval
(`device_poll_interval_seconds`, default 300, editable without reflashing). The device
rings for `alarms` by itself; everything else in the response is for display.
The response is a stateless 24-hour snapshot:

- `now`, `next_wake_at` (epoch seconds, so the device corrects RTC drift)
- `timezone.iana` and `timezone.posix` (a POSIX TZ string read from the zoneinfo file, so firmware
  renders DST correctly)
- `poll_interval_seconds`, `bedtime`
- `alarms`, at most 8 within 24 hours: events (ring until BOOT is pressed, then
  `POST /device/alarm/{id}/ack`) and reminders (one chime)
- `checkins` and `reminders` pending within 24 hours
- `calendar_events`, a raw agenda, and `weather` (current plus today's min/max and sun times); either
  failing degrades to empty rather than failing the sync
- alert-sound metadata, diffed so the device fetches only new or changed files

Optional telemetry in the request body (`battery_mv`, `wake_reason`, `firmware_version`,
`rssi_dbm`, `time_awake_ms`, `reset_reason`, `supports_alarms`) is stored and shown on the Admin
page. `POST /device/error` is a separate channel so failures are reported even when sync never
succeeds; each occurrence is logged, and repeat pushes of the same type are suppressed for 30
minutes.

## Alert sounds

Upload audio on the Settings page. Files are transcoded to 16 kHz
16-bit mono WAV and catalogued by hash (the device uses the 128 oldest); the device picks one at random when nudging about a
reminder. The chime sound used by day-planning boundary reminders is chosen on the Settings page.

## Calendar

Plain CalDAV through `utils/caldav_client.py`; Radicale is bundled. The dashboard's Today pane edits
events. To see and edit events in a native client (DAVx5, Thunderbird, a phone calendar), point it
at Radicale's published port (`CALDAV_PORT`, see the root `docker-compose.yml`). That port is a
separate trust boundary from the dashboard's auth.

**Every event gets an alert.** CalDAV has no push, so `jobs/calendar_sync.py` polls every
`calendar_sync_interval_minutes` (default 5), at startup, and right after a change made here. Each
event gets a type guessed from its title, and each type has default alert times:

| Type | Default alerts before the start |
|---|---|
| Work | 15 minutes |
| Appointment, social | 2 hours, 30 minutes |
| Show, gig | 1 day, 2 hours, 45 minutes |
| Travel | 1 day, 3 hours, 1 hour |
| Other | 2 hours, 15 minutes |

Change the defaults under Settings, or one event's type and alerts on the Upcoming page. A reminder
set on the event itself in a calendar app is added to these. An event added too late for any alert
rings when it starts. An all-day event gets one quiet alert at `morning_time`.

At the alert time the device rings until BOOT is pressed (for at most 1 minute) and the phone gets
a push. If nobody has pressed BOOT after 90 seconds, the phone gets a second push at the highest
priority. While the device is offline, or on firmware from before 0.9.0, the first push already is.

## Events from email

Every 15 minutes `jobs/mail_ingest.py` reads new mail in up to three mailboxes, read-only, and puts the
events it finds on the calendar, where they ring like any other. The first run goes back 90 days.

- **Straight on the calendar:** calendar attachments, and the booking data (schema.org) that ticket,
  airline and hotel emails carry. A later email about the same booking updates the event. An event
  you deleted is not brought back.
- **Asks you first:** anything the writer model read out of ordinary text, an event an email describes
  but does not say you booked, and every cancellation. You get a push that opens a yes/no page, and
  the same question is on Home and Upcoming, where you can correct it before adding it.

Code checks what the model says: the words it quotes must be in the email and must mean that date.
A time that isn't in the email is marked as a guess. Email is only ever sent to your own LM Studio.
If that is off, the emails wait for it.

The **Email** page lists every email checked, with what was decided and why: the reason it was or
wasn't sent to the model, the model's own reason and full answer, and any event the checks threw out.
It also lists problems, such as a refused login or LM Studio not answering, and when each was over.
The text the model was given is kept for 30 days.

Turn a mailbox on in `.env.docker` (local dev: `.env`), then recreate the container. Settings shows
whether each one works.

- **Personal (IMAP):** `PERSONAL_IMAP_USERNAME` and `PERSONAL_IMAP_PASSWORD`. The server defaults to
  Namecheap PrivateEmail; `PERSONAL_IMAP_HOST`, `_PORT` and `_FOLDER` change it.
- **Gmail:** turn on 2-Step Verification, make an [app password](https://myaccount.google.com/apppasswords),
  and set `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD`. Archived mail is read too.
- **Outlook.com / Hotmail:** Microsoft has no password access, so this needs an app registration of
  your own, once. In the [Microsoft Entra admin center](https://entra.microsoft.com), under App
  registrations, make a new one that supports personal Microsoft accounts, with no redirect URI, and
  under Authentication allow public client flows. Put its Application (client) ID in
  `OUTLOOK_CLIENT_ID`, then press "Sign in to Outlook" on the Settings page. Microsoft only lets you
  register an app inside a directory, so a purely personal account has to get one first, for example by
  signing up for Azure. The sign-in is kept in `app.db`; "Sign out" forgets it.

## Dashboard

A React and TypeScript single-page app, served by FastAPI from its built `dist/`.

- **Home** — a Today pane (any day, with navigation; add, edit and delete events) beside the
  Captures list (due days, voice badges, tick, edit, delete and convert)
- **Chat** — a deliberately small chat page
- **Upcoming** — events found in email that wait for a yes or no, then events in the next 90 days, each with its type and alert times, both editable
- **Email** — every email checked for events, the decision and the reason, and any problems
- **Reminders**
- **Day planning** — the task library, building a schedule, and how the day went
- **History** — read-only: past days (captures, check-in answers, day plan, evening message) and the
  weekly and monthly reviews
- **Settings** — the settings listed below, default alerts per event type, the mailboxes, and alert sounds
- **Admin** — run a job now, flash the device over USB, device telemetry, recent device errors, writer log

`static/checkin.html` and `static/mail-event.html` are the pages outside the SPA: opened from a push
notification, with no session.

## Settings

All live-editable on the Settings page (`GET/POST /settings`), persisted to `app.db`, and
loaded at startup. Job times reschedule immediately when saved.

| Group | Settings |
|---|---|
| Day | `default_location`, `timezone`, `wake_time` (default start of a generated day schedule) |
| Times | `morning_time`, `checkin_start_time`, `latest_checkin_time`, `evening_time`, `bedtime`, `weekly_review_time`, `monthly_review_*` (all on one Settings card, grouped by function) |
| Messages | `monthly_review_timing` (`last_evening` or `first_morning`), `daily_commentary`, `weather_enabled`, `email_to` |
| Notifications | `gotify_url`, `gotify_token` (write-only), `public_base_url` |
| Sync | `calendar_sync_interval_minutes`, `device_poll_interval_seconds` |
| Models | `lmstudio_chat_model`, `lmstudio_writer_model`, `max_history_tokens` |
| Other | `chime_alert_sound_id`, `default_event_alerts` |

Env vars only seed these on first run; once saved, the saved value wins.

## Authentication

- `API_TOKEN` is the bearer credential for hardware and scripts (`/voice`, `/device/*`) and is also accepted on every dashboard route (`curl -H "auth: $API_TOKEN"`).
- `DASHBOARD_PASSWORD` and `SESSION_SECRET_KEY` drive the browser login (`POST /login`, a signed
  session cookie). `SESSION_MAX_AGE_DAYS` is the absolute expiry and `SESSION_IDLE_TIMEOUT_DAYS`
  (default 7) a sliding idle expiry. Rotating `API_TOKEN` does not log the browser out, and vice
  versa. `POST /login` is rate-limited (5 attempts per 15 minutes per IP).
- The app refuses to start if any of these three is still a placeholder.
- `SESSION_COOKIE_SECURE=true` only behind an HTTPS-terminating proxy; a Secure cookie is never
  sent over plain HTTP, so login would silently stop working.
- The check-in magic-link endpoints (`/checkin/{id}/...`) are gated only by possessing that
  check-in's UUID, and `/mail/link/{id}` by the found event's random id. `GET /health` is open.

## Running it

This folder is the backend of the TrackDeck-II repo; the dashboard is `../dashboard/` and the
Docker files are at the repo root. Commands below run from `backend/` unless they say otherwise.

**First run.** Run `./setup.sh` from the repo root, or copy the root `.env.example` to
`.env` (local dev) and/or `.env.docker` (Docker), both at the repo root, and fill in
`API_TOKEN`, `DASHBOARD_PASSWORD` and `SESSION_SECRET_KEY` with real random values. Everything else
(CalDAV, Gotify, SMTP, ...) is optional or feature-gated. For local dev uvicorn loads the first
`.env` it finds walking up from `backend/` (so a `backend/.env` would shadow the root one; don't
keep both), never `.env.docker`. Restart uvicorn after editing it.

Local dev with hot reload runs two processes:

```bash
uv run uvicorn main:app --reload      # terminal 1
cd ../dashboard && npm run dev         # terminal 2; Vite proxies API calls to :8000
```

Browse `http://localhost:5173`, not `:8000`. A bare uvicorn serves only the API unless
`../dashboard/dist/` already exists from `npm run build` (or `DASHBOARD_DIST` points at a build). To reach it from other LAN devices, add
`--host 0.0.0.0`.

Radicale can run on its own during dev:

```bash
(cd .. && docker compose --env-file .env.docker up caldav -d)
CALDAV_URL=http://localhost:5232/myuser/personal/ uv run uvicorn main:app --reload
```

Full stack, from the repo root:

```bash
./setup.sh      # once: .env files, DB bind-mount files, PUID/PGID
docker compose --env-file .env.docker up --build
```

Two Compose gotchas. `--env-file .env.docker` is required on every command, because `env_file:`
only injects variables into the container and does not feed the `${ASSISTANT_PORT}`,
`${CALDAV_PORT}` substitutions in the compose file (without it Compose reads
the root `.env`, the local-dev file). To drop the flag, `export COMPOSE_ENV_FILES=.env.docker` in
your shell profile or direnv `.envrc`. And editing
`.env.docker` contents is not noticed by a plain `up -d`: run `docker compose down` then `up`, or
`up -d --force-recreate <service>`.

`./reset_knowledge.sh [--dry-run]` clears thread checkpoints and raw recordings. It never touches
`app.db`, the calendar or the event log.

### First-run calendar setup

No manual step: Radicale provisions itself. Set three variables like any other secret:

```bash
CALDAV_URL=http://caldav:5232/myuser/personal/
CALDAV_USERNAME=myuser
CALDAV_PASSWORD=some-password-you-pick
```

The username must match the first path segment of the URL; `personal` can be any collection name.
On startup the `caldav` container rewrites its config and htpasswd file from these values
(idempotent, never touching calendar data) and the app creates the collection with a CalDAV
`MKCALENDAR` call (best effort, so an external server that handles this differently is fine).
To use an external CalDAV server, point `CALDAV_URL` at it.

### Configuration reference

See `.env.example` for the full list with explanations. In short: `LMSTUDIO_OPENAI_URL`,
`LMSTUDIO_CHAT_MODEL`, `LMSTUDIO_WRITER_MODEL` and optionally `LMSTUDIO_MANAGEMENT_URL` (lets the app
read the model's real context length and list downloaded models); `CALDAV_*`;
`GOTIFY_URL`, `GOTIFY_TOKEN`, `PUBLIC_BASE_URL`; `SMTP_*` and `EMAIL_TO`;
`PERSONAL_IMAP_*`, `GMAIL_*` and `OUTLOOK_CLIENT_ID`; `EVENT_LOG_DIR`; the auth variables above; `LOG_LEVEL`.

## Tests

```bash
uv run pytest -q
cd ../dashboard && npx tsc --noEmit -p tsconfig.app.json && npm run build
```

After any route or model change, regenerate the typed client with `npm run gen:types` while the
backend is running.

## Known limitations

- Alerts are set for a whole repeating event, not one occurrence.
- A cancellation written in plain words, with no calendar attachment or booking data, is not noticed.
- All-day events can only be edited in a calendar app.
- The unit and route tests are broad, but the full voice-to-device path has been verified by hand,
  not in the suite.

Open ideas are in [`UPCOMING.md`](UPCOMING.md).

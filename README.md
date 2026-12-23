# TrackDeck II

A self-hosted "never miss a thing" assistant: one calendar fed by every inbox, an alert for every
event on the e-ink desk device, and morning, evening, weekly and monthly messages.

This repo is the rebuild of TrackDeck. It holds all three pieces in one place so the device sync
contract lives in a single repo:

| Folder | What | Stack |
|---|---|---|
| [`backend/`](backend/) | API, agent, scheduled jobs and device sync | FastAPI + LangGraph, Python 3.12, `uv` |
| [`dashboard/`](dashboard/) | Browser dashboard, served by the backend | React + Vite + TypeScript |
| [`firmware/`](firmware/) | ESP32-S3 e-ink push-to-talk device | ESP-IDF 5.5.1 |

The backend runs in Docker on the home server, calls LM Studio on the Mac Mini for every model
call, and uses Radicale (CalDAV) as the only calendar and Gotify for phone
pushes. Everything it keeps is in one database, `data/app.db`; the dashboard's History page reads it
back.

## Where it came from

- Backend and dashboard: the old `TRACKdeck` repo's `podcast` branch (v2 plus the podcast), with
  the podcast, Piper text-to-speech, the Radicale UI proxy, the LoRA training scratchpad and the
  `handoff/` export removed. History stays in the old repo (tags `v1-final`, `v2-podcast-final`).
- Firmware: the old `track.DECK` repo's `main` branch, version `0.6.0-alert-sounds` (tag
  `firmware-0.6.0-final` in the old repo).

Phase 1 then cut web search and page fetching, thread keywords and most debug pages, and merged the
eight small databases into `data/app.db`. After that the Obsidian vault and Syncthing went too:
captures, check-in answers, day plans and reviews are now in `app.db`.

Old data is not migrated: the new install starts empty. Run `./setup.sh` again after pulling, so
`data/app.db` exists as a file before Docker mounts it.

### If you ran a version that used the vault

The old notes folder is left alone, but nothing reads it any more. To copy its notes into the
database (safe to repeat; it never changes the folder):

```bash
# Local dev
cd backend && uv run python import_vault.py data/vault

# Docker: --remove-orphans also removes the old Syncthing container
docker compose --env-file .env.docker up -d --build --remove-orphans
docker compose --env-file .env.docker run --rm --no-deps -v "$PWD/data/vault:/vault:ro" assistant \
  uv run --no-sync python import_vault.py /vault
```

After checking the History page you can delete `data/vault`, `data/syncthing-config` and the
`VAULT_PATH` and `SYNCTHING_*` lines in your `.env` files.

## Running it

```bash
./setup.sh                                          # once: .env + .env.docker, data dirs, PUID/PGID
docker compose --env-file .env.docker up --build    # backend + dashboard, Radicale
```

`--env-file` can be dropped by exporting `COMPOSE_ENV_FILES=.env.docker` (shell profile or direnv).

Local development (two terminals, browse http://localhost:5173). The backend reads a `.env` in the
**repo root** (`./setup.sh` creates it, or `cp .env.example .env` and fill in `API_TOKEN`,
`DASHBOARD_PASSWORD` and `SESSION_SECRET_KEY`). Don't also keep a
`backend/.env`: it would win over the root one. `.env.docker` is only for Docker. Restart uvicorn
after editing `.env` (`--reload` doesn't watch it).

```bash
cd backend && uv run uvicorn main:app --reload
cd dashboard && npm install && npm run dev
```

Firmware: flash the device from the dashboard's Admin page, over USB, in Chrome or Edge. The page
must be open over HTTPS or on localhost, or the browser blocks USB. The Docker image builds the
firmware itself (the first build downloads the ESP-IDF image, several GB; later builds reuse the
result until `firmware/` changes). In local dev, press "Download the firmware" on that page:
it fetches the build GitHub makes from `main`, so nothing else needs installing. To flash firmware
changes that aren't on `main` yet, build them with `./firmware/build_web.sh` (needs Docker). Wi-Fi, server address and token are entered on that page, not compiled in. To work on the
firmware with ESP-IDF directly, see [`firmware/README.md`](firmware/README.md).

## Tests

```bash
cd backend && uv run pytest -q
cd dashboard && npx tsc --noEmit -p tsconfig.app.json && npm run build
cd firmware && idf.py set-target esp32s3 && idf.py build
```

CI runs all three on every pull request (`.github/workflows/ci.yml`).

More detail: [`backend/README.md`](backend/README.md), [`backend/CLAUDE.md`](backend/CLAUDE.md),
[`firmware/CLAUDE.md`](firmware/CLAUDE.md). Ideas not yet scheduled are in [`UPCOMING.md`](UPCOMING.md).

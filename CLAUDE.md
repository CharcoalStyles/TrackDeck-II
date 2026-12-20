# CLAUDE.md

TrackDeck II monorepo. Each part has its own CLAUDE.md with the load-bearing detail; read the one
for the folder you are working in:

- `backend/CLAUDE.md` — FastAPI + LangGraph backend (run `uv` commands from `backend/`)
- `firmware/CLAUDE.md` — ESP-IDF firmware for the ESP32-S3 e-ink device
- `dashboard/` — React + Vite SPA; `src/api/schema.ts` is generated from the backend's OpenAPI

Cross-cutting rules:

- The device contract is `POST /device/sync` (`backend/jobs/device_sync.py`) and
  `firmware/components/sync_proto/`. Change both sides in the same PR, and keep the old fields
  while devices in the field still need them.
- Docker files (`Dockerfile`, `docker-compose.yml`, `.env.example`, `setup.sh`,
  `reset_knowledge.sh`) live at the repo root; the build context is the root.
- Docker data lives in `./data` at the root; local dev (`uvicorn` from `backend/`) uses
  `backend/data`. Never commit either.

# Built from the repo root (docker-compose.yml's build context): the backend
# lives in backend/, the dashboard in dashboard/.
#
# Builds the device firmware (firmware/) for the dashboard's firmware card.
# The ESP-IDF image is several GB, but only this stage uses it, and Docker
# reuses the result until something in firmware/ changes. No secrets go in:
# the device's settings are flashed next to it (components/device_config).
FROM espressif/idf:v5.5.1 AS firmware-build
WORKDIR /firmware
COPY firmware/ ./
RUN bash -c '. "$IDF_PATH/export.sh" && idf.py set-target esp32s3 && idf.py build && python3 package_web.py'

# Just the files, so firmware/build_web.sh can export them for local dev.
FROM scratch AS firmware-dist
COPY --from=firmware-build /firmware/dist/ /

# Builds the React dashboard (dashboard/) in an isolated stage — Node itself
# never ends up in the final runtime image below, just the static
# dist/ output main.py's catch-all route (serve_spa) serves.
FROM node:22-bookworm-slim AS dashboard-build
WORKDIR /app/dashboard
COPY dashboard/package.json dashboard/package-lock.json dashboard/.npmrc ./
RUN npm ci
COPY dashboard/ ./
RUN npm run build

# Use the official UV image which comes with UV pre-installed
# Pin to a specific Python version for reproducibility
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# Install ffmpeg (needed by faster-whisper for audio decoding)
# bookworm-slim is Debian 12, so ffmpeg is in the standard apt repos
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# uv (and anything else following XDG/Unix convention) resolves several
# of its own directories — cache, tool installs, etc. — relative to
# $HOME by default. The non-root UID docker-compose.yml runs this
# container as (`user:`) has no /etc/passwd entry, so $HOME is unset,
# and each of those falls back to an unwritable path under `/` one at a
# time as it's hit (the cache dir first). Fix the actual cause once instead of chasing
# each path.
ENV HOME=/tmp

# docker-compose.yml bind-mounts individual files/dirs under
# /app/data/ (app.db, ...) but never /app/data itself —
# and .dockerignore excludes data/ from the build context entirely, so
# without this the directory doesn't exist in the image. Docker would
# then auto-create it as root the moment the bind mounts are set up, at
# container-start, before the app (running as an arbitrary non-root UID
# via docker-compose.yml's `user:`) ever runs — and sqlite can't create
# its -journal/-wal files in a directory it can't write to ("attempt to
# write a readonly database"), even though app.db itself is writable.
RUN mkdir -p /app/data && chmod 777 /app/data

# faster-whisper pulls its model from Hugging Face on first use (see
# utils/transcription.py) and caches it here. Left at the default location
# under /root so docker-compose.yml can bind-mount it to a host path and
# make it survive rebuilds/recreations instead of re-downloading every time.
# docker-compose.yml runs this image as a non-root UID (docker-compose.yml's
# `user:`), and /root is 700 by default — without opening it up, that UID
# couldn't even traverse into /root to reach the bind-mounted cache dir.
ENV HF_HOME=/root/.cache/huggingface
RUN chmod 755 /root

# uv also needs a cache dir, and (like HF_HOME above) the non-root UID
# docker-compose.yml runs this container as has no $HOME, so uv would
# otherwise fall back to the unwritable /.cache/uv. /tmp is world-writable
# regardless of UID, so point it there instead of chmod'ing another dir.
ENV UV_CACHE_DIR=/tmp/uv-cache

# huggingface_hub's Xet chunked-download backend (hf-xet, pulled in
# transitively) can hang retrying forever on networks that can reach
# huggingface.co but not Xet's separate CAS storage endpoints. Force the
# plain HTTP resolve/download path instead.
ENV HF_HUB_DISABLE_XET=1

# Copy dependency files first so Docker can cache the install layer
# and skip it on rebuilds when only app code has changed
COPY backend/pyproject.toml backend/uv.lock ./

# --frozen ensures the lockfile is respected exactly
# --no-dev skips any dev dependencies if you add them later
RUN uv sync --frozen --no-dev

# This build step runs as root, so it just populated UV_CACHE_DIR with
# root-owned files at root's default (non-world-writable) permissions —
# /tmp being 1777 itself didn't make what's already inside it writable.
# Open it up recursively so the non-root runtime UID can still use the
# cache (e.g. to revalidate the lockfile) without hitting the same
# permission error this whole cache dir was added to avoid.
RUN chmod -R 1777 /tmp/uv-cache

# .dockerignore excludes .venv (among other things) so this doesn't
# overwrite the venv uv sync just built for the container's platform.
COPY backend/ ./

# Pull in just the built dashboard from the dashboard-build stage above —
# dashboard/node_modules and dashboard/src never touch this image.
COPY --from=dashboard-build /app/dashboard/dist ./dashboard/dist
ENV DASHBOARD_DIST=/app/dashboard/dist

COPY --from=firmware-dist / ./firmware/
ENV FIRMWARE_DIST=/app/firmware

# Run uvicorn via uv so it uses the project's installed packages.
# --no-sync: the venv above was already built exactly per the lockfile
# (--frozen --no-dev); without this, `uv run` re-syncs on every startup
# and — lacking --no-dev this time — tries to add dev deps (pytest etc)
# into .venv, which is root-owned from the build step and unwritable by
# the non-root runtime UID (docker-compose.yml's `user:`).
# Recorded in the event log's prompt_version (agent/graph.py); pass it at build
# time: GIT_SHA=$(git rev-parse --short HEAD) docker compose ... up --build
ARG GIT_SHA=
ENV GIT_SHA=$GIT_SHA

CMD ["uv", "run", "--no-sync", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
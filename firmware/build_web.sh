#!/usr/bin/env bash
# Build the firmware in Docker and put it in firmware/dist, where a backend
# run from this checkout (local dev) finds it for the dashboard's firmware
# card. The full Docker stack doesn't need this: its image builds its own.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
DOCKER_BUILDKIT=1 docker build --target firmware-dist --output type=local,dest=firmware/dist .
echo "Built firmware/dist. Flash it from the dashboard's Admin page."

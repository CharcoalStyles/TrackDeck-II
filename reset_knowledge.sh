#!/usr/bin/env bash
# reset_knowledge.sh
#
# Wipes the assistant's short-term thread checkpoints (memory.db) and
# the raw received voice recordings — then re-runs
# setup.sh to recreate empty placeholders in their place (same file/
# directory TYPE Docker's bind mounts expect — see setup.sh's own
# comments). setup.sh never overwrites .env/.env.docker/.env.example, so
# this never touches those either. Run from the project root.
#
# Both databases live at "data/<name>" relative to cwd, so local
# (`uv run uvicorn ...`) and Docker (`docker compose up`) each have their own
# ./data/; this script clears the one next to it.
#
# app.db (captures, check-in answers, day plans, reviews, reminders, settings,
# ...; see utils/db.py) is NOT touched: it holds your content, not disposable
# state like memory.db.
#
# The bundled Radicale calendar data (./data/radicale) is likewise NOT
# touched — it's real calendar events.
#
# Usage:
#   ./reset_knowledge.sh                 reset checkpoints and recordings
#   ./reset_knowledge.sh --dry-run       show what would be deleted, delete nothing

set -euo pipefail

DRY_RUN=false

for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=true ;;
        --help|-h)
            sed -n '2,24p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg (use --help)"
            exit 1
            ;;
    esac
done

# --- Locate whichever paths actually exist -----------------------------

MEMORY_DB="./data/memory.db"
RECEIVED_NOTES_DIR="./received_notes"

found_memory_db=()
[[ -f "$MEMORY_DB" ]] && found_memory_db+=("$MEMORY_DB")

# --- Report what will happen -------------------------------------------

echo "This will permanently delete:"
if [[ ${#found_memory_db[@]} -eq 0 ]]; then
    echo "  - Thread checkpoints (memory.db): none found, nothing to do"
else
    for m in "${found_memory_db[@]}"; do
        echo "  - Thread checkpoints (memory.db): $m"
    done
fi
if [[ -d "$RECEIVED_NOTES_DIR" ]]; then
    echo "  - Raw received voice recordings: $RECEIVED_NOTES_DIR/*"
fi
echo
echo "The current thread is held in memory, so it only clears by restarting the app."
echo

if $DRY_RUN; then
    echo "(dry run — nothing will actually be deleted)"
    exit 0
fi

echo "This cannot be undone."
read -r -p "Type 'reset' to confirm: " confirm
if [[ "$confirm" != "reset" ]]; then
    echo "Aborted — nothing was deleted."
    exit 1
fi

echo
echo "If the app (or docker compose) is currently running, stop it now —"
echo "deleting memory.db out from under an open connection can leave it in"
echo "a bad state."
read -r -p "Press Enter once it's stopped (or Ctrl+C to cancel)... "

echo

for m in "${found_memory_db[@]}"; do
    echo "Wiping $m ..."
    rm -f "${m:?}"
done

if [[ -d "$RECEIVED_NOTES_DIR" ]]; then
    echo "Clearing $RECEIVED_NOTES_DIR ..."
    rm -rf "${RECEIVED_NOTES_DIR:?}"/*
fi

echo
echo "Re-running setup.sh to recreate empty placeholders (memory.db, ...)"
echo "as this user — it never touches"
echo ".env/.env.docker/.env.example, so nothing configured is affected."
echo
./setup.sh

echo
echo "Done. Start the app (or docker compose up) — everything reinitializes on startup."
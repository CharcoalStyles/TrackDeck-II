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
# The Obsidian vault (captures, check-ins, reviews, planning notes) is NOT touched
# by default. It's synced live to every device you've paired via
# Syncthing — deleting it here would delete it everywhere once sync
# runs. Pass --vault if you genuinely want that too.
#
# app.db (settings, reminders, the task library, check-in scheduling, device
# errors, the writer log; see utils/db.py) is also NOT touched: it is
# configuration and history, not disposable state like memory.db is.
#
# The bundled Radicale calendar data (./data/radicale) is likewise NOT
# touched — it's real calendar events, the same "not disposable" category
# as the vault, not derived/rebuildable state.
#
# Usage:
#   ./reset_knowledge.sh                 reset memory/index/checkpoints only
#   ./reset_knowledge.sh --vault         also wipe the vault (dangerous, see above)
#   ./reset_knowledge.sh --dry-run       show what would be deleted, delete nothing
#   ./reset_knowledge.sh --vault --dry-run

set -euo pipefail

WIPE_VAULT=false
DRY_RUN=false

for arg in "$@"; do
    case "$arg" in
        --vault) WIPE_VAULT=true ;;
        --dry-run) DRY_RUN=true ;;
        --help|-h)
            sed -n '2,31p' "$0"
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

# Vault path: respect VAULT_PATH from .env if present, else the coded
# default (./data/vault), matching utils/vault.py exactly.
VAULT_DIR="./data/vault"
if [[ -f .env ]] && grep -q '^VAULT_PATH=' .env; then
    VAULT_DIR="$(grep '^VAULT_PATH=' .env | tail -1 | cut -d'=' -f2-)"
fi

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
if $WIPE_VAULT; then
    echo "  - THE VAULT ITSELF: $VAULT_DIR"
    echo "    WARNING: this is synced live to every paired device via Syncthing."
    echo "    Deleting it here deletes your notes everywhere, once sync runs."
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

if $WIPE_VAULT; then
    echo "Wiping vault at $VAULT_DIR ..."
    rm -rf "${VAULT_DIR:?}"/*
fi

echo
echo "Re-running setup.sh to recreate empty placeholders (memory.db, ...)"
echo "as this user — it never touches"
echo ".env/.env.docker/.env.example, so nothing configured is affected."
echo
./setup.sh

echo
echo "Done. Start the app (or docker compose up) — everything reinitializes on startup."
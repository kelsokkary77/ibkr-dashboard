#!/usr/bin/env bash
# Double-click this file in Finder to start the dashboard and open it in
# your browser. Closing this Terminal window stops the server.
set -uo pipefail

# Find the project folder from this script's real location, following
# symlinks. The Desktop icon is a symlink to this file, so without this it
# would look for run.sh on the Desktop and fail.
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  case "$SOURCE" in
    /*) ;;
    *) SOURCE="$DIR/$SOURCE" ;;
  esac
done
HERE="$(cd -P "$(dirname "$SOURCE")" && pwd)"

PROJECT="$HERE"
if [ ! -f "$PROJECT/run.sh" ]; then
  PROJECT="$HOME/Desktop/ibkr-dashboard"
fi
if [ ! -f "$PROJECT/run.sh" ]; then
  echo "Could not find run.sh next to this launcher." >&2
  echo "Looked in: $HERE and $PROJECT" >&2
  read -r -p "Press Return to close." _
  exit 1
fi
cd "$PROJECT"

PORT="${IBKR_PORT:-8787}"
URL="http://127.0.0.1:${PORT}"

# Waits for the server to come up, then opens it in the browser. Runs beside
# run.sh (which occupies this terminal) rather than before it.
wait_and_open() {
  for _ in $(seq 1 60); do
    if curl -s -o /dev/null "${URL}/api/health"; then
      open "$URL"
      return
    fi
    sleep 1
  done
}

wait_and_open &
WAITER=$!

./run.sh
STATUS=$?

# Don't leave the silent 60-second waiter running if the server never started.
kill "$WAITER" 2>/dev/null
exit "$STATUS"

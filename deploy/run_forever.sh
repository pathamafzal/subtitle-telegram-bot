#!/usr/bin/env bash
# Supervise a single polling process without root or Docker.
set -u
umask 077

app_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$app_dir" || exit 1
python="${1:-$app_dir/.venv/bin/python}"
if [[ ! -x "$python" ]]; then
    echo "Python executable not found: $python" >&2
    exit 1
fi
if [[ ! -f .env ]]; then
    echo "Create .env from .env.example before starting the bot." >&2
    exit 1
fi

mkdir -p data
exec 9>data/polling.lock
flock -n -E 99 9
lock_status=$?
if (( lock_status == 99 )); then
    exit 0
elif (( lock_status != 0 )); then
    exit "$lock_status"
fi

export CPANEL_MODE=true
"$python" -m alembic upgrade head 9>&- || exit 1

child=""
stop() {
    if [[ -n "$child" ]]; then
        kill -TERM "$child" 2>/dev/null || true
        wait "$child" 2>/dev/null || true
    fi
    exit 0
}
trap stop TERM INT

delay=5
while true; do
    started=$SECONDS
    "$python" -X utf8 -m app.main >>data/polling.log 2>&1 &
    child=$!
    wait "$child"
    status=$?
    child=""
    if (( SECONDS - started >= 60 )); then
        delay=5
    fi
    printf '%s Bot exited (%s). Retrying in %ss.\n' "$(date -Is)" "$status" "$delay"
    sleep "$delay" 9>&- &
    child=$!
    wait "$child"
    child=""
    if (( delay < 60 )); then
        delay=$((delay * 2 > 60 ? 60 : delay * 2))
    fi
done

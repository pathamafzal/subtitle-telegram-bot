#!/usr/bin/env bash
# Run from cPanel Cron Jobs. The polling supervisor holds its own lock.
set -eu
umask 077

app_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$app_dir/data"

if ! command -v flock >/dev/null; then
    echo "flock is required to run one polling process." >&2
    exit 1
fi

if flock -n "$app_dir/data/polling.lock" true; then
    nohup bash "$app_dir/deploy/run_forever.sh" "$@" </dev/null >>"$app_dir/data/supervisor.log" 2>&1 &
fi

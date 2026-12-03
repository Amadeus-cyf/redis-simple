#!/bin/sh
set -u

server="$1"
shift
. "$(dirname "$0")/wait_for_server.sh"
# The default port, which the command clients connect to.
require_free_port 8080 || exit $?

# The server saves an RDB file at shutdown and loads it at startup, so each
# run gets a directory of its own.
work_dir="$(mktemp -d "${TMPDIR:-/tmp}/redis_simple_commands.XXXXXX")"

# REDIS_SIMPLE_SERVER_ARGS adds server flags, such as "--io-threads 4"; it is
# split on spaces on purpose.
# shellcheck disable=SC2086
"$server" --dir "$work_dir" ${REDIS_SIMPLE_SERVER_ARGS:-} &
server_pid=$!

cleanup() {
  if [ -n "$server_pid" ] && kill -0 "$server_pid" 2>/dev/null; then
    kill -TERM "$server_pid" 2>/dev/null || true
    wait "$server_pid" 2>/dev/null || true
  fi
  rm -rf "$work_dir"
}
trap cleanup EXIT INT TERM

wait_for_server "$server_pid" 8080 || exit $?

status=0
for client in "$@"; do
  run_client "$client"
  client_status=$?
  if [ "$client_status" -ne 0 ]; then
    status="$client_status"
    break
  fi
done
if [ "$status" -ne 0 ]; then
  exit "$status"
fi

# Stop the server gracefully and fail if it exits with an error, such as a
# sanitizer report (ThreadSanitizer and LeakSanitizer report at exit).
kill -TERM "$server_pid"
wait "$server_pid"
server_status=$?
server_pid=""
report_server_exit "$server_status"

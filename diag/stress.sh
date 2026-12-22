#!/bin/sh
# DIAGNOSTIC ONLY. Runs one test in fresh processes and counts failures.
# usage: stress.sh <test binary> <gtest filter> <runs> <stop after failures>
binary=$1
filter=$2
runs=$3
limit=$4
out=diag-stress.$$.out
failures=0
run=0
started=$(date +%s)
# A run that never ends is killed, where the system has timeout(1).
if command -v timeout > /dev/null 2>&1; then
  watchdog="timeout -s KILL 180"
else
  watchdog=""
fi
while [ "$run" -lt "$runs" ] && [ "$failures" -lt "$limit" ]; do
  run=$((run + 1))
  $watchdog "$binary" --gtest_filter="$filter" > "$out" 2>&1
  status=$?
  # A filter that matches no test exits with 0 too: only one passed test
  # counts as a pass.
  if [ "$status" -ne 0 ] || ! grep -q 'PASSED  \] 1 test' "$out"; then
    failures=$((failures + 1))
    echo "=== failure $failures, in run $run, exit status $status"
    grep -v '^\[ RUN\|^\[       OK\|^\[---\|^\[===\|^Note: \|^Running main' "$out" | head -400
  fi
done
rm -f "$out"
echo "RESULT $filter: $failures failures in $run runs, $(( $(date +%s) - started )) s"

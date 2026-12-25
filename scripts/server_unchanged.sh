#!/usr/bin/env bash
# Reads changed paths, one per line, and exits 0 when none of them can change
# the server the benchmark measures, or how it measures: benchmark.yml then
# measures nothing for the pull request, and autoloop/engine/next_step.py
# needs no verdict for it. Measuring two identical servers on shared runners
# only shows noise, such as a p99 latency 35% apart.
#
# What can change it: the server's sources and headers (outside the folders
# of other binaries, and not test files), the build's files (CMake, the
# presets, the submodules), and what measures or judges (scripts/measure/,
# build_latest_redis.sh, benchmark.yml, and this script). Everything else
# cannot: docs, tests and their helpers, the test client library (cli/, which
# only tests link), the integration and fuzz targets, microbenchmarks, other
# workflows, other scripts, .claude/, and autoloop/. No paths at all count as
# a change: the caller could not list them.
set -euo pipefail
found=0
while IFS= read -r path || [[ -n "${path}" ]]; do
  [[ -n "${path}" ]] || continue
  found=1
  case "${path}" in
    scripts/measure/* | scripts/build_latest_redis.sh | \
      scripts/server_unchanged.sh | .github/workflows/benchmark.yml)
      exit 1 ;;
    CMakeLists.txt | */CMakeLists.txt | CMakePresets.json | cmake/* | \
      third_party/* | .gitmodules)
      exit 1 ;;
    cli/* | integration/* | fuzz/* | benchmarks/* | .claude/* | autoloop/*) ;;
    *_test.cpp | *_test_util.h) ;;
    *.c | *.cc | *.cpp | *.h | *.hpp) exit 1 ;;
    *) ;;
  esac
done
[[ "${found}" -eq 1 ]]

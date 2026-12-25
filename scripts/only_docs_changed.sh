#!/usr/bin/env bash
# Reads changed paths, one per line, and exits 0 when all of them are "docs"
# in the wide sense this script's callers mean: paths nothing is built from
# and no CI job but Quality, which runs for every change, reads. Those are
# Markdown, LICENSE, and anything under .claude/ (the agents, the skills) or
# autoloop/ (the automation's Python scripts, whose unit tests Quality runs). ci.yml
# then skips its other jobs, and benchmark.yml measures nothing. Everything
# else is code: scripts/, .github/, CMake files, sources, tests, and
# submodules. No paths at all count as code: the caller could not list them.
#
# autoloop/engine/next_step.py's BUILT_CODE is narrower, since it decides
# review rounds by what the compilers build: scripts and workflows are code
# here but not there. Outside these two, every path BUILT_CODE matches is code
# here too, which next_step_test.py checks; under them, even a .cpp file is
# docs here, since nothing builds it. Before adding a path here, check that
# no build, test, or CI job other than Quality reads it.
set -euo pipefail

found=0
while IFS= read -r path || [[ -n "${path}" ]]; do
  [[ -n "${path}" ]] || continue
  found=1
  case "${path}" in
    *.md | LICENSE | .claude/* | autoloop/*) ;;
    *) exit 1 ;;
  esac
done
[[ "${found}" -eq 1 ]]

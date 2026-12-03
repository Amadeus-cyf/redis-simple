#!/usr/bin/env bash
# Reads changed paths, one per line, and exits 0 when nothing is built from
# any of them and no CI job but Quality, which runs for every change, reads
# them: Markdown, LICENSE, and anything under .claude/ (the agents, the
# skills, and the automation's Python scripts, whose unit tests Quality
# runs). ci.yml then skips its other jobs, and benchmark.yml measures
# nothing. Everything else is code: scripts/, .github/, CMake files,
# sources, tests, and submodules. No paths at all count as code: the caller
# could not list them.
#
# .claude/automation/next_step.py's BUILT_CODE is narrower, since it decides
# review rounds by what the compilers build: scripts and workflows are code
# here but not there. Every path BUILT_CODE matches is code here too, which
# next_step_test.py checks. Before adding a path here, check that no build,
# test, or CI job other than Quality reads it.
set -euo pipefail

found=0
while IFS= read -r path || [[ -n "${path}" ]]; do
  [[ -n "${path}" ]] || continue
  found=1
  case "${path}" in
    *.md | LICENSE | .claude/*) ;;
    *) exit 1 ;;
  esac
done
[[ "${found}" -eq 1 ]]

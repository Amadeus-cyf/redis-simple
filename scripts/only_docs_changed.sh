#!/usr/bin/env bash
# Reads changed paths, one per line, and exits 0 when all of them are
# documentation, which no build, test, or measurement depends on. No paths at
# all is not "only documentation": the caller could not list them.
set -euo pipefail

found=0
while IFS= read -r path || [[ -n "${path}" ]]; do
  [[ -n "${path}" ]] || continue
  found=1
  case "${path}" in
    *.md | LICENSE) ;;
    *) exit 1 ;;
  esac
done
[[ "${found}" -eq 1 ]]

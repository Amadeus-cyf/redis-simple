#!/usr/bin/env bash
#
# Builds the latest stable Redis release from source, as the reference server
# for the differential and interoperability scripts, with the redis-cli and
# redis-benchmark the measurement scripts use. Nothing is installed: the
# binaries stay in DIRECTORY/src.
#
# Usage: scripts/build_latest_redis.sh DIRECTORY
#        scripts/build_latest_redis.sh --print-version
#
# Prints the directory holding redis-server, redis-cli, and redis-benchmark
# on the last line. A DIRECTORY that already holds the release's source, such
# as one restored from a cache, is kept, and make builds only the programs
# missing from it or built with another allocator. Set REDIS_VERSION to build
# a specific release instead of the latest, and REDIS_MALLOC to build with an
# allocator other than libc, such as jemalloc (Redis' default on Linux).

set -euo pipefail

repository="https://github.com/redis/redis.git"
programs=(redis-server redis-cli redis-benchmark)

latest_version() {
  # Release tags are plain MAJOR.MINOR.PATCH; release candidates and
  # milestones carry a suffix and are skipped.
  git ls-remote --tags --refs "${repository}" |
    awk -F/ '{print $3}' |
    grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' |
    sort -V |
    tail -n 1
}

if [[ $# -ne 1 ]]; then
  echo "usage: $0 DIRECTORY | --print-version" >&2
  exit 1
fi

version="${REDIS_VERSION:-$(latest_version)}"
if [[ -z "${version}" ]]; then
  echo "$0: could not find the latest Redis release" >&2
  exit 1
fi
if [[ "$1" == "--print-version" ]]; then
  echo "${version}"
  exit 0
fi

directory="$1"
malloc="${REDIS_MALLOC:-libc}"

# Whether every program in DIRECTORY/src was built from this release, and
# with this allocator. The server prints its allocator; the other programs
# are built with it.
programs_are_current() {
  local program output
  for program in "${programs[@]}"; do
    [[ -x "${directory}/src/${program}" ]] || return 1
    output="$("${directory}/src/${program}" --version)" || return 1
    if [[ "${program}" == redis-server ]]; then
      [[ "${output}" == *"v=${version} "* ]] || return 1
      [[ "${output}" == *" malloc=${malloc}"* ]] || return 1
    elif [[ "${output}" != "${program} ${version}" &&
        "${output}" != "${program} ${version} "* ]]; then
      return 1
    fi
  done
}

if ! grep -qs "REDIS_VERSION \"${version}\"" "${directory}/src/version.h"; then
  rm -rf "${directory}"
  git clone --quiet --depth 1 --branch "${version}" "${repository}" \
    "${directory}"
fi
if ! programs_are_current; then
  jobs="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)"
  # One make in src/ for every program: the top-level Makefile runs a make
  # per goal, and two at once build the same dependencies in deps/ at the
  # same time, which sometimes fails. make skips the programs that are up to
  # date, and builds everything again when the allocator changed.
  make -C "${directory}/src" -j"${jobs}" BUILD_TLS=no MALLOC="${malloc}" \
    "${programs[@]}" >"${directory}/build.log" 2>&1 || {
    # With parallel jobs, the error may be well before the end.
    # grep finds nothing in some failed builds, which must not end the
    # script before the tail below.
    grep -n -E "error|Error [0-9]" "${directory}/build.log" |
      head -n 20 >&2 || true
    tail -n 40 "${directory}/build.log" >&2
    exit 1
  }
fi

echo "Redis ${version} is built" >&2
echo "${directory}/src"

#!/usr/bin/env bash
# Installs the LLVM release the project pins from LLVM's GitHub release for
# Linux (x86_64 or arm64) into DIR, and prints DIR/bin for PATH:
#
#   scripts/install_llvm.sh build/llvm
#   scripts/install_llvm.sh --print-version
#
# Only clang, clang-format, clang-tidy, run-clang-tidy, and clang's resource
# directory (its headers and the sanitizer and libFuzzer runtimes) are kept,
# about 560 MB of the 2 GB archive. An installation of the same version in
# DIR is reused, so CI can cache DIR. scripts/format.sh and
# scripts/run_clang_tidy.sh look in build/llvm/bin first. On macOS, use
# `brew install llvm` instead.
set -euo pipefail

# To move to another release, change the version and both archives' SHA-256,
# which the release's build attestation next to each archive lists
# (LLVM-<version>-Linux-<arch>.tar.xz.jsonl, a base64 in-toto statement).
readonly version=23.1.7
readonly x64_sha256=18d3b71c62d87d2593e10fb8043b2c7484f3467fd2628c0055ff4629bfe48d78
readonly arm64_sha256=66cef051e42dd9b131130495079886549a51c6c03766636a7ec3d505c04ff153
readonly major="${version%%.*}"
# What is kept of the archive, as paths in it under its top directory.
readonly kept=(bin/clang bin/clang++ "bin/clang-${major}" bin/clang-format
  bin/clang-tidy bin/run-clang-tidy "lib/clang/${major}")
# Recorded in DIR, so an installation is reused only when both match.
readonly installation="${version} ${kept[*]}"

if [[ "${1:-}" == "--print-version" ]]; then
  printf '%s\n' "${version}"
  exit 0
fi
directory="${1:?usage: install_llvm.sh DIR | --print-version}"

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64)
    arch=X64
    sha256="${x64_sha256}"
    ;;
  Linux-aarch64 | Linux-arm64)
    arch=ARM64
    sha256="${arm64_sha256}"
    ;;
  *)
    printf 'install_llvm.sh supports Linux on x86_64 and arm64; on macOS run `brew install llvm`.\n' >&2
    exit 1
    ;;
esac

# Holds the installed version and what was kept, and marks DIR as one this
# script may replace.
readonly marker="${directory}/llvm-version"
if [[ -f "${marker}" && "$(<"${marker}")" == "${installation}" ]]; then
  (cd "${directory}/bin" && pwd)
  exit 0
fi
# DIR is deleted and made again, so refuse one that holds anything else.
if [[ -e "${directory}" && ! -f "${marker}" ]] &&
  [[ ! -d "${directory}" || -n "$(ls -A "${directory}")" ]]; then
  printf '%s exists and holds no installation from install_llvm.sh.\n' \
    "${directory}" >&2
  exit 1
fi
rm -rf "${directory}"
mkdir -p "${directory}"
# Written first, so a run that stops partway is replaced by the next one.
printf 'incomplete\n' >"${marker}"

name="LLVM-${version}-Linux-${arch}"
url="https://github.com/llvm/llvm-project/releases/download/llvmorg-${version}/${name}.tar.xz"
archive="${directory}/${name}.tar.xz"
# A long download can be cut off; resume it rather than start again.
for attempt in 1 2 3 4 5; do
  if curl --fail --silent --show-error --location --continue-at - \
    --output "${archive}" "${url}"; then
    if printf '%s  %s\n' "${sha256}" "${archive}" | sha256sum --check --status; then
      break
    fi
    # The download finished but does not match: start it again.
    printf '%s does not match its SHA-256\n' "${archive}" >&2
    rm -f "${archive}"
  fi
  if [[ "${attempt}" -eq 5 ]]; then
    printf 'Could not download %s\n' "${url}" >&2
    exit 1
  fi
  sleep 5
done
tar -xJf "${archive}" -C "${directory}" --no-same-owner --strip-components=1 \
  "${kept[@]/#/${name}/}"
rm "${archive}"
printf '%s\n' "${installation}" >"${marker}"
(cd "${directory}/bin" && pwd)

# Scripts

Run every script from the repository root.

- `run_*.sh`: CTest and CI runners (integration tests, leak check,
  clang-tidy, the Linux Docker check). The integration runners source
  `wait_for_server.sh`, which waits until a started server accepts
  connections (polling with `nc -z`, or one second where that is missing)
  instead of a fixed sleep, and stops a server that never does. Before
  starting a server, the runners call its `require_free_port`, which fails
  when another process, such as a server left from an earlier run, already
  holds the port.
- `format.sh`: clang-format wrapper.
- `install_llvm.sh`: installs the LLVM release CI pins (clang, clang-format,
  clang-tidy) on Linux.
- `compare_with_redis.py`, `compare_side_effects.py`, `check_*`,
  `run_redis_compatibility_check.sh`, `build_latest_redis.sh`: comparisons
  with a real Redis.
- `make_rdb_fixture.py`: writes the RDB files in `server/rdb/testdata/` with
  a real Redis.
- [`measure/`](measure/README.md): performance and memory measurement,
  not used by CTest or `ci.yml`; the benchmark workflow runs some of them.
- `automation/`: the auto-research automation's scripts (below).

## Automation

The auto-research automation is a cloud routine that runs twice a week and
does one step per run: it opens one `auto/` pull request, answers what it
needs, or reviews it, with the agents in `.claude/agents/`. These scripts
only read; they call GitHub's REST API through `gh api`, since GraphQL is
blocked in the cloud sandbox:

- `automation/next_step.py [--upstream FILE]` prints the run's step as
  JSON: `upgrade`, `implement`, `fix`, `review`, `final-check`, or `none`,
  with the pull request and why. It counts review rounds from the review
  agent's tagged reviews, reads CI and the benchmark verdict (the `verdict`
  artifact) for the head, waits while either still runs, and keeps one
  `auto/` pull request open at a time. It checks the changed files itself
  for edits to the benchmark judge, since a pull request's benchmark run
  uses its own copy of the workflow.
- `automation/check_upstream.py [--json]` lists what is behind its latest
  release: the Redis release `CLAUDE.md` follows, CI's LLVM pin, the
  submodules, and the GitHub Actions. Its `--json` output is
  `next_step.py`'s `--upstream`, which skips an upgrade an open pull
  request already makes. It reminds the reader to check the Google style
  guide's C++ version, a web page.
- `automation/hot_functions.py DIR --function NAME` shows each function's
  share of a workload's instructions, from the callgrind files
  `measure/profile_server.sh` keeps in `PROFILE_OUTPUT_DIR`, and whether a
  function's inclusive share can reach the judge's 2% gain. An idea whose
  function cannot is dropped before an agent spends anything on it.

Their tests use recorded GitHub responses and a callgrind file in
`automation/testdata/`, and run in CI's Quality job:

```sh
python3 -m unittest discover -s scripts/automation -p '*_test.py'
```

## Leak check

Run the platform-specific memory leak check after building the corresponding
preset:

```sh
scripts/run_leak_check.sh
```

On macOS, the script runs the debug unit-test binary under Apple's `leaks`
tool because Apple AddressSanitizer does not provide LeakSanitizer. It skips
death tests, `AofTest`, and `RdbBackgroundSaveTest`, whose forked children
stall `leaks`. On Linux, it runs the complete sanitizer CTest suite with
LeakSanitizer explicitly enabled.

## Comparing with Redis

When a reference Redis server is available on port 6379, run the focused
differential protocol and command check with:

```sh
scripts/run_redis_compatibility_check.sh build/debug/redis_simple
```

The script uses `redis-cli` against both servers and covers RESP requests,
spaces in arguments, expiration replies, sorted-set range semantics, and
transaction replies.

To compare every supported command's replies, edge cases and seeded random
operations included, in RESP2 and RESP3 (the script starts both servers):

```sh
scripts/compare_with_redis.py build/debug/redis_simple
```

To compare what replies do not show, each write command's change count,
whether it fails another client's `WATCH`, and the keyspace it leaves
behind (so a failed command that leaves an empty key shows up):

```sh
scripts/compare_side_effects.py build/debug/redis_simple
```

With `redis-server` 7 or later installed, check that each server loads the
other's AOF directory:

```sh
scripts/check_aof_interop.sh build/debug/redis_simple
```

It runs every write command this server supports, with a rewrite in
between, loads the directory in the other server, and compares the
keyspaces. Set `INTEROP_KEEP=1` to keep the directories for inspection.

With `redis-server` 7.2 or later, check that each server loads the other's
RDB file:

```sh
scripts/check_rdb_interop.py build/debug/redis_simple
```

It fills one server with every type in each of its encodings, with edge
cases such as entries at listpack size limits, saves, loads the file in the
other server, and compares every key, in both directions and without Redis'
compression and checksum.

`RdbTest` loads files Redis itself wrote, from `server/rdb/testdata/`. When
a Redis release changes what it writes, add its file:

```sh
scripts/make_rdb_fixture.py build/reference-redis/src/redis-server \
    server/rdb/testdata/redis_8_12.rdb
```

It fills a fresh `redis-server` with the keyspace `RdbTest` expects (every
type in each of its encodings, expirations, a key that has expired, and
listpack values at backlen boundaries) and saves it.

## Formatting and clang-tidy

Format project C++ files with:

```sh
cmake --build --preset debug --target format
```

Formatting is pinned to clang-format 23 so local and CI output remains stable.
On Linux, `scripts/install_llvm.sh build/llvm` installs it with the rest of
the LLVM tools CI uses: it downloads the release it pins (23.1.7) from LLVM's
GitHub releases, checks the archive against the SHA-256 it pins, and keeps
clang, clang-format, clang-tidy, run-clang-tidy, and clang's resource
directory, about 560 MB of the 2 GB archive. An existing installation of that
version is reused. On macOS, run `brew install llvm`.
`scripts/format.sh` looks in `build/llvm/bin` first, then discovers other
installations, and honors `CLANG_FORMAT_BIN` when it points to a clang-format
23 executable.

Check formatting without modifying files with:

```sh
scripts/format.sh --check
```

Run clang-tidy with the project wrapper:

```sh
scripts/run_clang_tidy.sh
```

The wrapper checks every project file, or only the files it is given
(`scripts/run_clang_tidy.sh server/db/db.cpp`, as regular expressions). It
uses `build/debug/compile_commands.json` by default, and the clang-tidy in
`build/llvm/bin` when `scripts/install_llvm.sh` installed one, or Homebrew's
LLVM toolchain on macOS. Set `BUILD_DIR`, `CLANG_TIDY_BIN`, or
`RUN_CLANG_TIDY_BIN` to override those defaults.

## Linux check from macOS

Run the Linux build and test flow locally from macOS through Docker:

```sh
scripts/run_linux_docker_check.sh
```

On its first run, the Docker helper creates a local Ubuntu 24.04 toolchain image
without mounting the repository. Build and test runs then disable container
networking, mount the repository read-only, drop Linux capabilities, and build
under a temporary filesystem. This validates the Linux `epoll` poller without
writing Linux artifacts into the working tree or exposing source code to the
container network. Set `DOCKER_BASE_IMAGE`, `DOCKER_TOOLCHAIN_IMAGE`, or
`LINUX_DOCKER_BUILD_DIR` to override the defaults.

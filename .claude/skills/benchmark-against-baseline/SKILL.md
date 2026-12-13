---
name: benchmark-against-baseline
description: Measure a change's CPU and memory cost against main (or another ref) with this repository's benchmarks, and find the functions behind any regression. Use for performance work, and before opening a pull request that touches a hot path.
---

# Benchmark against a baseline

Compare the change with a build of the code it replaces, never with numbers
remembered from an earlier run. Report instruction counts and bytes per key,
not `redis-benchmark` throughput, which varies more on a small or shared
machine than the effects being measured.

## 1. Build the baseline

Build the base ref in a separate worktree, in release mode, so the working
tree stays untouched:

```sh
base=/tmp/redis_simple_baseline   # any directory outside the repository
git worktree add --detach "${base}" origin/main
git -C "${base}" submodule update --init
(cd "${base}" && cmake --preset release && cmake --build --preset release --target redis_simple)
cmake --preset release && cmake --build --preset release --target redis_simple
```

For a stacked pull request, use its base branch instead of `origin/main`.

## 2. Measure

Pick the tools the change calls for:

| Change | Tool |
| --- | --- |
| Anything on the request path (parsing, command dispatch, replies, the database, the AOF), and RDB saving or loading | `scripts/measure/profile_server.sh build/release/redis_simple "${base}/build/release/redis_simple"` |
| Object layout, encodings, or anything that changes memory per key | `scripts/measure/measure_server_memory.sh build/release/redis_simple "${base}/build/release/redis_simple"` |
| One component (a container, the parser, reply encoding) | `redis_simple_benchmarks`, below |
| Freeing, `FLUSHDB`, `UNLINK`, expiry, the server cron, or anything that forks | `scripts/measure/measure_pauses.py build/release/redis_simple "${base}/build/release/redis_simple" redis-server` |
| Accepting or closing connections, the event loop, socket reads and writes, I/O threads | `scripts/measure/count_syscalls.py build/release/redis_simple "${base}/build/release/redis_simple" redis-server` |
| A summary for a pull request, or any CPU measurement on macOS, where callgrind does not run | `scripts/measure/compare_builds.py "${base}/build/release/redis_simple" build/release/redis_simple`; for one workload, `scripts/measure/measure_server_cpu.sh` |
| The RDB writer, `BGSAVE`, AOF rewrites | `scripts/measure/measure_snapshot_io.py build/release/redis_simple "${base}/build/release/redis_simple" redis-server --trace` |

Instruction counts and memory per key only see the request path of
long-lived connections. The last three tools cover what they miss, and each
takes `redis-server` as one of its binaries, so the change is compared with
Redis as well as with the baseline. When looking for improvements rather
than checking a change, run all of them: a flat callgrind profile does not
mean nothing is left.

`profile_server.sh` runs eleven workloads under callgrind; `-w` picks some
(`-w pipelined-get,aof-writes`). `rdb-save-load` covers `SAVE` and loading
at startup (`server/rdb/`), `aof-load` covers replaying an AOF, and `list-edits` covers `LSET`,
`LINDEX`, `LTRIM`, and `LREM`. Set `PROFILE_OUTPUT_DIR` to keep the
callgrind files for step 3. A change that should not affect performance,
such as a refactor, stays within about 1% on every workload; anything more
has a cause worth finding.

For a component, build `redis_simple_benchmarks` in both trees and compare them
with Google Benchmark's tool:

```sh
cmake --build --preset release --target redis_simple_benchmarks
(cd "${base}" && cmake --build --preset release --target redis_simple_benchmarks)
python3 third_party/benchmark/tools/compare.py benchmarks \
  "${base}/build/release/redis_simple_benchmarks" build/release/redis_simple_benchmarks \
  --benchmark_filter=<Group> --benchmark_repetitions=5
```

`measure_pauses.py` reports, per scenario, how long the command took, the
longest and 99th-percentile PING round trip of another client, PINGs
answered per second, and the length of the window those cover; for `expire`,
the time from the last deadline until no key is left. Its timings vary between runs: trust differences of
several times or tens of milliseconds, and repeat a run before reporting a
smaller one. `count_syscalls.py` prints system calls per connection
(`connect`) and per operation (`unpipelined`, `pipelined`, `io-threads`); a
call Redis does not make is worth explaining. `measure_snapshot_io.py`
reports how much of the finished file stays in the page cache, the growth of
dirty pages during the save, and, with `--trace`, the server's and its
child's sync calls.

`compare.py` needs `pip install scipy`; without it, run the same filter in
both binaries and compare the reported times by hand. Treat differences under
about 5% as noise on a shared machine.

## 3. Find the cause of a regression

Compare the two callgrind files of the workload that regressed, function by
function:

```sh
scripts/measure/compare_callgrind.py "${PROFILE_OUTPUT_DIR}/baseline-<workload>.cg" \
  "${PROFILE_OUTPUT_DIR}/binary-<workload>.cg"
```

Patterns seen in this repository:

- A function appears with a large count and its caller shrinks by a similar
  amount: it was inlined before and is now a call, often after it grew or
  moved to another file. Check the cheap common case before calling it, or
  mark it `[[gnu::always_inline]]` (as `Client::PropagateMutation` is).
- A parser or encoder function grows on every request: a rare case joined
  the hot path. Move it into a `[[gnu::cold, gnu::noinline]]` helper, as the
  request parser does.
- `memcpy`, `malloc`, or `operator new` grows: a copy or allocation was added
  per request. Look for a temporary `std::string` or a container that is no
  longer reused.

Re-run the affected workloads after each fix (`-w`), then the full set once
at the end.

## 4. Every platform

Steps 1 to 3 run on one machine. The benchmark workflow
(`.github/workflows/benchmark.yml`) measures the pull request on Linux
x86_64 and arm64, macOS arm64, and macOS x86_64 (while GitHub offers Intel
runners): instruction counts on Linux and on macOS runners that count them,
memory per key on Linux, and server CPU, throughput, p50 and p99 latency,
and memory after loading data on every platform, and its judge holds each of
them to its noise band. It runs by
itself for `auto/` branches; for any other pull request, dispatch it:

```sh
gh api -X POST repos/Amadeus-cyf/redis-simple/actions/workflows/benchmark.yml/dispatches \
  -f ref=main -f 'inputs[pr]=<number>'
```

While GitHub is short of arm64 macOS runners (the benchmark measures
`macos-latest` whatever CI's `CI_MACOS` says; see "Benchmarks" in
`docs/development.md`), add `-f 'inputs[platforms]=linux'` so the run does
not wait on that queue; its verdict is then `pass-partial` at best, which
does not let a pull request go ahead. Never do that for an `auto/` pull
request, or while another benchmark run for the same pull request is queued
or running: the dispatch shares that run's concurrency group and cancels it.

It compares the commit the branch was cut from with the head, alternating
base, head, and the base again for five rounds (ten for macOS's server
CPU), and posts one comment, which later runs update in place: the
verdict, then each job's tables folded under a line such as "Linux
x86_64: CPU". The A/A column
compares the base with itself, but one run's A/A change does not bound a
row's noise. A change counts only when it is larger than both its own A/A
change and that platform's noise band (the table under "Reading the tables"
in `scripts/measure/README.md`), and the base's and head's ranges do not
overlap, and every row must show it is within its platform's tolerance, or
its job measures it again (`scripts/measure/README.md`, "Tolerances").
`judge_benchmark.py` applies those rules to every row, and the comment
starts with its verdict: read that before opening the tables. A pull request that
claims a gain names it in its body (`Benchmark-Targets:`, see "The verdict" in
`scripts/measure/README.md`). The same rounds run locally with
`scripts/measure/benchmark_rounds.py BASE HEAD` (see
`scripts/measure/README.md`).

## 5. Report and clean up

Put the table from step 2 in the pull request, with the baseline named, and
explain any change over 1%. Add the benchmark workflow's tables, or say
that they are pending. Then remove the worktree:

```sh
git worktree remove --force "${base}"
```

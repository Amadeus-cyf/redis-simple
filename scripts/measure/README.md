# Measurement scripts

Scripts that measure the whole server. Run them from the repository root.
None is part of CTest or `ci.yml`; the benchmark workflow runs some of them on
every platform ([below](#the-benchmark-workflow)).

Contents: [Scripts](#scripts) · [Rounds with an A/A pair](#rounds-with-an-aa-pair)
· [The benchmark workflow](#the-benchmark-workflow) · [The verdict](#the-verdict)
· [Tolerances](#tolerances) · [Targets](#targets) ·
[Reading the tables](#reading-the-tables)

## Scripts

| Script | Measures | Needs |
| --- | --- | --- |
| `profile_server.sh` | instructions per workload, with callgrind | Linux, valgrind |
| `compare_callgrind.py` | the functions whose counts changed most between two callgrind files | |
| `measure_server_memory.sh` | idle and loaded resident memory, and bytes per key | |
| `measure_pauses.py` | the pauses other clients see during `DEL`, `UNLINK`, `FLUSHDB`, `BGSAVE`, and `BGREWRITEAOF`, and how soon expired keys go | |
| `count_syscalls.py` | system calls per connection and per request | Linux, strace |
| `measure_snapshot_io.py` | how a `BGSAVE` or rewrite writes its file: dirty pages, page cache left behind, and with `--trace` the sync calls | Linux for pages and `--trace` |
| `compare_builds.py` | throughput, p50 and p99 latency, and server CPU for ten workloads, then memory: tables for a pull request | macOS or Linux |
| `measure_server_cpu.sh` | server CPU seconds for one `redis-benchmark` workload of your choice | macOS or Linux |
| `benchmark_rounds.py` | any of the above in alternating rounds, with an A/A pair | |
| `judge_benchmark.py` | the verdict on `benchmark_rounds.py`'s runs | |
| `latency_distribution.py` | reads `redis-benchmark`'s latency distributions and pools them | |

All of them need `redis-benchmark` and `redis-cli`: `brew install redis`,
`apt install redis-tools`, or `scripts/build_latest_redis.sh DIRECTORY`, which
builds the latest release into `DIRECTORY/src`.

```sh
# Instructions per workload, and memory per key (each takes a baseline too)
scripts/measure/profile_server.sh build/release/erukv path/to/baseline/erukv
scripts/measure/measure_server_memory.sh build/release/erukv path/to/baseline/erukv
# Pauses, system calls, and snapshot I/O: any number of binaries
scripts/measure/measure_pauses.py build/release/erukv path/to/baseline/erukv redis-server
scripts/measure/count_syscalls.py build/release/erukv path/to/baseline/erukv redis-server
scripts/measure/measure_snapshot_io.py build/release/erukv path/to/baseline/erukv redis-server --trace
# Throughput, latency, CPU, and memory tables; CPU for one workload
scripts/measure/compare_builds.py path/to/baseline/erukv build/release/erukv
scripts/measure/measure_server_cpu.sh 7460 7 build/release/erukv path/to/baseline/erukv -- -t set,get -n 2000000 -P 16
```

### `profile_server.sh`

- **Workloads:** twelve, chosen with `-w` (`-w unpipelined,aof-writes`): a
  small command mix, pipelined and unpipelined `GET`/`SET`, 4 KB and 36-byte
  values, 1,000-member collection reads, writes with AOF on, keys with TTLs
  plus `SCAN`, saving and loading an RDB file of every type, replaying an AOF,
  editing lists by position, and `held-out` ("Rounds with an A/A pair").
- **Why instructions:** counts barely vary between runs, so a few percent is
  reliable even on a busy or small machine. They miss cache misses, so
  confirm a large change with throughput on a quiet machine.
- **Details:** set `PROFILE_OUTPUT_DIR` to keep the callgrind files, which
  `callgrind_annotate` breaks down by function and `compare_callgrind.py`
  compares.

### `measure_server_memory.sh`

- **Keys** are 16 bytes. A key's entry is 56 bytes plus its name (64 plus its
  name with libstdc++), rounded up to the allocator's size class, with or
  without a TTL. `MEMORY_VALUE_SIZES`, `MEMORY_REQUESTS`, and
  `MEMORY_KEY_RANGE` change the load.
- **It waits for memory to settle:** at least `MEMORY_SETTLE_SECONDS` (default
  3; `benchmark_rounds.py --settle` sets it), and until the readings of the
  last 1.5 s, one every 0.25 s, are within 64 KiB. It fails if they still are
  not 10 s later.
- **Why:** the keyspace's last rehash frees its old table up to a second after
  the load ends (the server returns freed memory once a second,
  `MemoryPurger`), and a reading taken at once counted that 4 MiB table in
  some runs: 5 bytes more per key in two of nine runs of one build.
- **A load that ends during a rehash** leaves the rest to the cron, 1 ms every
  100 ms, and memory stays flat until the old table goes, 1.6 to over 3 s
  after 916,000 requests. Give such loads a larger `MEMORY_SETTLE_SECONDS`.
- **On Linux** each server starts with transparent huge pages off (as for
  `compare_builds.py`, below), since bytes per key subtract the idle memory,
  which huge pages round up by a different amount in each build. It stops
  with an error when it cannot turn them off, or a server exits or does not
  answer `PING`.

### The other scripts

- **`measure_pauses.py`** times with a `PING` loop, so its numbers vary:
  compare large effects, such as tens of milliseconds, and repeat a run
  before reporting a small one. Its `window s` column is how long the `PING`
  columns cover, so compare `>1ms` counts only between similar windows. `-s`
  picks scenarios and `-n` the number of keys or elements.
- **`count_syscalls.py`** attaches strace after startup, so the counts cover
  only the workload; `connect` opens a connection per request. strace slows
  the server, so compare binaries rather than reading the counts as absolute.
- **`measure_snapshot_io.py`** must write to a disk, not a tmpfs: pass `--dir`
  if the temporary directory is one.
- **`compare_builds.py`** starts a fresh server per measurement and alternates
  the builds. It reports the median of `--runs` runs for throughput, p50 and
  p99 of all the runs' requests together ("Pooled latency"), and the minimum
  for CPU. `--only latency` or `--only memory` prints one table, and `--case
  TEXT` the rows whose label holds the text. Memory is resident memory on
  Linux, and the physical footprint on macOS, whose resident memory counts
  pages the allocator returned.
- **Huge pages:** on Linux, `compare_builds.py` starts each server with
  transparent huge pages off, as Redis does for itself: where the kernel
  allows them (`madvise`, common on CI runners), khugepaged collapsing part of
  mimalloc's arena added several MiB to some readings.
- **Noise:** throughput and latency vary by a few percent between runs, so
  trust the CPU column for small differences, and instruction counts where
  callgrind runs.
- **`measure_server_cpu.sh`** takes extra server arguments in `SERVER_ARGS`,
  and data to load first in `PRELOAD` (`redis-benchmark` arguments) or
  `PRELOAD_CLI` (a `redis-cli` command).

## Rounds with an A/A pair

`benchmark_rounds.py` runs the tools above in rounds, for machines whose speed
drifts while they measure, such as shared CI runners:

```sh
scripts/measure/benchmark_rounds.py path/to/baseline/erukv build/release/erukv
scripts/measure/benchmark_rounds.py BASE HEAD --tools latency,memory --workloads "AOF always, pipeline 16; sorted set" --rounds 3
```

- **A round** measures the base, the head, then the base again; `--rounds`
  sets how many (default 5). Every table gives each build's median with the
  range of its runs, the change from base to head, and the A/A change from
  base to base again: how far the numbers moved with nothing changed. One
  run's A/A change can be smaller than the noise ("Reading the tables").
- **Latency** is pooled instead: each build's p50 or p99 of all its rounds'
  requests together, with the range of each round's own ("Pooled latency").
- **`--tools`** picks `instructions` (`profile_server.sh`), `bytes-per-key`
  (`measure_server_memory.sh`), and `latency` and `memory`
  (`compare_builds.py`), all four by default: about 45 minutes on a 2-core
  machine.
- **On macOS,** where callgrind does not run, `latency` also compares the
  instructions each server retired (`proc_pid_rusage`): at most 0.3% apart
  between identical builds on an M5 Max. Virtual machines without CPU
  counters count none, and the output says so.
- **`--workloads`** takes items separated by semicolons, since some labels
  hold commas: `profile_server.sh`'s names, `bytes-per-key`, and text to look
  for in `compare_builds.py`'s labels. An item that starts with `=` is a whole
  label, matched exactly.
- **A `redis-server` baseline:** `profile_server.sh` and
  `measure_server_memory.sh`, which run only this server, measure the head
  alone.
- **`--time-limit MINUTES`** starts no round after that long. The tables keep
  the rounds that ran, and a line under each names the rows that ran fewer
  and the ones left out.
- **Seeds:** every round gives its three builds the round's number as
  `ERUKV_HASH_SEED` (the hash seed) and `MEASURE_SEED`
  (`redis-benchmark --seed`), so placement and keys differ between rounds but
  not between builds. Only builds configured with
  `-DERUKV_HASH_SEED_FROM_ENVIRONMENT=ON` read the first; leave it off
  elsewhere, since a known hash seed is open to hash flooding.
- **`held-out`** draws its collection sizes and value lengths from
  `HELD_OUT_SEED`, which the workflow sets anew in every run, so a change
  cannot be tuned to the sizes that judge it.
- **`--json FILE`** writes every run's value for `judge_benchmark.py`.

## The benchmark workflow

`.github/workflows/benchmark.yml` runs `benchmark_rounds.py` on four
platforms. The BSDs, which CI tests in virtual machines, are not measured yet.

| Platform | Runner |
| --- | --- |
| Linux x86_64 | `ubuntu-26.04` |
| Linux arm64 | `ubuntu-26.04-arm` |
| macOS arm64 | `macos-latest` |
| macOS x86_64 | `macos-26-intel`, while GitHub offers Intel runners |

It runs:

- **for every pull request** to `main` from this repository's branches,
  comparing the commit the branch was cut from (its merge base with `main`)
  with the head;
- **by `workflow_dispatch` with `pr`,** for any pull request, the same way:

  ```sh
  gh api -X POST repos/Amadeus-cyf/erukv/actions/workflows/benchmark.yml/dispatches \
    -f ref=main -f 'inputs[pr]=<number>'
  ```

- **by `workflow_dispatch` with `scan`,** for `main` against the latest Redis
  release, built with Redis' default allocator (jemalloc on Linux, libc on
  macOS);
- **by `workflow_dispatch` with `base` and `head`,** for any two commits
  (40-digit ids), with `targets` in place of the pull request's line; it posts
  no comment.

A dispatched run is named for what it measures ("Benchmark pull request
#<number>", "Benchmark main against Redis", or "Benchmark two commits"),
since it runs on `main`'s commit and the API does not show its inputs:
`autoloop/engine/next_step.py` reads the name. `workloads` narrows a
dispatched run, as `--workloads` does, and `platforms: linux` leaves out
macOS.

Each platform has two jobs. Each builds both commits with the release preset,
takes `redis-benchmark` and `redis-cli` from `scripts/build_latest_redis.sh`
(cached), and runs five rounds, ten for macOS's `cpu` job, whose CPU seconds
move more:

| Job | Linux | macOS |
| --- | --- | --- |
| `cpu` | instruction counts (valgrind from apt), server CPU seconds, throughput, p50 and p99 latency | instruction counts where the runner counts them, server CPU seconds, throughput, p50 and p99 latency |
| `memory` | memory per key, resident memory after loading data | physical footprint after loading data |

- **Time limits:** jobs time out after 90 minutes (Intel macOS's `cpu` job)
  or 75. The first measurement starts no round in the last 23 minutes, and
  the Confirm step ("Tolerances") none in the last 8, so a slow runner still
  reports what it measured, with a warning naming the rows it ran short or
  left out. Intel macOS's `cpu` job usually measures for 35 to 42 minutes; a
  runner four to five times slower than usual, which no timeout covers, gives
  an `incomplete` verdict.
- **Reports:** each job writes its tables to its summary and to its log,
  between `===== BEGIN BENCHMARK REPORT` and `===== END BENCHMARK REPORT`
  lines, so a script can take them from the logs API. The `report` job
  gathers them into one comment on the pull request, which later runs update
  in place: the verdict, then each job's tables folded under its title
  ("Linux x86_64: CPU").
- **Other machines:** the `Doubts` job names the workloads whose speed or
  latency would fail the verdict on one machine's word, and each one that a
  speed or latency target claims, mostly none. Three
  `Measure again (PLATFORM, MACHINE)` jobs measure those with the `cpu` job's
  builds ("Tolerances", step 7, and "Targets").
- **Jobs** are named `Measure (PLATFORM, PART)`, and the setup job's
  `runners` output maps each platform to its runner. A newer run for the same
  pull request cancels an older one.
- **Not measured:** a pull request that cannot change the server or how it
  is measured (`scripts/server_unchanged.sh`), such as docs, tests, the test
  client, `.claude/`, `autoloop/`, or other workflows. Two identical servers on shared
  runners only show noise, such as a p99 35% apart. The scripts that measure
  and judge come from `main`, never from the pull request.

### The verdict

`judge_benchmark.py` decides from every job's `--json` file. The `report` job
puts its summary above the tables, uploads `verdict.json`, posts the status as
a `Benchmark verdict` check on the head (not for the scan, which judges no
change), and fails only on a verdict against the change:

| Status | Meaning | `report` job | Check |
| --- | --- | --- | --- |
| `pass` | every row is within its tolerance ("Tolerances"), and every target shows its gain | passes | success |
| `pass-partial` | the same, but only Linux was measured, so it does not let a pull request go ahead | passes | success |
| `no-gain` | a target does not show its gain, for speed and latency on two of three other machines ("Targets") | fails | failure |
| `regression` | a row is worse by a change that counts: more instructions (by more than 1%), server CPU, latency, or memory (bytes per key by more than 0.25%, two steps of the precision it is printed with), or less throughput; or an unclear row ("Tolerances") shows a change that counts, or a slowdown beyond its tolerance with 90% confidence, on both measurements together; for speed and latency, on two of three other machines (step 7) | fails | failure |
| `unclear` | a row is not shown within its tolerance ("Tolerances"), even on both measurements' rounds when its job measured it again, nor on other machines | fails | failure |
| `incomplete` | a job, a tool, or a row is missing, or ran fewer rounds; or nothing else fails the verdict, and the other machines gave too few results for a slowdown or a claimed gain | passes, with a warning that names what is missing | neutral |
| `judge-changed` | the pull request edits `scripts/measure/`, `build_latest_redis.sh`, or the workflow, so a person has to judge it | passes, with a warning | neutral |
| `error` | the judge could not run, such as on a target it cannot read | fails | failure |
| `none` | no verdict: the workflow's, for the scan and a run narrowed with `workloads` | passes | neutral (the scan posts no check) |

- **One commit against itself** (`base` and `head` the same), a record for
  the judge's evaluation (`autoloop/redis/eval/`), tests the judge, not
  a change: whatever the verdict, the `report` job passes and the check is
  neutral.
- **`judge-changed`** says nothing against the change: it edits what
  measures or judges it, so a person reads its tables and decides. The
  warning counts the regressions main's judge found, and the automation never
  approves such a pull request.
- **`incomplete`** says nothing against it either: a slow runner, such as
  macOS x86_64's, left rows out. The check's title says how many are missing
  and whether the rows measured have a regression. It is still no verdict to
  merge on: the automation's gate (`routine_fire.py`'s `GATE_VERDICTS`: `pass`,
  `pass-partial`, `none`) does not include it, and `next_step.py` dispatches a
  full run.
- **The check** is posted with the workflow's token, so GitHub may list it
  under another workflow's run on the same commit, and failing to post it is
  only a warning. `autoloop/engine/review-fix/ci_failures.py` knows the failing step
  by its name (`VERDICT_STEPS`): rename the step there too.

### Tolerances

Finding no regression is not enough to pass: every row must show it is within
its tolerance, the largest slowdown the verdict accepts for that metric on
that platform (`tolerances.json`). Before, a run that could not tell a large
change from noise passed it: #167 changed only CI's NetBSD setup, yet showed
macOS x86_64 HSET throughput down 33.0%, inside that row's 44.9% band.

| Platform | Instructions | Server CPU s | Throughput | p50 latency | p99 latency | Bytes per key | Memory |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Linux x86_64 | 1% | 10% | 8% | 15% | 25% | 0.5% | 1% |
| Linux arm64 | 1% | 10% | 8% | 15% | 25% | 0.5% | 1% |
| macOS arm64 | n/a | 25% | 25% | 40% | n/a | n/a | 1.5% |
| macOS x86_64 | n/a | 25% | 25% | 40% | n/a | n/a | 1.5% |

- **No tolerance** (`n/a`): not measured there, or macOS p99 latency, whose
  shared runners' tails move too much to bound. Such a row is shown, and only
  a change that counts fails it.
- **The verdict's "Guarantee" lines** state the slowdowns each platform
  rules out, for each platform all of whose rows are within their tolerances
  apart from corroborated ones (step 6), whose metrics they leave out. They
  also leave out the metric of a claimed gain ("Targets") that the other
  machines measure slower by more than its tolerance.

How a row shows it:

1. Each round gives the head's change against the two base runs around it,
   `log(head / sqrt(base × base again))`, which cancels a drift of the runner
   within the round. A latency row's per-round values are each round's
   percentile, read from its distribution as the pooled one is.
2. The order statistics of those changes give a distribution-free 90%
   interval for their median (`median_interval`, interpolated as
   Hettmansperger and Sheather do between the pair that holds it at least
   that often and the next pair in).
   - A latency row's interval is widened to hold the change of its pooled
     percentile, the one the row reports, against each of the two base runs
     (`holding_the_change`). A stall in one round moves that percentile, but
     not the median round. It is then not a true 90% interval of the pooled
     percentile, only one that never leaves out the change seen.
   - Steps 3 and 5 read the widened interval's worse end, and the verdict shows
     both its ends. A regression (step 5) is read from the median round's
     interval alone: one stalled round of a base build would otherwise hide a
     slowdown in every head round. The verdict then also shows that interval's
     better end ("the median round at least … worse").
   - A latency row that lacks some rounds' distributions has no interval and
     stays unclear.
3. The row is within its tolerance when the interval's worse end is: a
   slowdown larger than the tolerance is then ruled out with 90% confidence.
4. A row that is not, and is no regression, is unclear. Its measure job
   measures that workload again at once, on the same runner with the same
   builds (the Confirm step: `judge_benchmark.py --suspects` names the
   workloads, for `benchmark_rounds.py --workloads`), and writes
   `PLATFORM--PART--confirm.json`.
5. The verdict judges the row on both measurements' rounds together, which
   doubles them and makes the median robust to one stray round: within its
   tolerance it is cleared ("Within its tolerance when measured again"); a
   change that counts, or the median round's whole interval beyond the
   tolerance (not widened, step 2), is a `regression`; otherwise it stays
   `unclear`, and `next_step.py` dispatches a full run.
6. A throughput or latency row still unclear on both measurements is
   **corroborated** instead ("Not shown within its tolerance, but its
   workload's server CPU is") when all three hold:
   - its workload's server CPU row on that platform is within its
     tolerance;
   - its metric's median slowdown across all that platform's rows is at
     most half its tolerance (`SHIFT_SHARE`);
   - its slowdown does not repeat: one of its two measurements, on its own,
     is slower by at most 3.5 times its tolerance (`REPEAT_LIMIT`).

   Those rows are timed at the client, where a shared runner's other work
   moves one row's tail far more than the server's CPU time, and seldom in
   both measurements. A slowdown the CPU does not show, such as a stall,
   stays `unclear` when it moves the metric's rows together or repeats in
   both measurements. A change that counts still fails the row.

   **Not caught:** a stall confined to one workload that slows its rows by
   at most 3.5 times their tolerance in one of the two measurements (87.5%
   for a p99 row).

   The evidence, from replays of saved runs:

   | Runs | Without step 6 | With it |
   | --- | --- | --- |
   | 13 of a commit against itself (2026-12-17) | 12 unclear | none unclear |
   | Planted stall (`stall-round-3-dense`) | unclear | unclear |
   | That stall in one workload only, of 20 | unclear in 19 workloads | in 15 of them |
   | `eval_judge.py` corpus, gains | 3 false alarms | none |
   | `eval_judge.py` corpus, slowdowns | 4 of 5 caught | the same 4 |

   - **The 13 runs:** `main` and `experiment/pin-cpus` against themselves,
     50076081183, 50076101531, 50076120066, 50076137956, 50076176287,
     50076193281, 50076212672, 50159006613, 50159015027, 50159024337,
     50159032777, 50159041467, and 50159049328.
   - **The metric's shift:** across 22 runs without a slowdown, each
     metric's median slowdown on each platform stayed within 4.4%. The
     stall's p99 moved +206% (x86_64) and +305% (arm64).
   - **One workload:** each of the 10 workloads' rows on each Linux platform
     from the stall, swapped into `no-change-2026-12-16-1` and `-2`, with the
     same result in both. 15 stay `unclear`, their p99 up 104% to 580% on
     both measurements together, 4.0 to 23.1 times their tolerance in the
     smaller of the two.
   - **The 5 it passes:** four p99 `SET` rows within the repeat limit, x86_64
     `AOF always, no pipeline` (+67%) and `AOF everysec, pipeline 16` (+32%),
     and arm64 `AOF always, pipeline 16` (+75%) and `AOF everysec, pipeline
     16` (+48%); and x86_64 `AOF always, pipeline 16`, whose p99 has no
     tolerance.
   - **The repeat limit:** in 27 runs without a slowdown (the 13, the
     corpus' 5 no-change runs and 3 gains, and runs 49499633177,
     49812388378, 49873496301, 49880424235, 49907667215, and 50973665844,
     of pull requests that left the server unchanged), the smaller of a
     corroborated row's two slowdowns reached 2.9 times its tolerance. On
     both together one reached 7.6 times, which no bound on both together
     could tell from the stall: arm64 p99 `AOF always, pipeline 16 / SET`,
     +364% and then -1% (49907667215).

7. A server CPU, throughput or latency row that would still fail the verdict
   is measured on **three other machines**, base and head alike, as the
   agents' evaluations run a task again that looks worse
   (`improve_evals.py`'s `AGAIN_ATTEMPTS`). Until here one runner decides,
   and one hiccup of it can: #298's first run called p99 `pipeline 16 / SET`
   a regression, +40%, for one round of five at 1.44 ms instead of 0.84, and
   the next run passed it.
   - A machine shows the slowdown when its own rounds have a change that
     counts, or one beyond the row's tolerance.
   - **Two of three show it:** a `regression`.
   - **Otherwise** the median round of all the machines decides: within its
     tolerance, the row is cleared; if not, it is `unclear`. macOS p99 has no
     tolerance, so there the row is cleared.
   - The first machine no longer counts. It only raised the doubt.
   - A machine without a result, or short of rounds, says nothing. Without
     two that agree the row is undecided, and the verdict `incomplete` unless
     something else fails it, such as a regression on another platform.
   - None are asked when a job is missing, when a row fails that no machine
     moves (instruction counts, memory), or when more than six workloads of
     one platform are in doubt: that is no hiccup.

   The evidence, from replays of 22 saved Linux and 9 macOS runs without a
   slowdown, other runs' machines standing in for the three:

   | Runs | One machine | With the others |
   | --- | --- | --- |
   | No slowdown, each platform by itself (744 draws) | 36 unclear, 12 regressions | all pass |
   | #298's first run | regression | pass |
   | One workload's metric slower by 1.5 times its tolerance (840) | 617 regressions, 206 unclear, 17 pass | 806 regressions, 14 unclear or incomplete, 20 pass |
   | By 2 times (840) | 674, 164, 2 | 835, 3, 2 |
   | By 3 times (840) | 776, 63, 1 | 839, 0, 1 |

These rows have their own tolerance, since the runner's disk syncs, threads,
or a key's TTL move them more than the rest of their metric:

- Linux, both platforms: `instructions/key-expiry` 2% (its run time includes
  TTL work, as its band does).
- Linux x86_64:
  - `cpu/AOF always, no pipeline` 15%
  - `cpu/AOF always, pipeline 16` 20%
  - `throughput/AOF always, no pipeline / SET` 20%
  - `throughput/AOF always, pipeline 16 / SET` 40%
  - `latency-p50/pipeline 16 / SET` 20%
  - `latency-p99/4 I/O threads, pipeline 16 / SET` 45%
  - `latency-p99/AOF always, pipeline 16 / SET` none: its tail went past
    +100% even on two measurements.
- Linux arm64:
  - `cpu/AOF always, pipeline 16` 20%
  - `cpu/AOF everysec, no pipeline` 15%
  - `cpu/collections, pipeline 16` 15%
- macOS x86_64: `memory/idle` (the idle-connection cases) 4%.

Where the tolerances come from:

- **The data:** runs whose head built the same server as their base, so every
  change in them is noise. Three runs of 2026-12-12 with main as both base and
  head (48946273541, 48946278612, 48946284133), and, for instruction counts
  and server CPU, the base against base again in the 39 runs of 2026-11-29 to
  12-05 (for memory and bytes per key, only the 7 after #147 fixed how they
  are read). Another run's rounds of the same row stood in for a second
  measurement.
- **The result:** a pull request that changes nothing has about 4 rows
  measured again, mostly macOS throughput and p50 and Linux x86_64 p99, and
  none stayed outside its tolerance on two measurements. Replayed with their
  own same-runner second measurements, the three runs had 2, 7, and 2 rows
  measured again, every one cleared, and no regression; the half-band rule
  this replaces found one in the third, a p99 row that moved +9.8% and then
  +13.9% with nothing changed.
- **Since the latency interval is widened** (step 2), the three runs have 3,
  7, and 2, and one of the third's, a p99 row, needs its workload's server
  CPU (step 6).
- **The interval** holds the median 89% to 90% of the time on simulated
  normal, heavy-tailed, and skewed noise for 5 to 20 rounds (the judge's tests
  check it); without the interpolation, five rounds' interval would be their
  whole range.
- **To change one:** three runs are few for throughput and latency (57 rows
  each per platform). Narrow a tolerance only on more runs that change
  nothing, and widen one that a pull request changing nothing fails.

### Targets

A pull request names what it claims to improve on one line of its body, and
needs the gain on every target:

```text
Benchmark-Targets: instructions/list-edits; bytes-per-key/36
Benchmark-Targets: instructions/small-mix; throughput/pipeline 16 / SET
```

| Target | Gain it needs | Where |
| --- | --- | --- |
| `instructions/<workload>` | 2% fewer | both Linux platforms |
| `bytes-per-key/<size>` | 1% fewer | both Linux platforms |
| `memory/<case>` | 1% less | all four platforms |
| `cpu/<workload>`, `throughput/` or `latency-p50/` or `latency-p99/<workload> / <command>` | 2% in its direction | both Linux platforms, the only ones whose bands can show it |

- Without the line, the verdict only looks for regressions.
- The judge reads every metric the jobs measure, on every platform that
  measures it (macOS's server instruction counts have no band yet, so none of
  their changes counts). Throughput is better when it grows, everything else
  when it shrinks.
- The judge's tests run in CI's Quality job:

  ```sh
  python3 -m unittest discover -s scripts/measure -p '*_test.py'
  ```

A server CPU, throughput or latency gain is decided on **three other
machines** of each Linux platform, base and head alike, whether the first one
shows it or not: a hiccup of one machine can feign a gain, and hide one.

- **Two of three show it:** the target is met. A machine shows it when its
  own rounds have a change that counts, of at least 2%.
- **Two of three do not:** the target is not met.
- **Its size** is the median of the three. The verdict names the first
  machine's beside theirs.
- A machine without a result, or short of rounds, says nothing. Without two
  that agree the gain is undecided, and the verdict `incomplete` unless
  something else fails it.
- Instruction counts and memory need no other machine, since none moves them.

Replayed on 22 saved Linux runs without a change, other runs' machines
standing in for the three (1,200 claims each, over the four metrics):

| Gain on every machine, in noise bands | One machine shows it | Two of three do | One does, and then two of three |
| --- | --- | --- | --- |
| None | 0 | 0 | 0 |
| 1.5 | 815 | 883 | 705 |
| 2 | 983 | 1,051 | 934 |
| 3 | 1,071 | 1,113 | 1,046 |

The last column was the rule at first: it asked the others only for a gain
that the first machine showed.

### Reading the tables

A change counts only when it is larger than both its own A/A change and its
platform's noise band (`noise_bands.json`; keep this table in step with it),
and the base's range does not overlap the head's. One run's A/A change does
not bound a row's noise: rows changed by 3.4% (macOS memory) and 11.5% (macOS
server CPU) while their own A/A changes stayed at 0.0% and 2.6%.

| Platform | Instructions | key-expiry | Server CPU s | Throughput | p50 latency | p99 latency | Bytes per key | Memory after loading | Idle connections |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Linux x86_64 | 0.43% | 1.25% | 13.4% | 42.9% | 42.9% | 132.1% | 0.11% | 2.3% | 0.3% |
| Linux arm64 | 0.36% | 0.94% | 7.0% | 15.5% | 15.5% | 13.2% | 0.05% | 1.4% | 0.3% |
| macOS arm64 | n/a | n/a | 37.3% | 62.8% | 62.8% | 77.3% | n/a | 7.7% | 2.6% |
| macOS x86_64 | n/a | n/a | 34.7% | 112.4% | 112.4% | 90.9% | n/a | 6.0% | 4.8% |

Where the bands come from:

- **Most columns:** the workflow's own pull request (#122) changed no built
  code, so in its first eight runs (November and December 2026) every change
  was noise, and the largest change or A/A change of each table gives its
  band. Linux idle connections use the two of those runs with huge pages off.
- **Linux bytes per key:** three later no-change runs of
  `measure_server_memory.sh`, once it waited for memory to settle with huge
  pages off (47159379159, 47159393599, 47159406598). Their largest change is
  one printed step, 0.1 byte per key.
- **Throughput and latency:** the columns give each platform's widest band,
  used only for a row with none of its own. Each request row (`pipeline 16 /
  SET`) has its own in `noise_bands.json`, since rows differ far more than
  other tools' do: on Linux x86_64, `4 I/O threads, no pipeline / GET` moved
  at most 2.4% between identical builds, and `AOF always, pipeline 16 / SET`,
  which waits for the disk to sync every write, 42.9%.
- **How a row's own band was set,** from the 78 runs up to 2026-12-05: its
  throughput band is the largest of its A/A changes in 69 of them and of its
  change in the 23 whose builds were identical; its p99 band the largest p99
  change in those 23; its p50 band starts at its throughput band, since with a
  fixed number of clients the median latency moves with throughput. No
  latency band is under 8%: `redis-benchmark` prints latency in steps of up to
  4%.
- **The latency bands predate pooling** ("Pooled latency"), so they are wider
  than they need to be until runs that pool are measured for them.
- **Server CPU:** Linux x86_64's band went from 9.6% to 13.4% after one of five
  no-change runs in December 2026 moved 13.3%.
- **Instructions:** in those five runs, with the paired seeds, no count moved
  more than 0.26% between identical builds (`key-expiry` at most 0.12%, which
  had moved up to 1.25% before the seeds were paired; `held-out` at most
  0.03%), so `held-out` takes the platform's instruction band.
- **Replayed** on the throughput rows of those 69 runs, the judge found no
  change that counts in the 23 identical-build runs, and confirmed 13 gains
  and one regression (macOS x86_64, `4 I/O threads, no pipeline / GET`,
  −23.9% in run 47296027006 of #161, whose verdict was `incomplete` anyway).
- **To widen a band:** when a run's A/A change goes past a band, widen it
  here and in `noise_bands.json`; the verdict names such a row on a "Widen the
  band" line. GitHub's macOS runners count no instructions, so macOS
  instruction counts have no band yet.

#### Pooled latency

A p99 from one `redis-benchmark` run rests on its slowest 1% of requests,
which one stall on a shared runner moves a lot: in #164's run of 2026-12-12,
Intel macOS's base gave a p99 between 1.6 and 3.5 ms from round to round for
one workload, with rounds at 6.7 and 7.7 ms. So:

- `compare_builds.py` reads `redis-benchmark`'s report rather than its `--csv`
  line. The report's two cumulative tables (requests at or below a series of
  percentiles, finer in the tail, and at or below each 0.1 ms step) give each
  test's latency distribution.
- `latency_distribution.py` takes the distribution as linear between those
  points (on a sample run, p99 1.630 ms where `redis-benchmark` printed 1.631),
  and pools a build's rounds, so its p50 and p99 count every request of every
  round.
- `benchmark_rounds.py --json` keeps each round's distribution on the latency
  rows (`distributions`), and the judge compares the pooled percentiles.
- Each round's own percentile, the range in the table, is read from its
  distribution the same way: `redis-benchmark` prints the top of the histogram
  bucket instead, which can lie above the pooled value.

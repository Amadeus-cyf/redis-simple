# Development

Tooling, style, and CI. `CLAUDE.md` holds the full conventions.

## Tooling

Project management files are checked in:

- `CMakePresets.json` for reproducible configure/build/test commands.
- `.clang-format` for Google-style formatting with clang-format 23.
- `.clang-tidy` for static-analysis defaults, including the `google-*` checks
  and Google naming rules (`kConstant` names for constants and `const`
  statics, `member_` suffixes for private members).
- `.editorconfig` for editor consistency.
- `.github/workflows/ci.yml` for CI on push and pull request.
- `.github/workflows/rerun.yml`, which reruns a `ci` or `benchmark` run whose
  only failures are jobs that no hosted runner took, or whose runner GitHub
  lost, up to three times (`scripts/rerun_unacquired_jobs.sh`; GitHub gives
  up on the first after about 15 minutes and on the second after about 45;
  the benchmark's Report job and the "Benchmark verdict" check it posts only
  judge the rest, so they do not count as failures of their own), reruns a
  first attempt's other failed jobs once to tell a flake (a job that ran out
  of time included, whose run ends "cancelled"), unless a failed step is one
  a rerun cannot change (GitHub never tells it that a benchmark the review
  loop started has ended: the loop repeats that one's jobs itself), and starts
  the auto-research routine for a failure that stays or for a pull request
  the automation drives that passed its gate (`autoloop/README.md`;
  only once the owner sets the `ROUTINE_FIRE_ENABLED` variable).
- `.github/workflows/routine-fire.yml`, which starts the same routine for a
  review, a comment, the `auto-loop` label, or a change from draft to ready
  for review on a pull request the automation drives, and, when main moves,
  for the first such pull request that now needs a merge (it conflicts with
  its base, its base branch's pull request merged, or main changed a
  definition that an improvement changes too), whose implementation
  agent merges its base; the others follow as each merge's CI run ends
  (`rerun.yml`).
- `.github/workflows/benchmark.yml` for performance and memory measurements
  on Linux and macOS.
- `CLAUDE.md` for AI coding-agent project guidance; `AGENTS.md` points to it
  for agents that look for that file.
- `.claude/skills/` for agent skills, such as `pre-pr-check`, which runs the
  checks a change needs before a pull request. `.agents/skills` links to the
  same folder for agents that look there.
- `.claude/agents/` for `auto-research` (new PRs), `auto-review` (independent
  reviews), `auto-fix` (repairs and follow-up), and `auto-design` with
  `auto-design-review` (the [designs](designs/README.md) of large Redis
  features). `autoloop/` holds the code they run: `engine/` for any repository and
  `redis/` for this one ([automation guide](../autoloop/README.md)).
  The [research guide](../autoloop/engine/auto-research/README.md), the
  [review and fix guide](../autoloop/engine/review-fix/README.md) and the
  [self-improve guide](../autoloop/engine/self-improve/README.md) cover
  each loop's decisions, tests and evaluation tasks.

The root `CMakeLists.txt` is target-based. Production, test, and benchmark
sources are discovered from scoped project directories with
`GLOB_RECURSE CONFIGURE_DEPENDS`, while test files and executable entry points
are excluded from library targets explicitly. Platform-specific event-loop
pollers are selected at configure time: `epoll` on Linux, and `kqueue` on
macOS and the BSDs (FreeBSD, OpenBSD, NetBSD, DragonFly BSD), as Redis'
`ae.c` chooses.

## C++ Style

The code follows Google C++ style with project-local conventions: owning factory
functions are named `Create()` and return `std::unique_ptr`, while concise
accessors such as `Type()`, `Encoding()`, and `TotalBytes()` are preferred over
Java-style `Get...` names.

As in Google style, headers use `#define` guards, includes are spelled from the
repository root, and the code does not use exceptions. Recoverable failures are
returned as values (`bool`, `std::optional`, status enums, or `nullptr`), while
programming errors are caught by `RS_CHECK` in `utils/check.h`, which aborts
and stays enabled in release builds. Objects with static storage duration are
trivially destructible or deliberately leaked.

Hot paths prefer `std::string_view` for read-only inputs and visitor-style
traversal when callers can encode or rebuild results directly. Vector-returning
helpers remain useful for convenience APIs and tests, but command handlers
should avoid materializing extra copies when they can stream replies in one
pass.

Command handlers borrow their argument views directly from the client query
buffer. Completed string replies are moved into the output queue, and the queue
reuses scatter/gather metadata across partial writes. `GET` of a value of at
least 16 KiB queues a reference to the stored value instead of a copy; the
reply keeps those bytes alive if the key is overwritten or deleted before the
reply is sent. Copied replies that overflow the 16 KiB main buffer fill
16 KiB chunks, and the queue keeps up to two sent chunks for the next
overflow until the idle sweep frees them.

## CI

CI runs for pull requests targeting `main` and for pushes to `main`. A new run
for the same pull request or branch cancels any older run still in progress,
avoiding duplicate branch-push runs and work on superseded commits.

The Quality job (clang-format, clang-tidy, the READMEs' length check, and
the unit tests of the benchmark judge and of the automation's scripts) runs
for every change. A
pull request whose paths nothing builds runs it alone:
`scripts/only_docs_changed.sh` counts Markdown, `LICENSE`, `.claude/`
(the agents and the skills) and `autoloop/` (the automation's code) as docs,
meaning nothing is built from them, and everything else as code: scripts,
workflows, CMake files, sources, tests, and submodules. Before adding a path
to it, check that no build, test, or CI job but Quality reads it.

GitHub Actions runs debug, release, and ASan/UBSan matrices on macOS and on
Ubuntu 26.04 x86_64 and arm64, so both event-loop pollers, and Linux on both
CPU architectures, are built and tested. macOS also runs Apple `leaks`;
Ubuntu runs LeakSanitizer on both architectures, and on x86_64
ThreadSanitizer, clang-format 23, clang-tidy 23, and bounded libFuzzer smoke
tests built with Clang 23. The last three come from the LLVM release
`scripts/install_llvm.sh` pins, cached between runs. A separate Ubuntu job
builds the latest stable Redis release (`scripts/build_latest_redis.sh`) and
compares supported behavior with it: replies, change counts and `WATCH`, and
AOF and RDB files in both directions.

macOS runs on Intel (`macos-26-intel`) by default since 2026-12-03, when
GitHub ran short of arm64 macOS runners: `macos-latest` jobs waited hours
for one, Intel jobs minutes. The repository variable `CI_MACOS`, in any
case, picks another: `arm64` (or `on`) for `macos-latest`, `off` for none
(`gh variable set CI_MACOS --body arm64`; `gh variable delete CI_MACOS` goes
back to Intel). The account runs at most five macOS jobs at once, and a
benchmark run asks for four of them (cpu and memory on each Mac), so a pull
request runs only the debug build and its tests on macOS, and a push to
`main` runs all three. The `changes` job picks these runners.

So a pull request's CI never builds the release or sanitizer preset on
macOS, whatever `CI_MACOS` says, and Linux and the BSDs do not catch what
only Apple's toolchain does: LTO with Apple's linker (which once dropped
mimalloc 3's `operator delete`; see `erukv_export_new_and_delete` in
`CMakeLists.txt`) or macOS's ASan. A pull request that changes Apple-specific
release or sanitizer behavior (LTO with Apple's linker, the `APPLE` branches
in `CMakeLists.txt`, the mimalloc pin) says so, and that change is checked
on a Mac or waits for `main`'s run. While `CI_MACOS` is `off`, nothing in CI
builds with Apple Clang and Apple's linker or runs Apple `leaks` (the `bsd`
job still tests the `kqueue` poller), so the same goes for every macOS-only
change.

GitHub has no BSD runners, so the `bsd` job builds the debug and release
presets and runs their unit and integration tests in a virtual machine on a
Linux runner, through `cross-platform-actions/action`: FreeBSD 15.1 and
OpenBSD 8.0 with their base clang, and NetBSD 11.1 (GCC 14 from pkgsrc) and
DragonFly BSD 6.4.2 (GCC 16 from dports), whose base GCC is older than the
project needs. Each takes the newest release the action offers.

NetBSD installs CMake and GCC 14 over HTTPS from the
[JAIST pkgsrc mirror](https://www.netbsd.org/mirrors/).
If installation fails, CI retries once on `cdn.NetBSD.org` with a fresh
package index. A failure on both mirrors fails the job.

Locally, the debug build and its tests are:

```sh
cmake --preset debug
cmake --build --preset debug
ctest --preset debug -L unit --output-on-failure
ctest --preset debug -L integration --output-on-failure
```

## Benchmarks

The benchmark workflow measures performance and memory on Linux x86_64,
Linux arm64, macOS arm64, and macOS x86_64 (while GitHub offers Intel macOS
runners). It runs for pull requests from the daily automation's `auto/`
branches, comparing the commit each branch was cut from with its head, and
by `workflow_dispatch` for any pull request or for `main` against the latest
Redis release; a dispatched run is named for what it measures. Shared
runners are noisy, so each job measures the base, the
head, and the base again in five alternating rounds (ten for macOS's
server CPU), and reports medians, ranges, and the base against itself
(A/A). Linux jobs count instructions with callgrind and
measure memory per key, macOS jobs count instructions where the runner
does; every platform measures server CPU, throughput, p50 and p99
latency, and memory after loading data, and the judge reads all of them.
The tables go to each job's summary and log, and one comment on the pull
request, updated in place, which shows the verdict and folds each job's
tables under one line. The measure jobs are named `Measure (PLATFORM,
PART)`. `scripts/measure/README.md` describes the
scripts and the workflow's inputs, and lists each platform's noise band: a
change counts only when it is larger than both its own A/A change and that
band, and the base's and head's ranges do not overlap. Every row must also
show it is within its platform's tolerance (`tolerances.json`), or its job
measures it again, and it fails when both measurements together do not show
it, unless its workload's server CPU corroborates a throughput or latency row
(`scripts/measure/README.md`, step 6). A speed or latency row fails only when
two of three other machines show the slowdown too (step 7), and a claimed
gain in one counts when two of them show it, whatever the first one says
("Targets").
`judge_benchmark.py` applies those rules. The workflow's
`report` job posts its verdict as a `Benchmark verdict` check on the head, and
fails only on a verdict against the change (`no-gain`, `regression`,
`unclear`, or `error`): an `incomplete` one, where a slow runner left rows
out, passes with a warning and a neutral check, and the automation's gate
still waits for a full run's verdict; so does a `judge-changed` one, which
edits what measures or judges it, and which a person judges. The
scripts that measure and judge come from `main`, not from the pull request. A
pull request whose paths nothing builds, by the rule CI skips its jobs by (see
"CI"), is not measured.

The benchmark workflow measures macOS arm64 whatever CI's `CI_MACOS` says
(see "CI"), so while GitHub is short of arm64 macOS runners an `auto/` pull
request's run, which the gate needs, still waits on that queue. For a pull
request outside the automation, whose run is only for its numbers, a
dispatch can measure Linux alone and skip it:

```sh
gh workflow run benchmark.yml -f pr=<number> -f platforms=linux
```

Its verdict is `pass-partial` at best, which does not let a pull request go
ahead. Never dispatch it for an `auto/` pull request, or while another
benchmark run for the same pull request is queued or running: a dispatch
shares that run's concurrency group (`benchmark-<number>`, with
`cancel-in-progress`) and cancels it.

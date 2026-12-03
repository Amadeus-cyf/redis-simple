# Auto-research automation

The auto-research routine's prompt and schedule, and the scripts it runs to
choose each run's step. The agents they start are defined in
`.claude/agents/`. Run the scripts from the repository root.

The auto-research automation is a cloud routine (a scheduled Claude Code
session) that does one step per run: it opens one `auto/` pull request, answers
what it needs, or reviews it, with the agents in `.claude/agents/`.

- **Schedule:** Sunday, Tuesday, and Thursday at 01:07 Asia/Tokyo, and again at
  06:07 and 14:07 the same days (`CRON_TZ=Asia/Tokyo 7 1,6,14 * * 0,2,4`). The
  later fires only retry a run that a usage limit or an error stopped: a fire
  the limit rejects costs nothing.
- **One run a day:** each run keeps today's entry in the Project's
  `claude/daily-automation-log.md`, with dates and times in Asia/Tokyo, read
  with `TZ=JST-9 date` whatever the sandbox's clock is (the prompt's step 0).
  It adds `started <time>` first. At its end it adds `finished <time>` and its
  result or, when it could not do its step (a usage limit or an error stopped
  its agent, or `next_step.py` failed), a last line `stopped <time>: <why>`.
  A later fire ends at once when the entry has a `finished` line, or when its
  last line is a start less than 4 hours old, whose run may still be going.
  Otherwise it retries: after a `stopped` line, or after a start 4 hours old
  or more, taken for a run a usage limit cut off before it could write
  anything. So an error that repeats is retried at most twice a day.
- **The 4 hours are an assumption:** no documented limit caps a run's length.
  A run still going at the next fire, 5 hours later at the soonest, is taken
  for a cut-off run, and a second run starts beside it. Nothing on GitHub
  shows an agent that is still building, so the prompt cannot rule that out;
  in the worst case both open an `auto/` pull request, which `next_step.py`
  reports in its reason while both are open.
- **Prompt:** `routine-prompt.md` is the routine's prompt. The routine keeps its
  own copy, and nothing compares the two, so change them together: edit the
  file in a pull request, then replace the routine's whole text with the merged
  file's. Keep the file in step with what it names: `next_step.py`'s actions
  and how it reports a failure, the agents in `.claude/agents/` with their
  model and effort, and the log lines above.

These scripts only read; they call GitHub's REST API through `gh api`, since
GraphQL is blocked in the cloud sandbox:

- `next_step.py [--upstream FILE] [--pr N]` prints the run's step as JSON:
  `upgrade`, `implement`, `fix`, `review`, `final-check`, or `none`, with the
  pull request and why. It counts review rounds from the review agent's tagged reviews, reads
  CI and the benchmark verdict (the `verdict` artifact) for the head, waits
  while either still runs, and keeps one `auto/` pull request open at a time. It
  checks the changed files itself for edits to the benchmark judge, since a pull
  request's benchmark run uses its own copy of the workflow.
  - A run counts as stuck 12 hours after its latest attempt started (a rerun
    starts the count again), and the step is then `fix`.
  - A round on the head that raised no points (its tag ends ` · no points`,
    its body lists no must-fix or should-fix point still open, and each of
    the review agent's must-fix and should-fix inline threads ends in its
    `verified in`, `accepted`, or `left for the owner` reply; a nit's
    thread holds nothing, and the final check lists it) leaves the
    implementation agent nothing to answer: the step is `none` while CI or
    the benchmark runs ("round k raised no points; waiting for CI on <sha7>
    before the final check"), then `final-check` on the same head. A gate
    that fails or has no verdict is still `fix`. An older round without the
    suffix counts when the paragraph after its tag says "no new point".
  - `--pr N` decides for that pull request, on any branch, instead of the
    oldest open `auto/` one: for checking a decision by hand. The gate is
    the same on every branch. `benchmark.yml` skips the `pull_request` run
    of a branch that is not `auto/`, which is no verdict, so a change that
    is not docs only reads `missing` (`fix`: dispatch the benchmark) until a
    dispatch from `main` measures it.
  - A dispatched benchmark run is waited for only when it was dispatched
    from `main` and its name says it is for this pull request
    (`benchmark.yml`'s `run-name`, "Benchmark pull request #N"), and it
    comes before the comment it will replace. A dispatch from another ref
    gets the same name but measures and judges with that ref's scripts, so
    it is not counted. The comment counts only when the run it names is one
    of this pull request's: the `pull_request` run on its head or a dispatch
    from `main` for it. When GitHub cannot say what that run is (any answer
    but "not found"), the step is not decided.
  - A `pass` or `no-gain` holds only for the targets it judged: when the
    body's `Benchmark-Targets` line names others, the step is `fix` (a new
    run).
    The reason names the rows an `incomplete` verdict lacks, and the judge's
    message when it failed.
  - A pull request closed without merging that names a dependency and its
    latest release marks that upgrade given up (`rejected_by`): it is named
    again only for a newer release.
  - JSON is always printed. When the step cannot be decided, the action is
    `none`, the reason starts `error:`, and the exit status is 1; the
    prompt's step 2 reads both, so the run stops and is retried. An
    `--upstream` file that cannot be read does not stop the decision
    (`upstream_error`), and the checks `check_upstream.py` could not make are
    listed (`unchecked`), since an upgrade there goes unseen: the prompt's
    step 4 logs both.
- `check_upstream.py [--json]` lists what is behind its latest release: the
  Redis release `CLAUDE.md` follows, CI's LLVM pin, the submodules, and the
  GitHub Actions. Its `--json` output is `next_step.py`'s `--upstream`, which
  skips an upgrade an open pull request already makes. It reminds the reader to
  check the Google style guide's C++ version, a web page.
- `hot_functions.py DIR --function NAME` shows each function's share of a
  workload's instructions, from the callgrind files
  `scripts/measure/profile_server.sh` keeps in `PROFILE_OUTPUT_DIR`, and whether
  a function's inclusive share can reach the judge's 2% gain. An idea whose
  function cannot is dropped before an agent spends anything on it (exit 1).
  On Linux aarch64 callgrind loses track of returns, so some inclusive costs
  exceed the whole run: the script says so, counts only self shares there,
  and exits 2 when that cannot tell; Linux x86_64 profiles have the inclusive
  shares.

`gh_rest.py` makes their `gh api` calls: it reads every page of a list, and
tries a request again when the failure may pass (GitHub's 5xx and 429
answers, a network error, no answer in two minutes), so one bad response
does not cost a run.

Their tests use recorded GitHub responses and callgrind files in
`testdata/`, and run in CI's Quality job:

```sh
python3 -m unittest discover -s .claude/automation -p '*_test.py'
```

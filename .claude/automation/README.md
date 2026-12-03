# Auto-research automation

The scripts the auto-research routine runs to choose each run's step. The
agents they start are defined in `.claude/agents/`. Run them from the
repository root.

The auto-research automation is a cloud routine that runs three times a week and
does one step per run: it opens one `auto/` pull request, answers what it
needs, or reviews it, with the agents in `.claude/agents/`. These scripts
only read; they call GitHub's REST API through `gh api`, since GraphQL is
blocked in the cloud sandbox:

- `next_step.py [--upstream FILE]` prints the run's step as JSON: `upgrade`,
  `implement`, `fix`, `review`, `final-check`, or `none`, with the pull request
  and why. It counts review rounds from the review agent's tagged reviews, reads
  CI and the benchmark verdict (the `verdict` artifact) for the head, waits
  while either still runs, and keeps one `auto/` pull request open at a time. It
  checks the changed files itself for edits to the benchmark judge, since a pull
  request's benchmark run uses its own copy of the workflow.
  - A run counts as stuck 12 hours after its latest attempt started (a rerun
    starts the count again), and the step is then `fix`.
  - A dispatched benchmark run is waited for only when its name says it is
    for this pull request (`benchmark.yml`'s `run-name`, "Benchmark pull
    request #N"), and it comes before the comment it will replace. The
    comment counts only when the run it names is one of this pull request's.
  - A `pass` holds only for the targets it judged: when the body's
    `Benchmark-Targets` line names others, the step is `fix` (a new run).
    The reason names the rows an `incomplete` verdict lacks, and the judge's
    message when it failed.
  - A pull request closed without merging that names a dependency and its
    latest release marks that upgrade given up (`rejected_by`): it is named
    again only for a newer release.
  - JSON is always printed. When the step cannot be decided, the action is
    `none`, the reason starts `error:`, and the exit status is 1. An
    `--upstream` file that cannot be read does not stop the decision
    (`upstream_error`), and the checks `check_upstream.py` could not make are
    listed (`unchecked`), since an upgrade there goes unseen.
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

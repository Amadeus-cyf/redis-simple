# Auto-research automation

The scripts the auto-research routine runs to choose each run's step. The
agents they start are defined in `.claude/agents/`. Run them from the
repository root.

The auto-research automation is a cloud routine (a scheduled Claude Code
session) that does one step per run: it opens one `auto/` pull request, answers
what it needs, or reviews it, with the agents in `.claude/agents/`.

- **Schedule:** Sunday, Tuesday, and Thursday at 01:07 Asia/Tokyo, and again at
  06:07 and 14:07 the same days (`CRON_TZ=Asia/Tokyo 7 1,6,14 * * 0,2,4`). The
  later fires only retry a run a usage limit stopped: a fire the limit rejects
  costs nothing. Each run first writes `started <time>` as today's entry in the
  Project's `claude/daily-automation-log.md` and completes the entry when it
  ends; a later fire stops at once when today's entry is complete, or when its
  run started less than 4 hours ago and may still be going.
- **Prompt:** `routine-prompt.md` is the routine's prompt. The routine keeps its
  own copy, so change both together: edit the file in a pull request, then put
  the same text into the routine.

These scripts only read; they call GitHub's REST API through `gh api`, since
GraphQL is blocked in the cloud sandbox:

- `next_step.py [--upstream FILE]` prints the run's step as JSON: `upgrade`,
  `implement`, `fix`, `review`, `final-check`, or `none`, with the pull request
  and why. It counts review rounds from the review agent's tagged reviews, reads
  CI and the benchmark verdict (the `verdict` artifact) for the head, waits
  while either still runs, and keeps one `auto/` pull request open at a time. It
  checks the changed files itself for edits to the benchmark judge, since a pull
  request's benchmark run uses its own copy of the workflow.
- `check_upstream.py [--json]` lists what is behind its latest release: the
  Redis release `CLAUDE.md` follows, CI's LLVM pin, the submodules, and the
  GitHub Actions. Its `--json` output is `next_step.py`'s `--upstream`, which
  skips an upgrade an open pull request already makes. It reminds the reader to
  check the Google style guide's C++ version, a web page.
- `hot_functions.py DIR --function NAME` shows each function's share of a
  workload's instructions, from the callgrind files
  `scripts/measure/profile_server.sh` keeps in `PROFILE_OUTPUT_DIR`, and whether
  a function's inclusive share can reach the judge's 2% gain. An idea whose
  function cannot is dropped before an agent spends anything on it.

Their tests use recorded GitHub responses and a callgrind file in
`testdata/`, and run in CI's Quality job:

```sh
python3 -m unittest discover -s .claude/automation -p '*_test.py'
```

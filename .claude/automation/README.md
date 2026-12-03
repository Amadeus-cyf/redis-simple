# Auto-research automation

The auto-research routine's prompt and schedule, and the scripts it runs to
choose each run's step. The agents they start are defined in
`.claude/agents/`. Run the scripts from the repository root. A pull request
that changes only `.claude/` and Markdown runs CI's Quality job alone
(`scripts/only_docs_changed.sh`), so the scripts' unit tests, below, are all
that checks it.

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

- `next_step.py [--upstream FILE]` prints the run's step as JSON: `upgrade`,
  `implement`, `fix`, `review`, `final-check`, or `none`, with the pull request
  and why. It counts review rounds from the review agent's tagged reviews, reads
  CI and the benchmark verdict (the `verdict` artifact) for the head, waits
  while either still runs, and keeps one `auto/` pull request open at a time. It
  checks the changed files itself for edits to the benchmark judge, since a pull
  request's benchmark run uses its own copy of the workflow. When it cannot
  read GitHub it prints `none` with a `reason` that starts with `error:` and
  exits 1; the prompt's step 2 reads both, so the run stops and is retried.
- `check_upstream.py [--json]` lists what is behind its latest release: the
  Redis release `CLAUDE.md` follows, CI's LLVM pin, the submodules, and the
  GitHub Actions. Its `--json` output is `next_step.py`'s `--upstream`, which
  skips an upgrade an open pull request already makes. It reminds the reader to
  check the Google style guide's C++ version, a web page. A cloud run's `gh`
  reaches only this repository, so when the API refuses another, it reads the
  releases as git tags (`git ls-remote`) and compares a submodule with its
  release by commit date. Git cannot tell a release from a tag, so every tag
  without a suffix counts (one upstream never published, a draft's, a
  prerelease's), and each item read that way says in its detail that the
  tag may have no published release yet. Each item names its `repository`,
  which the implementation agent's upgrade step uses to confirm the release
  is out. A git command or `build_latest_redis.sh` that has not answered in
  two minutes counts as failed, and whatever stops one item's check (a
  command, a response the script cannot read) goes in that item's `error`:
  the others are still checked.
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

`review_loop.py <n> [--dry-run]` is the one script that writes. It keeps one
`🔍 **Review loop**` comment on pull request `<n>`, as the review agent runs it
after each round (and after editing one in place) and the implementation agent
after each answer:

- a table with a row for each round, final check and LGTM (its head, its
  verdict, its points by severity, the points it verified, and a link to the
  review), and between them a fix row: the commits pushed and which points,
  numbered `k.i` (inline points first, then those only the review's body
  lists, under a severity heading that may say more, like `**Nits, left for
  the owner**`, or as items like `- **Nit, in the body:** ...`), the
  implementation agent fixed or declined. Inline points are verified in
  their threads; a point only a body lists, in a later review's body, under
  `**Round <k>, checked**` or `**Final check, checked**` (the forms
  `auto-review.md` gives), each item naming it by severity
  (`- Nit 2: verified`) or label (`- 2.3: verified`, `- **Final.1**:
  verified`). A label that names an inline point is ignored: its thread
  checks it;
- a `Now:` line saying what the loop waits for, such as the answer to a round,
  the next round, the owner, or the merge, then the points the review agent
  has checked so far for its next review. It follows the reviews and answers
  only: CI, the benchmark, and a conflict, which `next_step.py` checks first,
  are not in it.

It reads the tags `next_step.py` reads, and creates the comment (found by its
`<!-- auto-research:review-loop -->` marker) once; later runs edit it only
when the table changed. A review edited in place to another verdict, such as
a not-ready final check edited to the LGTM, keeps its earlier row, whose
review link says `since edited`: GitHub's REST API keeps neither the
earlier body nor the edit's time, so the comment's hidden
`<!-- auto-research:review-loop-versions ... -->` line keeps what each
tagged review said. The new verdict's row starts at the first run that sees
it, but never after the next tagged review and never before the row it
follows, and that start is kept. An edit that keeps the verdict (the tag but
for its head and its `of N`, so a corrected head or `of 3` made `of 4`)
updates its row in place. A review edited before any run saw it keeps no
earlier row. Two more limits:

- Every checkout that runs the table needs this version. A run of an older
  `review_loop.py` (a worktree still on an older main) rewrites the comment
  without the hidden line, and the next run starts again from nothing, so
  the reviews edited before then lose their earlier rows.
- An edit of the comment has no compare-and-swap: when two runs overlap,
  the last write wins. Both write the same table unless a review was edited
  between their reads, so at most that edit's earlier version is lost.

`next_step.py` never reads the comment. The comment starts with 🔍, so it
never counts as an owner's comment to answer. A pull request with no tagged
review gets no comment, `--dry-run` prints the table and writes nothing, and
a failure prints one `error:` line and exits 1, blocking nothing. Its tests
use responses recorded from #136, #141, #142 and #144 (only the fields it
reads; a bot's body cut to its first line), #141's final check edited to the
LGTM among them, and check that it reads every tag line in `auto-review.md`
as `next_step.py` does, and the forms of a body's checks as `auto-review.md`
gives them.

`review_body.py` is the one reading of how a review body lists its points
and checks an earlier review's. `review_loop.py` reads bodies with it, and
`next_step.py` imports it rather than keep a copy: a test fails when
`next_step.py` holds a copy that differs.

The review agent posts from the owner's account, so GitHub shows its reviews
as comments, never approvals, and the table marks an LGTM instead: its row's
verdict is `✅ **LGTM**`, and once the LGTM comment names the head `Now:`
reads `✅ **LGTM** at <sha7>, ready to merge`, or on a draft `✅ **LGTM** at
<sha7>, ready to merge once the owner marks it ready (draft)`. On an `auto/`
branch the review agent opens the draft itself (the LGTM's last step), so
there `Now:` reads `LGTM on <sha7>: waiting for the review agent to change
it from draft` until it does.
The LGTM review and LGTM comment end with the line
`**Conclusion: ✅ LGTM, ready to merge**`, and a not-ready final check with
`**Conclusion: not ready**: <why>`. Only first lines are tags: neither script
reads the conclusion lines.

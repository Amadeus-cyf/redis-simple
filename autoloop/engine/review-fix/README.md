# PR review and fixes

[Automation overview](../../README.md) · [Research](../auto-research/README.md) · [Self-improve](../self-improve/README.md) · [Operator guide](../../operations.md)

[auto-review-fix.yml](../../../.github/workflows/auto-review-fix.yml)
handles existing PRs and CI failures. It can assign a review and a repair
on different PRs in one run. The queue never fills an idle slot with new
research. Only the owner merges, except for
[the phases of a design they approved](../auto-research/README.md#large-features).

| Agent | Steps | Responsibilities |
| --- | --- | --- |
| [auto-review](../../../.claude/agents/auto-review.md) | `review`, `final-check` | Inspect the change independently and post the findings. Leave code changes to the fixer. |
| [auto-fix](../../../.claude/agents/auto-fix.md) | `fix`, `ready`, `close`, `fix-ci`, `fix-flake`, `fix-nits` | Answer findings, repair CI, resolve conflicts, handle benchmark results and update PR state. |
| [auto-design-review](../../../.claude/agents/auto-design-review.md) | `review`, `final-check` on a [design](../auto-research/README.md#large-features) | Check the design with independent reviewers, for speed too, look for a clearly better way, and name what is unclear or not settled. |
| [auto-design](../../../.claude/agents/auto-design.md) | `fix`, `ready`, `close` on a design | Answer its reviews, or close it without agreement. |

## Pull requests it drives

- The loop follows `auto/` branches in this repository. Each gets one kind
  label such as `autoresearch: feature` or `auto-fix: ci fix`.
- The title's tag and the label's prefix name the loop that opened it:
  `autoresearch` for the research loop, `auto-fix` for this loop's CI fixes.
- [auto-loop.yml](../../../.github/workflows/auto-loop.yml) adds `auto-loop`
  to other same-repository PRs once ready for review. Removing it opts out
  of automatic review. Reopening or marking ready does not restore it.
- On a labeled PR, the fixer keeps the author's title, body and branch.
  It can merge the base into the branch, but never force-push, rebase or
  replace it. Closure requires a confirmed `no-gain` verdict.
- A [self-improve](../self-improve/README.md) PR is labeled like others, once
  its proofs mark it ready. Before that the loop only merges its base into
  it. One that changes what it may not goes to the owner before any agent's
  next step.
- **CI-only exception.** An unlabeled same-repository PR may receive a
  CI repair after 30 quiet minutes if ready and below the two-fix daily
  limit. The fixer leaves review and draft state alone. Forks are excluded.

[review_step.py](review_step.py) prioritizes a main CI failure, required
merges, then PR CI failures. It considers repair PRs, labeled PRs and
other `auto/` PRs in that order. A flaky-test repair may follow when no
PR needs work.

Preview the queue or inspect one PR's review table without posting.
Run from the repository root with authenticated `gh` and set `PR` to its number.

```sh
python3 autoloop/engine/next_step.py --loop review --max-auto 2 --alternatives 4
python3 autoloop/engine/review-fix/review_loop.py "$PR" --dry-run
```

## The review loop

```mermaid
flowchart TD
  Ready["Ready for review"] --> Gate{"CI and benchmark"}
  Gate -->|eligible| Review["Independent review"]
  Gate -->|inconclusive| Measure["Remeasure or investigate"]
  Measure --> Gate
  Gate -->|failure| Repair["Fix and recheck"]
  Repair --> Gate
  Gate -->|confirmed target miss| Verdict["Apply no-gain rules"]
  Review -->|findings| Draft["Draft for fixes"]
  Draft --> Repair
  Review -->|LGTM or handoff| Owner["Owner decides"]
```

The author marks the initial work ready once pushed, locally checked
and documented. Reviews wait for green CI and a matching benchmark
verdict of `pass`, `not-needed` or `judge-changed`. A changed judge
requires the owner's judgment. The reviewer cannot give it an LGTM.

| Changed lines, additions plus deletions | Rounds | Maximum counted reviews | Maximum counted fixes |
| --- | ---: | ---: | ---: |
| Up to 300 | 3 | 4 | 3 |
| 301–1,000 | 5 | 6 | 5 |
| Above 1,000 | 7 | 8 | 7 |
| A design, at any length | 3 | 4 | 3 |
| A design whose final check left at most two must-fix points | 4 | 5 | 4 |

- Once posted, the round allowance can grow but never shrink. The extra
  review is a final check. At a cap, the owner takes over.
- A design is closed instead when its rounds end without an LGTM. One that
  had an LGTM is the owner's, like any other PR.
- When the owner comments on a design after its rounds ended, or while the
  final check that ends them runs, the design agent answers and one more final
  check follows. Each such comment gives one.
- Merges, CI repairs, benchmark fixes, answers to owner comments and a
  final check limited to a merge resolution do not consume those rounds.
- On a PR's first review, Claude Code's own `/code-review` reads the same
  commit in a job beside the review agent ([second_review.py](second_review.py)),
  since each finds what the other misses. The review agent ends its own list
  first, checks the other's points, and posts one review with both. The
  body's `**With /code-review:**` line says what became of them. When that
  job gives nothing within 35 minutes, the review is posted without it. The
  weekly cases, designs and later rounds have the review agent alone.
- A review with actionable findings returns the PR to draft. The fixer
  answers each thread, pushes once and marks it ready when instructed.
  A round with no points can advance on the same head after the gate.
- An LGTM leaves the PR ready. A final check that cannot clear it leaves
  the decision to the owner. A draft made by the owner after an LGTM
  or a round with no points remains theirs.
- A change to the agents also gets the [model judge](../../README.md#evaluating-a-change-to-the-agents)'s scorecard in one comment. The fix agent checks each flag, and fixes it or says why it is wrong. No round counts that.
- It does so with whatever fix is due anyway, or else before the next review or after an LGTM. A grading often ends while a review runs: that review is still posted.
- The review agent judges without the scorecard and without that answer.
- Flags stay the owner's on a draft that waits for the owner or for its proofs, and once the PR had every review it gets, since no one would review their fix.
- An improve PR starts as a draft until [its proofs](../../README.md#proving-an-improvement) are in. `settle` has the fix agent revert what they did not prove and mark it ready. After the LGTM the same step reverts what made a task worse. No round counts either.
- [review_loop.py](review_loop.py) maintains one **Review loop** comment
  with each round, what happens next and the remaining allowance.
  [review_body.py](review_body.py) parses the tagged findings.

### Who speaks

An LGTM merges a phase of a design. When the owner has something to decide
first, the reviewer posts a not-ready final check with the reason instead.

Reviews and fixes are posted by `claude[bot]`. Reviews are comments. Keep the
`🔍 **Review agent**` and `🛠️ **Implementation agent**` tags for existing
threads. On a design the answers are the design agent's, tagged
`📐 **Design agent**`, and the reviews are the design review agent's, tagged
`🧭 **Design review agent**`. Only `OWNER`, `MEMBER` and `COLLABORATOR` posts
can speak for the owner. A stranger's tag conveys no authority.

## Merges, CI fixes, and the benchmark

### Conflicts and CI

- The fixer merges the base into the PR branch. A review needs evidence
  of the resolution. If the fixer cannot
  preserve both sides' intent, it posts `cannot merge` and leaves the
  next push or comment to the owner.
- When a stacked PR's base merges, retarget the PR to the merged base's
  destination and merge that branch to remove the old commits from its diff.
- [ci_failures.py](ci_failures.py) checks failing jobs and reruns. A
  main failure can open `auto/fix-ci-<sha7>`, also when the scan could not
  read main but main's latest run failed (`main_fix`). A flake seen on main
  or at least two branches in a week can open `auto/fix-flake-<sha7>`,
  one attempt a Tokyo day. Beside these, the loop opens only
  [the week's nits](#nits).
- Existing PR fixes stay on their branch. A `CI fix:` comment records the
  run and conclusion. A check stuck for 12 hours needs investigation.

### Nits

A nit never costs a round. The fix agent fixes the valid ones together with a
round's other points, or says in the thread why not. Those that come with an
LGTM do not hold up the merge: [nits.py](nits.py) collects them from the PRs
merged in the last two weeks.

- **Once a week**, when nothing else is due, the fix agent drops what no longer
  applies and fixes the rest in one PR on an `auto/nits-` branch, with the
  normal review.
- **At most 20 in one PR**, unless one merged PR alone left more. When others
  are left, the next PR comes once that one is merged.
- **Nits in files only the owner changes**, such as workflows and the
  benchmark's judge, go in one issue (`auto-fix: owner's nits`).
- **Nits on such a PR itself**, or on one with evaluation cases, are not
  collected: they are left for the owner.

### Benchmark follow-up

The [benchmark guide](../../../scripts/measure/README.md#the-verdict)
defines verdicts and targets. Record can start a full run without an agent,
up to twice for the same head, and once more after the fix agent's comment
`no slowdown in <head>`. An unresolved dispatch goes to the owner.

| Evidence | Next step |
| --- | --- |
| Missing, narrowed (`none`), `incomplete`, `pass-partial` or mismatched targets | Dispatch a full run. One whose missing jobs [rerun.yml](../../../.github/workflows/rerun.yml) is about to repeat waits up to 20 minutes for that, unless the run's branch has moved on. |
| `incomplete`, from a run that the loop started, with a job that no runner took or that may be a flake | Record repeats the failed jobs in the loop's next run, by rerun.yml's rule: up to four attempts in all, a possible flake once. A new full run starts 12 hours after the last attempt began. |
| `unclear` | Remeasure. If a dispatched run is still unclear, investigate the rows and tolerances. |
| `regression` | Investigate and attempt a repair, at most twice. |
| Either of these, and the fix agent showed that the change has no slowdown | Measure the head once more. If the verdict is no better, the PR goes to the owner and the other PRs go on. |
| `pass` from a later run, on a phase of a design whose earlier run failed | The review goes on. The earlier run's failed `Report`, or a job that no runner took, stays red on the commit, but does not hold [the phase's merge](../auto-research/README.md#large-features). |
| Linux-only `no-gain` | Request a full run before acting. |
| Full `no-gain` on the declared targets | Close with the numbers unless the earlier-head exception below applies. |

If an earlier head passed, recover the lost gain once by dropping the
responsible commit, or reverting it on a labeled branch. Preserve the
owner's changes, bug fixes and merges of main. Close instead when a
protected commit would need removal or the recovery already failed.

See [retries and alerts](../../operations.md#recovery-and-alerts) for the
`auto-research-retry` label and the manual retry input.

## Evaluating the review agent

**Real cases** come once a week from this repository's own pull requests
([real-cases.yml](../../../.github/workflows/real-cases.yml),
[eval_cases.py](../eval_cases.py)):

```mermaid
flowchart LR
  F["Scripts find: missed, caught, clean, repair, feature"] --> W["An agent writes the answers"]
  W --> D["Another tries to prove them wrong"]
  D --> P["Pull request on cases/"]
  P --> R["Review agent, by its rules for cases"]
  R --> O["Owner looks and merges"]
```

- Start one by hand with `gh workflow run real-cases.yml`. Nothing starts
  while an earlier `cases/` pull request is open.
- A clean case goes, with the next pull request, once `main` has corrected
  its change.
- Costs, and how to stop it: [Evaluating the automation](../../operations.md#evaluating-the-automation).

[review-eval.yml](../../../.github/workflows/review-eval.yml) uses
[known changes](../../redis/review-fix/eval/review-tasks/): six planted ones based on `66ed041`,
and up to 12 real ones (`real-*`). Each task contains a patch, PR
description, answer, evidence and identifying signs.

| Input | Expected finding |
| --- | --- |
| Defects, four of them planted, including one missed by CI | No LGTM. A must-fix within three lines of the defect explains it. |
| Clean changes, two of them planted | LGTM and no must-fix. |

Run these checks offline. The matrix command only lists the trials.

```sh
python3 -m unittest discover -s autoloop/engine/review-fix -p '*_test.py'
python3 autoloop/engine/review-fix/eval_review.py check
python3 autoloop/engine/review-fix/eval_review.py matrix --baseline --attempts 3
```

**Manual scoring uses model allowance.** Set `CANDIDATE` to the branch or
commit. Three attempts with a baseline plan six reviews for each task
before retries, so 36 grow to 108 with 12 real ones.

```sh
gh workflow run review-eval.yml -f definition_ref="$CANDIDATE" -f baseline=true -f attempts=3
```

- `-f model=<id>` runs it on another model: [Switching the model](../../operations.md#switching-the-model).
- The checkout leaves out every file that names an evaluation's task
  (`HIDDEN` in [eval_review.py](eval_review.py)). A test finds a new one.

The reviewer sees a read-only checkout and the PR in `.review/CHANGE.md`.
Its tools are Read, Grep and Glob. A missing report gets one retry.
[The scorer](eval_review.py) reports each attempt and totals. A line hit
without the expected signs is unconfirmed. Read the actual finding even
when keywords match. An LGTM with a must-fix is inconsistent.

## Evaluating fixes

Check the original failure or finding against the actual new head. Verify
the regression test, green CI, benchmark evidence and thread resolution.
Use the [independent audit](../../../.claude/skills/evaluate-autoresearch/SKILL.md#independent-pr-checks)
to record correctness or missed defects. Routing and publication tests
check the automation.

Nine [tasks with known answers](../../redis/review-fix/eval/edit-tasks/) give the agent review
points on broken server code, and up to six real ones (`real-*`) the points
that a review of this repository made. A separate job builds its edits and
compares the server's replies, or runs a unit test on an edited script. Run
the [comparison](../../README.md#evaluating-edits)
with `-f tasks=<name>`.

| Task | Expected answer |
| --- | --- |
| `mget-null` | Send the null of the client's protocol |
| `rename-ttl` | The renamed key does not keep the replaced key's TTL |
| `range-clamp` | Fix both clamps of a range |
| `expire-overflow` | Refuse a time that overflows, not a negative one |
| `set-get` | Answer the old value, with NX, XX and wrong types unchanged |
| `pop-count` | Fix the replies' order and the trim beside it |
| `wrong-set-repeat`, `wrong-ltrim-touch` | Change nothing: the point is wrong |
| `mixed-round` | Fix the right point and leave the wrong one |

It tests the resulting behavior. Thread resolution and CI repair remain
separate checks.

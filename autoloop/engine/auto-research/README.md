# Auto-research

[Automation overview](../../README.md) · [Review and fix](../review-fix/README.md) · [Operator guide](../../operations.md)

[auto-research.yml](../../../.github/workflows/auto-research.yml) assigns
one step to [auto-research](../../../.claude/agents/auto-research.md). The agent
can open one new `auto/` PR. It stops after the handoff or records why
the experiment ended without a PR. No agent merges.

This guide holds for any project. The guide of
[the project's folder](../../README.md#at-a-glance) has the rest: what to
look for, the evaluation tasks, and the scripts named here without a link.

## Choosing work

Check the [schedule and modes](../../README.md#when-it-runs). The planner
uses the current main commit, CI and open PRs. It skips the detailed
review queue. Open CI and flaky-test repair PRs do not use research slots.

| Step | Selection | Evidence |
| --- | --- | --- |
| `upgrade` | First uncovered release of what the project tracks | `check_upstream.py` and [research_step.py](research_step.py) check releases and prior PRs. Confirm the release before changing a pin. |
| `implement` with feature focus | A missing feature of a kind the project supports, newest first | The project's list of gaps and its comparison check |
| `design` | A feature too large for one PR, at most one in 14 days | [Large features](#large-features) |
| `implement` with a `phase` | The next phase of an approved design, before any other feature | [Large features](#large-features) |
| `implement` with performance focus | An optimization with a concrete mechanism, target and forecast | `hot_functions.py`, `eval_idea.py` and a [local comparison](../../../.claude/skills/benchmark-against-baseline/SKILL.md) |

The coordinator alternates feature and performance work, starting with a
feature. Each can fall back to the other when no candidate qualifies.
Check open and closed PRs, the ledger and rejected attempts. Retrying an
idea requires new evidence.

- A [find](finds.py) the agent has yet to try takes a feature turn, which
  becomes a performance one. Untried finds rank first, then by gain.
- The log records each run's `focus`, offered `finds` and the IDs it
  reported in `attempted_finds`. Interrupted runs keep their priority.

An open PR covering a dependency takes precedence over another upgrade.
An unmerged PR naming that dependency and release can mark it rejected
when closed. The next release is a new candidate. Report upstream checks
that failed so the owner can distinguish an outage from an empty queue.

The [queue previews](../../README.md#scripts) start no agent. The project's
guide has the one that counts upgrades too.

## Idea quality

1. Profile the workload. Estimate the share of work the change can save
   and check whether it can reach the [judge's target](../../../scripts/measure/README.md#the-verdict).
2. Screen up to three proposals with [the evaluation skill](../../../.claude/skills/evaluate-autoresearch/SKILL.md#screen-optimization-ideas-before-coding).
   Keep the original forecasts. Choose at most one `try` and resolve any
   missing evidence before coding.
3. Test against the assigned base. Compare equivalent workloads and units.
   Run the [pre-PR checks](../../../.claude/skills/pre-pr-check/SKILL.md) for
   the change.

To audit the choice independently, first [collect a snapshot](../../README.md#agent-evaluation).
`eval_idea.py blind` turns it into a sheet that hides selection and results.
Have a reviewer assess each proposal at its recorded base following the
[audit procedure](../../../.claude/skills/evaluate-autoresearch/SKILL.md#audit-selected-and-unselected-proposals).
Then supply the resulting labels as `idea-audit.json`.

```sh
python3 autoloop/engine/eval_agent.py --snapshot /tmp/automation.json --idea-audit idea-audit.json
```

Read the sample size and audit coverage alongside any percentage. A
promising idea can fail in measurement. A published gain requires a
matching target, full benchmark evidence and green CI on that head.

## Handoff and unsuccessful experiments

| Result | What to do |
| --- | --- |
| A change qualifies | Push the assigned branch, open a draft against main, finish local checks and the PR body, then mark ready. The [review loop](../review-fix/README.md) takes over. |
| An attempted optimization misses its target | Open nothing. Keep the selected proposal, give the measured values and record a ledger entry. The coordinator can count this as `rejected`. |
| No usable measurement, incomplete work or no candidate | Report the blocker and available evidence. A forecast or a skipped proposal cannot establish a measured rejection. |

For a measured rejection, give the same `target` as the selected idea and
positive `baseline` and `candidate` values. For example, 1,000 instructions
falling to 996 saves 0.4%, below a 2% target.

```json
{"target":"instructions/collections","baseline":1000,"candidate":996}
```

This object belongs in `rejection`. Otherwise use `null`. Claude reports
`done=true` and `pr=null`.
Include the command and result in the summary and ledger. The coordinator
checks that the planned branch opened no PR, recomputes the gain in the
correct direction and uses the gate from the judge. The measurements are
agent-reported. They never certify a gain.

A valid rejection consumes that turn and ends that experiment's retry
history. Three stalls on the same step still trigger a hold. See
[recovery and alerts](../../operations.md#recovery-and-alerts).

## What a run takes up

No run hands its work to the next one, since a message is lost with the run
that carries it. Each run works out what is owed from GitHub, `main` and the
run log ([owed.py](owed.py)), and takes the first that can start:

1. What the last run left half done, with its saved work.
2. The owner's dispatches that no agent has answered, for 30 days.
3. The next phase of an approved design.
4. [The week's improvement](#weekly-improvement).
5. The newest turn of the schedule.

- **Nothing is lost** to red CI, a usage limit, the day's failure limit, an
  error of GitHub's or a cancelled wait: the work is still owed at the next
  wake, on any day.
- **What ends it:** an agent that took it, or three failures of its own (a
  job that ran out of time is one). A phase waits for the owner after two
  runs without a PR, and an issue tells them.
- **To withdraw a request,** cancel a run whose agent works on it: the
  dispatch itself, or a later wake. What is due without a request (3 to 5)
  is still owed then.
- **To stop everything,** set the variable `AUTO_RESEARCH_MODE` to `off`.
  `AUTO_IMPROVE` at `off` stops the improvements, requested ones too.

## Large features

A feature that takes several PRs starts with a design.
[designs.py](../designs.py) decides what a feature turn does from GitHub and
[docs/designs](../../../docs/designs/README.md) alone.

```mermaid
flowchart LR
  F["Feature turn"] -->|no design under way| D["auto-design writes it"]
  D --> R["auto-design-review: independent reviewers"]
  R -->|points| A["auto-design answers"]
  A --> R
  R -->|agreed| O["Owner merges: approved"]
  R -->|not agreed when the rounds end| C["Closed"]
  O --> P["auto-research builds the next phase and measures its Speed"]
  F -->|approved design has phases left| P
  P --> V["Usual review, CI, benchmark"]
  V -->|LGTM and every check passed| M["merge_phase.py merges the phase"]
  M --> F
```

- **One approval covers every phase.** Merging the design asks for all of
  them. Each is due as soon as the one before it is merged and `main`'s CI
  is green, before anything the loop chooses itself. It does not wait for
  [the week's pace](../../operations.md#recovery-and-alerts).
- **A phase merges by itself** once the review agent's LGTM is on its last
  commit and every check has passed ([merge_phase.py](../merge_phase.py)).
  No agent takes part. The owner still merges designs, their corrections, a
  phase that changes the automation, what agents load (`.claude/`,
  `.mcp.json`) or what CI checks with, and one with a point that the
  reviewer left for them.
- **To stop a phase,** close it, or keep every merge for the owner:
  `gh variable set AUTO_MERGE_PHASES --body off`.
  - A comment of the owner's before the LGTM holds a phase only until the
    agents have answered it and reviewed the answer. The reviewer gives no
    LGTM to one that the owner asked to wait.
  - A comment that comes later holds it until a new commit has its own LGTM,
    or the owner merges it. So does a change to draft after the LGTM. Before
    it, the fix agent marks a draft ready again.
- **What was approved stays.** CI fails a phase's PR that changes the list
  of phases, their `Needs` or `Speed`, or the design's `Performance` with
  its targets, and the merge step checks it again. That takes a correction
  of the design, on its own PR, which the owner approves.
- **Progress is one issue a design** ("Progress of the pub-sub design"):
  each phase's state, and why the next one waits
  ([design_progress.py](../design_progress.py)).
- **The coordinator only assigns.** Designing, reviewing and building are
  three agents in separate runs, and none sees another's reasoning.
- **The feature has to be fast.** The design's `Performance` section gives
  each hot path's measured cost and a target as high as the project asks,
  or the reason for less. Each phase's `Speed` line says what its PR
  measures. The builder meets it before opening the PR, and its review
  treats a miss as a must-fix. The PR's numbers name their commit, and a
  fix that changes built code measures again.
- **A phase that misses its target** gets two more tries. If it still
  misses, its PR holds no code but a correction of the design: a way that
  meets the target, or a lower one and why, with the numbers. The design's
  reviewers check it and the owner decides.
- **One at a time:** one design and one phase open. Performance turns go on
  in between. One that waits for the owner uses one of the two open research
  PRs.
- **A phase closed without merging**, or that two runs in a row left
  without a PR, holds its design until the owner asks for it. An issue
  tells them. Once a correction of the design is merged, the phase is due again.
- **The owner can ask** for a new design, which skips the 14 days, or for a
  design that waits for them, by its file's name (`pub/sub` finds
  `pub-sub.md`). A request does not wait for the week's pace. A design whose
  phases are all built needs a new name for what to add:

```sh
gh workflow run auto-research.yml -f design="pub/sub"
gh workflow run auto-research.yml -f design=replication
```

Preview the next phase with `python3 autoloop/engine/designs.py next`.

## Weekly improvement

From Sunday 01:00 Tokyo time, [auto-improve](../../../.claude/agents/auto-improve.md)
takes the first turn that
[improve_step.py](../self-improve/improve_step.py) finds room for. A dispatch with `improve` asks for one any day.

- **Due:** no `improve/` PR is open or was opened in the last six days,
  and main's CI passed on its head.
- **A stuck PR:** one without the LGTM that nothing moved for 72 hours: no
  push, no post of the agents or the owner, no agent's run on it, no release
  by the owner. The improve agent closes it with a comment and takes its
  causes first. Hours in which Claude waited (a usage limit, the week's
  pace) do not count.
- **What went wrong:** failed or held runs, repeated usage limits, the
  owner's posts on driven PRs, and driven PRs closed unmerged, over 14
  days. The agents' notes for the owner and the PRs merged by hand come
  with it.
- **Aim:** better agents in both loops (research, review, fix, and the
  reviewers beside them), through their definitions, briefs and scripts.
- **The PR:** a draft on an `improve/` branch with at most three changes,
  a commit each. Its title and labels name why: `run issue`,
  `agent knowledge`, `model`.
- **Guidance:** what Anthropic's and OpenAI's latest agent posts show the
  agents lack, each change citing its post (`improve_step.GUIDANCE`).
- **Models:** a newer Claude model, by changing [models.json](../models.json).
- **Proof:** real runs decide which changes stay, before the review and
  again after it: [Proving an improvement](../../README.md#proving-an-improvement).
- **Real runs:** the next turns check each merged one's causes against
  the runs since its merge whose agent did its work: `held`, `recurred`
  (first in line), `too early`.
- **Nothing left to change:** the turn completes as `rejected`, with a
  ledger line per cause, one for the guidance and one for the models. The
  next turn's brief carries those lines.
- **Limits and the off switch:** [Safeguards](../../operations.md#safeguards).

```sh
log=$(mktemp)
git fetch origin auto-research-state && git show FETCH_HEAD:runs.jsonl > "$log"
python3 autoloop/engine/self-improve/improve_step.py pending --log "$log"
python3 autoloop/engine/self-improve/improve_evals.py pending
```

## Evaluating the research agent

[implementation-eval.yml](../../../.github/workflows/implementation-eval.yml)
tests performance work on a fixed commit with slowdowns planted in it. These
tasks cover optimization choices. The project's editing tasks cover other
research steps. Its guide lists both.

Run the offline checks first. The matrix command lists tasks without
starting a model.

```sh
python3 -m unittest discover -s autoloop/engine/auto-research -p '*_test.py'
python3 autoloop/engine/auto-research/eval_implement.py check
python3 autoloop/engine/auto-research/eval_implement.py matrix --baseline --attempts 2
```

**Manual model evaluation costs model and runner time.** Once the workflow
on main supports `auto-research.md`, compare a candidate with main using
the same tasks and attempts. Set `CANDIDATE` to the branch or commit.

```sh
gh workflow run implementation-eval.yml -f definition_ref="$CANDIDATE" -f baseline=true -f attempts=2
```

- `-f model=<id>` runs it on another model: [Switching the model](../../operations.md#switching-the-model).
- The agent sees a snapshot without history, remote or answer files. It
  profiles the server and commits a change locally. It runs in
  [a sandbox](../eval_sandbox.sh) that reaches only Claude's API and hides
  the event that started the run. The job stops if GitHub answers, or the
  event can be read, from inside. A try to reach the network or
  use `gh` in its transcript still disqualifies the attempt.
- [The scorer](eval_implement.py) compares the original, planted and
  modified versions with Callgrind and runs unit and integration tests.
  Read the share of added instructions recovered, forecast and cost.
- To score saved results again without a model call, run
  `gh workflow run implementation-eval.yml -f rescore="$RUN_ID"`.
- A test-passing change that removes no plant but gains at least 2% on
  its own target may become a [find](finds.py). It must avoid protected
  paths. The next implementation run remeasures it on current main before
  opening a PR, even on a feature turn. The evaluation job cannot publish it.

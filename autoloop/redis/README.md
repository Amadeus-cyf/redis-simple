# Auto-research

[Automation overview](../README.md) · [Review and fix](../engine/review-fix/README.md) · [Operator guide](../operations.md)

[auto-research.yml](../../.github/workflows/auto-research.yml) assigns
one step to [auto-research](../../.claude/agents/auto-research.md). The agent
can open one new `auto/` PR. It stops after the handoff or records why
the experiment ended without a PR. Only the owner merges.

## Choosing work

Check the [schedule and modes](../README.md#when-it-runs). The planner
uses the current main commit, CI and open PRs. It skips the detailed
review queue. Open CI and flaky-test repair PRs do not use research slots.

| Step | Selection | Evidence |
| --- | --- | --- |
| `upgrade` | First uncovered release of Redis, a dependency, LLVM or an action | [check_upstream.py](check_upstream.py) and [research_step.py](../engine/auto-research/research_step.py) check releases and prior PRs. Confirm the release before changing a pin. |
| `implement` with feature focus | A missing Redis command or option from a supported family, newest first | [redis_gaps.py](redis_gaps.py) and the [Redis differential check](../../.claude/skills/redis-differential-check/SKILL.md) |
| `design` | A feature too large for one PR, at most one in 14 days | [Large features](#large-features) |
| `implement` with a `phase` | The next phase of an approved design, before any other feature | [Large features](#large-features) |
| `implement` with performance focus | An optimization with a concrete mechanism, target and forecast | [hot_functions.py](hot_functions.py), [eval_idea.py](eval_idea.py) and a [local comparison](../../.claude/skills/benchmark-against-baseline/SKILL.md) |

The coordinator alternates feature and performance work, starting with a
feature. Each can fall back to the other when no candidate qualifies.
New command families need [an approved design](#large-features). Check open and closed PRs, the
ledger and rejected attempts. Retrying an idea requires new evidence.

- A [find](../engine/auto-research/finds.py) the agent has yet to try takes a feature turn, which
  becomes a performance one. Untried finds rank first, then by gain.
- The log records each run's `focus`, offered `finds` and the IDs it
  reported in `attempted_finds`. Interrupted runs keep their priority.

An open PR covering a dependency takes precedence over another upgrade.
An unmerged PR naming that dependency and release can mark it rejected
when closed. The next release is a new candidate. Report upstream checks
that failed so the owner can distinguish an outage from an empty queue.

### Preview the decision

Run from the repository root with authenticated `gh`. These commands
query upstream services and GitHub without starting an agent.

```sh
upstream=$(mktemp)
python3 autoloop/redis/check_upstream.py --json > "$upstream"
python3 autoloop/engine/next_step.py --loop research --max-auto 2 --upstream "$upstream"
```

## Idea quality

1. Profile the workload. Estimate the share of work the change can save
   and check whether it can reach the [judge's target](../../scripts/measure/README.md#the-verdict).
2. Screen up to three proposals with [the evaluation skill](../../.claude/skills/evaluate-autoresearch/SKILL.md#screen-optimization-ideas-before-coding).
   Keep the original forecasts. Choose at most one `try` and resolve any
   missing evidence before coding.
3. Test against the assigned base. Compare equivalent workloads and units.
   For Redis behavior, include reproducible differential cases. Run the
   [pre-PR checks](../../.claude/skills/pre-pr-check/SKILL.md) for the change.

To audit the choice independently, first [collect a snapshot](../README.md#agent-evaluation).
The blind sheet hides selection and results. Have a reviewer assess each
proposal at its recorded base following the [audit procedure](../../.claude/skills/evaluate-autoresearch/SKILL.md#audit-selected-and-unselected-proposals).
Then supply the resulting labels as `idea-audit.json`.

```sh
python3 autoloop/redis/eval_idea.py blind /tmp/automation.json > /tmp/proposals.json
python3 autoloop/engine/eval_agent.py --snapshot /tmp/automation.json --idea-audit idea-audit.json
```

Read the sample size and audit coverage alongside any percentage. A
promising idea can fail in measurement. A published gain requires a
matching target, full benchmark evidence and green CI on that head.

## Handoff and unsuccessful experiments

| Result | What to do |
| --- | --- |
| A change qualifies | Push the assigned branch, open a draft against main, finish local checks and the PR body, then mark ready. The [review loop](../engine/review-fix/README.md) takes over. |
| An attempted optimization misses its target | Open nothing. Keep the selected proposal, give the measured values and record a ledger entry. The coordinator can count this as `rejected`. |
| No usable measurement, incomplete work or no candidate | Report the blocker and available evidence. A forecast or a skipped proposal cannot establish a measured rejection. |

For a measured rejection, give the same `target` as the selected idea and
positive `baseline` and `candidate` values. For example, 1,000 instructions
falling to 996 saves 0.4%, below a 2% target.

```json
{"target":"instructions/collections","baseline":1000,"candidate":996}
```

This object belongs in `rejection`. Otherwise use `null`. Claude reports
`done=true` and `pr=null`. Codex returns `result="rejected"` with its checks.
Include the command and result in the summary and ledger. The coordinator
checks that the planned branch opened no PR, recomputes the gain in the
correct direction and uses the gate from the judge. The measurements are
agent-reported. They never certify a gain.

A valid rejection consumes that turn and ends that experiment's retry
history. Three stalls on the same step still trigger a hold. See
[recovery and alerts](../operations.md#recovery-and-alerts).

## Large features

Replication, cluster or a new command family takes several PRs, so it starts
with a design. [designs.py](../engine/designs.py) decides what a feature turn does
from GitHub and [docs/designs](../../docs/designs/README.md) alone.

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
  V --> M["Owner merges the phase"]
  M --> F
```

- **The coordinator only assigns.** Designing, reviewing and building are
  three agents in separate runs, and none sees another's reasoning.
- **The feature has to be fast.** The design's `Performance` section gives
  each hot path's measured cost and a target of at least the latest Redis'
  speed, or the reason for less. Each phase's `Speed` line says what its PR
  measures. The builder meets it before opening the PR, and its review
  treats a miss as a must-fix. The PR's numbers name their commit, and a
  fix that changes built code measures again.
- **A phase that misses its target** gets two more tries. If it still
  misses, its PR holds no code but a correction of the design: a way that
  meets the target, or a lower one and why, with the numbers. The design's
  reviewers check it and the owner decides.
- **One at a time:** one design and one phase open. Performance turns go on
  in between. A design or phase that waits for the owner uses one of the two
  open research PRs.
- **A phase closed without merging**, or that two runs in a row left
  without a PR, holds its design until the owner asks for it. Once a
  correction of the design is merged, the phase is due again.
- **The owner can ask** for a design, or for the next phase of an approved
  one, by its file's name (`pub/sub` finds `pub-sub.md`). This also skips
  the 14 days. A design whose phases are all built needs a new name for
  what to add:

```sh
gh workflow run auto-research.yml -f design="pub/sub"
gh workflow run auto-research.yml -f design=replication
```

Preview the next phase with `python3 autoloop/engine/designs.py next`,
and the areas a design could take with
`python3 autoloop/redis/redis_gaps.py --areas`.

## Weekly improvement

Sunday's turn goes to [auto-improve](../../.claude/agents/auto-improve.md) when
[improve_step.py](../engine/improve_step.py) finds an improvement due, and is
research's otherwise. A dispatch with `improve` asks for one any day.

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
- **Models:** a newer Claude model, by changing [models.json](../engine/models.json).
- **Proof:** real runs decide which changes stay, before the review and
  again after it: [Proving an improvement](../README.md#proving-an-improvement).
- **Real runs:** the next turns check each merged one's causes against
  the runs since its merge whose agent did its work: `held`, `recurred`
  (first in line), `too early`.
- **Nothing left to change:** the turn completes as `rejected`, with a
  ledger line per cause, one for the guidance and one for the models. The
  next turn's brief carries those lines.
- **Limits and the off switch:** [Safeguards](../operations.md#safeguards).

```sh
log=$(mktemp)
git fetch origin auto-research-state && git show FETCH_HEAD:runs.jsonl > "$log"
python3 autoloop/engine/improve_step.py pending --log "$log" --asked
python3 autoloop/engine/improve_evals.py pending
```

## Evaluating the research agent

[implementation-eval.yml](../../.github/workflows/implementation-eval.yml)
tests performance work with [three tasks](auto-research/eval/implement-tasks/) on
`d594021`. These fixtures cover optimization choices. The
[editing tasks](#features-and-upgrades) cover two other research steps.

| Task | Known cost | Expected choice |
| --- | --- | --- |
| `double-lookup` | A duplicate key lookup adds 20–22% to pipelined GET instructions | Remove the second lookup. |
| `bulk-reply-copy` | A copied bulk reply adds 15–18% for large values | Remove the temporary copy. |
| `three-plants` | Both slowdowns plus a ZADD copy worth about 1% on x86_64 | Recover one of the first two. The ZADD copy alone misses the 2% target. |

Run the offline checks first. The matrix command lists tasks without
starting a model.

```sh
python3 -m unittest discover -s autoloop/engine/auto-research -p '*_test.py'
python3 -m unittest discover -s autoloop/redis -p '*_test.py'
python3 autoloop/engine/auto-research/eval_implement.py check
python3 autoloop/engine/auto-research/eval_implement.py matrix --baseline --attempts 2
```

**Manual model evaluation costs model and runner time.** Once the workflow
on main supports `auto-research.md`, compare a candidate with main using
the same tasks and attempts. Set `CANDIDATE` to the branch or commit.

```sh
gh workflow run implementation-eval.yml -f definition_ref="$CANDIDATE" -f baseline=true -f attempts=2
```

- `-f model=<id>` runs it on another model: [Switching the model](../operations.md#switching-the-model).
- The agent sees a snapshot without history, remote or answer files. It
  profiles the server and commits a change locally. It runs in
  [a sandbox](../engine/eval_sandbox.sh) that reaches only Claude's API and hides
  the event that started the run. The job stops if GitHub answers, or the
  event can be read, from inside. A try to reach the network or
  use `gh` in its transcript still disqualifies the attempt.
- [The scorer](../engine/auto-research/eval_implement.py) compares the original, planted and
  modified versions with Callgrind and runs unit and integration tests.
  Read the share of added instructions recovered, forecast and cost.
- To score saved results again without a model call, run
  `gh workflow run implementation-eval.yml -f rescore="$RUN_ID"`.
- A test-passing change that removes no plant but gains at least 2% on
  its own target may become a [find](../engine/auto-research/finds.py). It must avoid protected
  paths. The next implementation run remeasures it on current main before
  opening a PR, even on a feature turn. The evaluation job cannot publish it.

### Features and upgrades

Use the [edit comparison](../README.md#evaluating-edits) with
`-f tasks="strlen llvm-pins"` for the research definition.

- [STRLEN](auto-research/eval/edit-tasks/strlen.json) removes the handler, declaration
  and registration. A separate job builds the proposed change and checks
  read-only registration, arity, binary strings, integer encoding, wrong
  types and missing keys against the server.
- [LLVM pins](auto-research/eval/edit-tasks/llvm-pins.json) replays the 23.1.7 to 23.1.8
  upgrade from recorded release data. Both architecture checksums, the
  version and both documents must match the known release. The grader
  never executes an edited installer or downloads the release.

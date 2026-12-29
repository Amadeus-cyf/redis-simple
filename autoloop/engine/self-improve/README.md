# Self-improve

[Automation overview](../../README.md) · [Research](../auto-research/README.md) · [Review and fix](../review-fix/README.md) · [Operator guide](../../operations.md)

[self-improve.yml](../../../.github/workflows/self-improve.yml) works on the
agents, where the [research loop](../auto-research/README.md) works on the
project. Once a week it assigns `improve` to
[auto-improve](../../../.claude/agents/auto-improve.md), which opens one draft
PR on an `improve/` branch. Only the owner merges.

## When it runs

An improvement is due from Sunday 01:00 Tokyo time until an agent has taken
it, on whatever day that is. [improve_step.py](improve_step.py) decides. The
loop wakes hourly at minute 22, and when an evaluation or the PR's CI ends.
The hidden check's answer waits for the next wake.

- **Room for one:** no `improve/` PR is open or was opened in the last six
  days, and main's CI passed on its head.
- **A stuck PR:** one without the LGTM that nothing moved for 72 hours: no
  push, no post of the agents or the owner, no agent's run on it, no release
  by the owner. The improve agent closes it with a comment and takes its
  causes first. Hours in which Claude waited (a usage limit, the week's
  pace) do not count.
- **On any day:** `gh workflow run self-improve.yml` asks for one.
- **No new ones:** `gh variable set AUTO_IMPROVE --body off`. The proofs of
  an open PR go on.
- **Off:** `AUTO_RESEARCH_MODE` at `off` or `dry-run` also stops the proofs
  of an open PR. A review loop that is still `live` keeps the PR waiting for
  them, and nothing says so.

## What it works from

- **What went wrong:** failed or held runs, repeated usage limits, the
  owner's posts on driven PRs, and driven PRs closed unmerged, over 14
  days. The agents' notes for the owner and the PRs merged by hand come
  with it.
- **Guidance:** what Anthropic's and OpenAI's latest agent posts show the
  agents lack, each change citing its post (`improve_step.GUIDANCE`).
- **Models:** a newer Claude model, by changing [models.json](../models.json).
- **Real runs:** the next turns check each merged one's causes against
  the runs since its merge whose agent did its work: `held`, `recurred`
  (first in line), `too early`.

## What it may change

- **Aim:** better agents in every loop (research, review, fix, and the
  reviewers beside them), through their definitions, briefs and scripts.
- **The PR:** at most three changes, a commit each. Its title and labels name
  why: `run issue`, `agent knowledge`, `model`.
- **Nothing left to change:** the turn completes as `rejected`, with a
  ledger line per cause, one for the guidance and one for the models. The
  next turn's brief carries those lines.
- **Limits:** [Safeguards](../../operations.md#safeguards).

## From the draft to the owner

This loop and the [review loop](../review-fix/README.md) take turns on the PR,
and each starts the other when it is the other's turn.

1. This loop starts the evaluations that prove its changes
   ([improve_evals.py](improve_evals.py),
   [Proving an improvement](../../README.md#proving-an-improvement)).
2. The review loop has the fix agent revert what they do not show, and then
   reviews the PR as any other.
3. At the LGTM this loop compares each changed agent with main's once more.
4. The owner merges.

Preview both without starting an agent:

```sh
log=$(mktemp)
git fetch origin auto-research-state && git show FETCH_HEAD:runs.jsonl > "$log"
python3 autoloop/engine/self-improve/improve_step.py pending --log "$log"
python3 autoloop/engine/self-improve/improve_evals.py pending
```

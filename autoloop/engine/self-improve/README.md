# Self-improve

[Automation overview](../../README.md) · [Research](../auto-research/README.md) · [Review and fix](../review-fix/README.md) · [Operator guide](../../operations.md)

[self-improve.yml](../../../.github/workflows/self-improve.yml) works on the
agents, where the [research loop](../auto-research/README.md) works on the
project. Once a week it gives
[auto-improve](../../../.claude/agents/auto-improve.md) two turns, side by
side. Each opens at most one draft PR, and only the owner merges.

| Turn | What it does | Branch | Changes |
| --- | --- | --- | --- |
| Fixes | Finds the causes of what went wrong in every loop's runs, and checks whether the last improvements held | `improve/fixes-…` | up to 3 |
| Ideas | Reads Anthropic's and OpenAI's latest agent posts and tries what fits. Moves the agents to a newer Claude model | `improve/ideas-…` | up to 2 |

## When it runs

Each turn is due from Sunday 01:00 Tokyo time until an agent has taken it, on
whatever day that is. Neither waits for the other: both start in one run, or
one alone when the other is done or has no room. When the quota is short, the
fixes go first. [improve_step.py](improve_step.py) decides. The
loop wakes hourly at minute 22, and when an evaluation or the PR's CI ends.
The hidden check's answer waits for the next wake.

- **Room for one:** no PR of that turn is open or was opened in the last six
  days, and main's CI passed on its head.
- **A stuck PR:** one without the LGTM that nothing moved for 72 hours: no
  push, no post of the agents or the owner, no agent's run on it, no release
  by the owner. The improve agent closes it with a comment and takes its
  causes first. Hours in which Claude waited (a usage limit, the week's
  pace) do not count.
- **On any day:** `gh workflow run self-improve.yml` asks for both.
- **No new ones:** `gh variable set AUTO_IMPROVE --body off`. The proofs of
  open PRs go on.
- **Off:** `AUTO_RESEARCH_MODE` at `off` or `dry-run` also stops the proofs
  of open PRs. A review loop that is still `live` keeps them waiting for the
  proofs, and nothing says so.

## What it works from

- **What went wrong:** failed or held runs, repeated usage limits, the
  owner's posts on driven PRs, and driven PRs closed unmerged, over 14
  days. The agents' notes for the owner and the PRs merged by hand come
  with it.
- **Posts:** the two companies' newest posts and guides on agents
  (`improve_step.GUIDANCE`), each change citing its post. The ledger keeps
  how far each page was read, so the next turn starts there. It takes first
  what fitted but had no room, and what no evaluation judged.
- **Models:** a newer Claude model, by changing [models.json](../models.json).
- **Real runs:** the next turns check each merged one's causes against
  the runs since its merge whose agent did its work: `held`, `recurred`
  (first in line), `too early`.

## What it may change

- **Aim:** better agents in every loop (research, review, fix, and the
  reviewers beside them), through their definitions, briefs and scripts.
- **The PR:** a commit for each change. Its title and labels name why:
  `run issue`, `agent knowledge`, `model`.
- **Its own rules:** an idea for `auto-improve.md` comes alone, in a PR on an
  `improve-own/` branch with the label `self-improve: own rules`. Nothing
  tests it, so the review loop reviews it and the owner decides.
- **An idea no task can prove**, such as a new agent: an issue for the owner,
  with the post and what it would change (label `self-improve: idea`).
- **Nothing left to change:** the turn completes as `rejected`, with a
  ledger line for each cause, or for each page read and one for the models.
  The next turn's brief carries those lines.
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
4. The owner merges. When the other turn's PR changes the same definition, the
   fix agent merges main into it, and its evaluations run again.

Preview both without starting an agent:

```sh
log=$(mktemp)
git fetch origin auto-research-state && git show FETCH_HEAD:runs.jsonl > "$log"
python3 autoloop/engine/self-improve/improve_step.py pending --log "$log"
python3 autoloop/engine/self-improve/improve_evals.py pending
```

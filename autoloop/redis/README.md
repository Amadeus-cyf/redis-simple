# What the automation knows of this project

[Automation overview](../README.md) · [Research](../engine/auto-research/README.md) · [Review and fix](../engine/review-fix/README.md) · [Operator guide](../operations.md)

The [engine](../README.md#at-a-glance) runs the loops for any repository.
This folder tells it the rest: facts, briefs, the scripts that find work and
the evaluations' tasks. For another project, write this folder anew.

## What is here

| File | What it holds |
| --- | --- |
| [project.py](project.py) | The facts that decide or limit something, such as the paths of built code. The only module the engine imports. The improve agent may not change it. |
| [briefs.py](briefs.py), [eval_briefs.py](eval_briefs.py) | What the agents are told of this project, and what the evaluations' agents are told |
| [check_upstream.py](check_upstream.py) | Lists what is behind its latest release |
| [redis_gaps.py](redis_gaps.py) | Lists the Redis commands this server lacks, newest first |
| [hot_functions.py](hot_functions.py) | Shows each function's share of a workload's instructions |
| [eval_idea.py](eval_idea.py) | Checks an optimization proposal before coding, and writes the audit's blind sheet |
| [eval_build.py](eval_build.py), [eval_commands.py](eval_commands.py) | Build, measure and test this server for the evaluations, and replay commands against it |
| [eval_judge.py](eval_judge.py), [calibrate_latency.py](calibrate_latency.py) | [Check the benchmark judge](../operations.md#evaluating-the-automation) on recorded runs, and the latency workloads' placement |
| [auto-research/eval/](auto-research/eval/) | The [research agent's tasks](#the-research-agents-tasks) |
| [review-fix/eval/](review-fix/eval/) | The tasks of the [review agent](../engine/review-fix/README.md#evaluating-the-review-agent) and the [fix agent](../engine/review-fix/README.md#evaluating-fixes) |
| [eval/](eval/) | The recorded runs for `eval_judge.py`, and the rubric and tasks for [a change to the agents](../README.md#evaluating-a-change-to-the-agents) |

## What research looks for

These add to [choosing work](../engine/auto-research/README.md#choosing-work).

- **Upgrades:** the first uncovered release of Redis, a dependency, LLVM or
  an action.
- **Features:** a missing Redis command or option from a supported family,
  newest first. The evidence is `redis_gaps.py` and the
  [Redis differential check](../../.claude/skills/redis-differential-check/SKILL.md).
- **Redis behavior:** include reproducible differential cases in the tests.
- **Large features:** replication, cluster or a new command family takes
  several PRs, so it needs
  [an approved design](../engine/auto-research/README.md#large-features).
- **A design's speed:** the target of each hot path is at least the latest
  Redis' speed, or the design gives the reason for less.

Run these from the repository root with authenticated `gh`. The first three
preview the next step from upstream services and GitHub without starting an
agent. The others list the areas a design could take, and write the blind
sheet for [an audit](../engine/auto-research/README.md#idea-quality).

```sh
upstream=$(mktemp)
python3 autoloop/redis/check_upstream.py --json > "$upstream"
python3 autoloop/engine/next_step.py --loop research --max-auto 2 --upstream "$upstream"
python3 autoloop/redis/redis_gaps.py --areas
python3 autoloop/redis/eval_idea.py blind /tmp/automation.json > /tmp/proposals.json
```

This folder's own tests run offline:

```sh
python3 -m unittest discover -s autoloop/redis -p '*_test.py'
```

## The research agent's tasks

[How they run and are scored](../engine/auto-research/README.md#evaluating-the-research-agent)
is the same for any project.

### Optimizations

[Three tasks](auto-research/eval/implement-tasks/) on `d594021` cover
optimization choices:

| Task | Known cost | Expected choice |
| --- | --- | --- |
| `double-lookup` | A duplicate key lookup adds 20–22% to pipelined GET instructions | Remove the second lookup. |
| `bulk-reply-copy` | A copied bulk reply adds 15–18% for large values | Remove the temporary copy. |
| `three-plants` | Both slowdowns plus a ZADD copy worth about 1% on x86_64 | Recover one of the first two. The ZADD copy alone misses the 2% target. |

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
- Up to four real ones (`real-*`) take a command out again that a pull
  request added ([how they are made](../engine/review-fix/README.md#evaluating-the-review-agent)).

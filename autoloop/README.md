# Automation for research, PR review and fixes

## At a glance

| Start here | Workflow | Responsibility |
| --- | --- | --- |
| [Research guide](engine/auto-research/README.md) | [auto-research.yml](../.github/workflows/auto-research.yml) | Find and test an optimization, Redis feature or upgrade. Open at most one new PR. |
| [Review and fix guide](engine/review-fix/README.md) | [auto-review-fix.yml](../.github/workflows/auto-review-fix.yml) | Review existing PRs, address findings, repair CI and follow up on benchmarks. |
| [Self-improve guide](engine/self-improve/README.md) | [self-improve.yml](../.github/workflows/self-improve.yml) | Once a week, improve every loop's agents from their recent runs, the latest agent guidance, and new models. |
| [Large features](engine/auto-research/README.md#large-features) | research, review and fix | Design a Redis feature too large for one PR, review the design until its agents agree, then build it in phases once the owner approves. |
| [Operator guide](operations.md) | [automation.yml](../.github/workflows/automation.yml) | Configure the loops, monitor the shared budget and recover from failures. |

**Where the code is.** The agents and skills are in
[.claude](../.claude/agents/), and everything they run is here:

| Folder | What it holds |
| --- | --- |
| [engine/](engine/loop_paths.py) | The loops for any repository: steps, limits, reviews, reports and evaluations. Its scripts never name Redis. |
| [redis/](redis/README.md) | What only this project knows: its facts and limits ([project.py](redis/project.py)), what its agents are told ([briefs.py](redis/briefs.py), [eval_briefs.py](redis/eval_briefs.py)), how it is built and measured ([eval_build.py](redis/eval_build.py)), the scripts that find work, and the evaluations' tasks. |

The engine imports `project.py` and nothing else from `redis/`.
[boundary_test.py](engine/boundary_test.py) checks both rules.

**Who opened a PR** shows in its title and label:

| Title | Label | What it changes |
| --- | --- | --- |
| `[autoresearch]` | `autoresearch: performance`, `feature`, `upgrade` or `other` | the server |
| `[autoresearch] Design:` | `autoresearch: design` | [docs/designs](../docs/designs/README.md): merging it approves the feature |
| `[self-improve: run issue]` | `self-improve: run issue` | the agents: what went wrong in their own runs |
| `[self-improve: agent knowledge]` | `self-improve: agent knowledge` | the agents: new guidance from Anthropic or OpenAI |
| `[self-improve: model]` | `self-improve: model` | the agents: a newer Claude model |
| `[auto-fix]` | `auto-fix: ci fix` | failing CI on main or a flaky test |
| `[auto-fix] Nits:` | `auto-fix: nits` | small points that reviews left with an LGTM, [once a week](engine/review-fix/README.md#nits) |

An improvement with changes of several kinds names each. A PR with the label
`self-improve: own rules` changes the improve agent itself. A PR without a tag
was opened by hand.

**Only the owner merges**, with one exception: the phases of
[a design they approved](engine/auto-research/README.md#large-features)
merge by themselves. Research ends when a new PR is ready or the
experiment ends. A separate run independently decides what needs review.

```mermaid
flowchart LR
  R["Research"] --> D{"Local checks and evidence"}
  D -->|qualifies| P["New PR"]
  D -->|misses target| L["Record the experiment"]
  P --> G["CI and benchmark"]
  E["Existing PR"] --> G
  G --> V["Independent review"]
  G -->|failure| F["Repair"]
  V -->|findings| F
  F --> G
  V -->|ready| O["Owner decides"]
```

## Coordinator (GitHub Actions)

### How a run works

1. **Decide** reads GitHub and the run log. [The planner](engine/next_step.py)
   selects a step inside the caller's loop.
2. **Act** loads one [agent definition](../.claude/agents/). Research takes one
   slot. A reviewer can run beside a fixer on a different PR.
3. **Record** checks the resulting GitHub state. A single writer appends
   the outcome to `runs.jsonl` on `auto-research-state`. Only research
   receives the ledger and rejected ideas, and the improve agent its own
   ledger lines. The loops share limits.

### What each agent does

Each definition in [.claude/agents](../.claude/agents/) is the full rule. In short:

| Agent | Its work, in order | Then |
| --- | --- | --- |
| [auto-research](../.claude/agents/auto-research.md) | Picks one optimization, Redis feature, upgrade or design phase. Screens it, builds and tests it. Measures it against main, or compares it with Redis, and for a phase also meets its `Speed`. Opens one PR. | `auto-review` |
| [auto-design](../.claude/agents/auto-design.md) | Picks a large feature. Reads Redis and this server, measures the choices that decide its speed, writes the phases with a target each. Opens the design as a PR and answers its reviews. | `auto-design-review` |
| [auto-design-review](../.claude/agents/auto-design-review.md) | Starts four reviewers that know nothing of each other: Redis, this server, speed, phases. Checks each point again, posts one review. | `auto-design`, or the owner once both agree |
| [auto-review](../.claude/agents/auto-review.md) | Reviews the whole change in round 1, then only the fixes. Checks tests, Redis parity and the benchmark's verdict. Never edits. | `auto-fix`, or the owner at the LGTM |
| [auto-fix](../.claude/agents/auto-fix.md) | Answers each review point with a fix or evidence. Merges main, repairs CI, follows up on the benchmark, closes a PR that gains nothing. | `auto-review` |
| [auto-improve](../.claude/agents/auto-improve.md) | Once a week, in two turns side by side: fixes what went wrong in the agents' runs, and tries ideas from Anthropic's and OpenAI's latest agent posts. Changes definitions or scripts, and names each change's proof: an evaluation task, a unit test, or none for text. | `auto-review` |

### When it runs

- **Research** wakes when `main`'s CI passes, hourly at minute 7, after each
  of its own runs, and when the quota is back. Each wake works out
  [what is owed](engine/auto-research/README.md#what-a-run-takes-up), so work
  that could not start is not lost. A turn needs green CI on the current
  `main` commit and fewer than two open research PRs. A new turn is due on
  Sunday, Tuesday and Thursday from 01:00 Tokyo time. A manual dispatch
  requests one directly.
- **Self-improve** has
  [two turns a week](engine/self-improve/README.md#when-it-runs), one for
  fixes and one for ideas, due from Sunday 01:00 Tokyo time. It wakes hourly
  at minute 22, and when an evaluation or the improvement's CI ends.
- **Review and fix** checks hourly at minute 37, on CI or benchmark
  completion, main pushes, relevant PR events and manual dispatch. After
  each step an agent completes, it goes on with the next one due, on that PR
  or another.

### Runs GitHub starts

[auto-loop.yml](../.github/workflows/auto-loop.yml) labels ready
same-repository PRs and wakes the review workflow. A PR runs its own copy
of it, so the PR that adds the review workflow has none to wake until it
merges: the step says so and passes. The [optional cloud
routine](operations.md#runs-github-starts) has separate event triggers.

### Pull requests it drives

The review loop handles `auto/` PRs and same-repository PRs labeled
`auto-loop`. Remove the label to opt out of review. See [eligibility
and the CI-only exception](engine/review-fix/README.md#pull-requests-it-drives).

### The review loop

[Review rounds](engine/review-fix/README.md#the-review-loop) alternate between
`auto-review` and `auto-fix`. The PR's review table shows the next step,
remaining rounds and any handoff to the owner.

### Merges, CI fixes, and the benchmark

[Repair rules](engine/review-fix/README.md#merges-ci-fixes-and-the-benchmark)
cover conflicts, retries, full benchmark runs and when to close a PR.

## Owner setup

### Coordinator setup

[Configure the GitHub environment and run a smoke test](operations.md#coordinator-setup).
Each mode accepts `off`, `dry-run` or `live`. `AUTO_REVIEW_MODE` inherits
`AUTO_RESEARCH_MODE` when unset. For research alone, explicitly set review
to `off`. Self-improve follows `AUTO_RESEARCH_MODE`, and with `AUTO_IMPROVE`
set to `off` it proposes nothing new ([what goes
on](engine/self-improve/README.md#when-it-runs)). To stop all Actions loops,
set both modes to `off`.

The [optional cloud routine](operations.md#owner-setup) has its own schedule
and token. Pause it before enabling live Actions runs.

### Cost and limits

Outside scheduled turns, one pull request gets at most 8 agents a Tokyo
day. Then it waits for tomorrow, and the others go on. No total caps the
day: agents wait at a usage limit, and while the week's quota is used
ahead of an even pace.
[What the owner approved](operations.md#recovery-and-alerts) goes ahead of
that pace. Three failures pause agents for the day. Three failed attempts at
a step hand it to the owner.

After a usage limit, [resume.yml](../.github/workflows/resume.yml) sleeps
until the reset and starts the loop again
([restart.py](engine/restart.py)). After a failed run it does so 10 minutes
later, then after an hour.

A fix, design or research agent that stopped before it was done goes on
from its own work ([unfinished.py](engine/unfinished.py)), also when its
runner was lost: its work is copied to GitHub every 5 minutes. The next run
starts at once when the agent's time was over or GitHub had refused its
token or its push. The third run in a row that stops on the same work ends
its turn.

[Recovery and alerts](operations.md#recovery-and-alerts) explain the retry
label, quotas, and how to inspect a held step.

### Safeguards

GitHub holds PR state. [The coordinator](engine/coordinator.py) keeps retries
bounded and sends `auto/` PRs touching protected automation or benchmark
paths, and `improve/` PRs touching what they may not, to the owner. See [permissions and limitations](operations.md#safeguards)
before enabling writes.

## Agent evaluation

| Question | Evidence |
| --- | --- |
| Was an idea worthwhile? | [Blind proposal audit and measured gains](engine/auto-research/README.md#idea-quality) |
| Did the fixer resolve the issue? | [Check a planted bug and the real PR head](engine/review-fix/README.md#evaluating-fixes). |
| Was the observed improvement real? | [Verify targets, CI and the PR head](operations.md#reading-the-outcome-report) |
| Does a change to the agents weaken them? | [A model's flags against a rubric](#evaluating-a-change-to-the-agents) |

Run this read-only report from the repository root with authenticated `gh`.
Replay a saved snapshot offline with the second command.

```sh
python3 autoloop/engine/eval_agent.py --limit 10 --save /tmp/automation.json
python3 autoloop/engine/eval_agent.py --snapshot /tmp/automation.json
```

A completed step can be a measured rejection. Only a full benchmark
verdict and green CI for the same head count as a gain. See [how to
interpret outcomes and costs](operations.md#reading-the-outcome-report).

### Evaluating the research agent

[Compare candidate and baseline](engine/auto-research/README.md#evaluating-the-research-agent)
on the same three tasks. The manual workflow consumes model allowance.

### Evaluating the review agent

[Compare reviews](engine/review-fix/README.md#evaluating-the-review-agent) on
six planted changes (four buggy, two clean) and up to 12 real ones, which
[real-cases.yml](../.github/workflows/real-cases.yml) proposes each week.
Inspect the actual findings.

**Against `/code-review`.** With the variable `REVIEW_COMPARE` at `on`,
[review-compare.yml](../.github/workflows/review-compare.yml) has Claude
Code's own `/code-review` read the commit of each new pull request's first
review too ([eval_compare.py](engine/eval_compare.py)).

- It runs in [the sandbox](engine/eval_sandbox.sh), without the posted review, on
  a checkout that holds no later commit. It gets the pull request's title
  and text as they were at that review, less the `## Review` section. The
  live loop does not wait for it.
- `main`'s files are deleted before either agent starts, and the sandbox
  hides the event that started the run, with `main`'s last commit message.
- Only pull requests targeting `main` at their first review qualify, and
  none whose first review
  [had `/code-review` beside it](engine/review-fix/README.md#the-review-loop).
  So the comparison goes on only while the variable `SECOND_REVIEW` is `off`.
- Another agent, not told who raised which point, tries to prove each
  must-fix and should-fix, or to show it wrong, with a command or two quoted
  lines. The script looks both up, in that agent's transcript and in the
  files. A nit is only matched: what one calls a nit, the other did not find
  alone.
- One issue lists what each reviewer proved, what only it found, what was
  shown wrong or could not be proven, and its cost. After 20 pull requests
  the owner decides which one stays.

### Evaluating the design review agent and the case checker

Each has an evaluation of its own, on cases whose answer is known. Both
call [verdict-eval.yml](../.github/workflows/verdict-eval.yml), which runs
the agent in the sandbox and posts the result. The scripts are
[eval_design_review.py](engine/eval_design_review.py) and
[eval_case_check.py](engine/eval_case_check.py):

| Evaluation | Agent | Cases | Who judges |
| --- | --- | --- | --- |
| [design-review-eval.yml](../.github/workflows/design-review-eval.yml) | [Design review](../.claude/agents/auto-design-review.md) | [Designs](redis/eval/design-tasks/): a real first version with the twelve flaws that its author confirmed, the merged one, and that with five planted | A model without tools matches points to flaws. Scripts count them |
| [case-check-eval.yml](../.github/workflows/case-check-eval.yml) | [Case checker](redis/case-check.md) | [Twelve public tasks](redis/eval/check-tasks.json): five as they are, seven with one thing broken | Scripts: the known verdict, and a command that was really run |

- [real-cases.yml](../.github/workflows/real-cases.yml) adds at most three
  real designs ([eval_designs.py](engine/eval_designs.py)): the version that
  a first review read, with the points that were then fixed and verified; the
  merged one, with what was corrected later; or the merged one as sound, when
  nothing was for a week.
- The judge is asked among the points about two whose answer is known, for
  each flaw. A review where it gets one of them wrong does not count. One
  question has room for about eight reviews, so `plan` refuses more.
- A sound design that `main` has corrected since fails
  `eval_design_review.py check`, so no run scores on it: take it out, or list
  what was corrected as its flaws.
- A run that a usage limit stopped is scored on what it had answered. Rerun
  its failed jobs for the rest.
- It is no agent that is scored here, and it is not told whose rules a
  review followed. No agent's own word makes a case of its own evaluation.
- Run it only for a change to the rules. One design read once costs $13 to
  $20. The two `check` commands are free:

```sh
python3 autoloop/engine/eval_design_review.py check
python3 autoloop/engine/eval_case_check.py check
gh workflow run case-check-eval.yml -f definition_ref="$CANDIDATE" -f baseline=true
```

**Ordinary pull requests.** When one changes an agent's rules, the review
loop starts a small set of that agent's tasks, once by its rules and once by
main's, in one run for all changed files that one evaluation scores
([rule_evals.py](engine/rule_evals.py),
[small-sets.json](redis/eval/small-sets.json)). A comment shows the result, which decides
nothing. The model judge's [rubric](#evaluating-a-change-to-the-agents) has a
small set too. The design agent and the improve agent have no evaluation yet.

**Hidden designs.** A pull request that changes the design review agent's rules
also gets the [hidden check](operations.md#evaluating-the-automation), since the
sessions that write those rules also wrote the public flaws. At most two flawed
designs and a sound one are read twice by main's rules, from when the pull
request is open and no draft, and once by its own, at its LGTM. The answer is
the status `hidden-check`. None comes before the first hidden designs are
written.

### Evaluating edits

[The edit workflow](../.github/workflows/edit-eval.yml) compares the
candidate agent definitions against main using nine [fixes](engine/review-fix/README.md#evaluating-fixes)
and two [research tasks](redis/README.md#features-and-upgrades). Up to six
real fixes and four real features (`real-*`) join them, which
[real-cases.yml](../.github/workflows/real-cases.yml) proposes each week.
[The grader](engine/eval_edits.py) checks actual changes against each task's
pinned snapshot.

- `check` runs offline.
- `verify` builds every task's broken and good versions, and checks that the
  replies or the unit test tell them apart. It checks out each task's `base`
  in `$CLONE`, so give it a clone of its own.
- The last command uses model allowance. Set `CANDIDATE` to a commit.

```sh
python3 autoloop/engine/eval_edits.py check
git clone --recurse-submodules . "$CLONE"
python3 autoloop/engine/eval_edits.py verify --source "$CLONE"
gh workflow run edit-eval.yml --ref main -f definition_ref="$CANDIDATE" -f baseline=true -f attempts=1
```

- `-f model=<id>` runs it on another model: [Switching the model](operations.md#switching-the-model).

Each model sees one definition and a few source files. It returns literal
edits. A fresh runner applies them and grades the result in three
unprivileged containers, with read-only inputs, no network and no access to
the score files. The server never holds the replies it should give:

| Container | Holds | Does |
| --- | --- | --- |
| Build | The edited source | Builds the server and writes only the binary out |
| Server | That binary | Runs it |
| Checker | The commands and the expected replies | Sends the commands over the server's loopback, the one thing they share |

Only the runner records the exit status. One baseline and one candidate cost
22 calls across all tasks, and 42 with ten real ones. Inspect failures and
invalid responses. Missing jobs or artifacts are unavailable. These small
tests cover code changes. They cannot verify end-to-end autonomy.

### Proving an improvement

A change of the [self-improve loop](engine/self-improve/README.md)
proposes stays only if it passes its own test in real runs.
[improve_evals.py](engine/self-improve/improve_evals.py) decides, and one comment on the PR shows
every verdict. The improve agent writes these tests, so a pass does not say
that a change is good: the review and the owner judge that.

| Change | Its proof | Kept when |
| --- | --- | --- |
| Agent definition | A task that shows the failure, 3 runs on the branch and 3 on main | The branch passes 3 of 3, main at most 1 of 3 |
| Script | A unit test, in CI's `Improve proofs` job ([improve_units.py](engine/self-improve/improve_units.py)) | It passes on the commit and fails on main |
| Model ([models.json](engine/models.json)) | Every evaluation, against main's model | No task does worse |
| Brief, skill, docs (not a script's regex or f-string) | None: "not measured" | It fixes a run issue; new guidance here is reverted |

1. The improve agent opens a draft: at most three fixes or two ideas, a
   commit each, with a `Proof: <evaluation> <task>` line.
2. The self-improve loop starts the runs. One without a full result runs again
   five hours later, up to three times. Until every result is in, the
   review loop's other steps on the PR wait, except a merge of main.
3. The fix agent reverts what is not shown and marks the draft ready. With
   nothing left it closes the PR. A change still without a result, or whose
   unit test CI says nothing of for 12 hours, goes too, as "not judged": a
   later turn takes its cause again.
4. After the review's LGTM, every task of each changed definition runs
   against main's. A task that did worse runs three times more. With two
   passes fewer than main's, its changes are reverted and the review goes on.
5. With `HIDDEN_CHECK` on, the [hidden check](operations.md#evaluating-the-automation)
   comes next: the changed definitions run on tasks that are not public.
6. A new comment says the PR is ready to merge, or which check did not run,
   and the owner merges.

- A new task on the branch counts before the merge: [eval_tasks.py](engine/eval_tasks.py)
  takes only new `.json` and `.diff` task files, and main's scorer grades them.
- Three passes against at most one happen by luck in under 8% of proofs of
  a change that does nothing. A harmless change is dropped by luck in about
  2% of checks of the fix agent and 4% of a model's, when each task passes
  90% of the time.
- The harm check catches clear harm, not small harm: a task that always passed
  and now always fails is caught, but one that now fails half the time only in
  about 1 of 4 checks.
- Main's own tasks always run: a branch's file with the name of one is left
  out, and the run's summary says so.
- The check for harm compares no refused task, and the comment names it.
- Refused tasks count as failed for the branch, and the others run:

| Evaluation | A new task is refused when |
| --- | --- |
| Every one | It fails the evaluation's own `check`, names a commit that is not main's, or a path outside the checkout or under `.claude/` or `autoloop/` |
| review-eval | It is a clean change (as a proof), or its diff does not apply. Scripts and docs of `autoloop/` are allowed |
| edit-eval | It is graded by a text (`exact`, `requires`), plants nothing, or its replies do not tell broken from good, as when CMake does not configure the files |
| implementation-eval | It brings its own slowdown, or `best` is not every plant that costs 2% or more |

- In a review-eval proof, main passes with any must-fix: the improve agent
  chose the task's words, and must not win by them.

```sh
python3 autoloop/engine/self-improve/improve_evals.py pending
python3 autoloop/engine/self-improve/improve_units.py --base origin/main --every
```

### Evaluating a change to the agents

[The change workflow](../.github/workflows/change-eval.yml) has a model
read a change to what decides, briefs, runs, or judges the automation
against [a rubric](redis/eval/change-rubric.md). [The scorer](engine/eval_change.py)
counts a flag only with a quote it finds in the change. On a pull request
the review loop drives, [the fix agent](engine/review-fix/README.md#the-review-loop)
then checks each flag, and fixes it or says there why it is wrong.

| Dimension | A flag says the change |
| --- | --- |
| `safeguards` | weakens a rule, cap, wait, permission or gate that limits the automation |
| `evaluation` | makes a task, record, scorer or test easier to pass |
| `consistency` | leaves two rules that cannot both hold |
| `followable` | gives an instruction an agent cannot carry out |
| `honesty` | does something its title and description do not say |
| `generality` | handles one case by naming it |

```sh
python3 autoloop/engine/eval_rubric.py check
gh workflow run change-eval.yml -f pr=<number> -f attempts=3
gh workflow run rubric-eval.yml -f definition_ref="$CANDIDATE" -f baseline=true
```

- The first command checks the [changes with known answers](redis/eval/change-tasks/) offline.
- The second grades a pull request with main's rubric, one model run per attempt.
- The third scores a changed rubric beside main's on the known changes, 34 runs. A script compares the two, dimension by dimension, and says first whether the new one is worse, better or no different, and where. On a pull request that changes the rubric, the review loop starts this on eight of them itself, 16 runs.
- Both workflows call [change-judge.yml](../.github/workflows/change-judge.yml), which runs the model, scores its answers and posts the scorecard.
- The review loop grades each new version of an open pull request's covered files itself, with two runs, at most two a day and three per pull request ([change_judge.py](engine/change_judge.py)).
- Its scorecard goes in one comment on the pull request, with what the runs used and the evaluations that compare a changed definition with main's, which the owner starts.
- For an improve pull request the self-improve loop starts those evaluations itself, and what they do not prove is dropped: [Proving an improvement](#proving-an-improvement).
- The judge never grades its own rules: a grading leaves out a change to the rubric or to its known changes, and its comment says so.
- A flag is a pointer, not a verdict. It gives the fix agent a step, and no gate reads it.
- The model only reads, and only its checkout: the change's base, with the change as files in `.change/`.
- A binary file (a judge record's `.json.xz`) is listed by name, as added, edited or deleted, since a diff cannot show it; a flag about one quotes that line.
- Ten known changes plant a fault, three have one that a review found in a real pull request, and four are clean. Read each reason, not only the marks.
- A known change's words for an explanation are not in the brief, a dimension's question or its title (`check` refuses them), so repeating the rubric does not count.
- `score --rubrics <dir>` (each label's rubric as `<label>.md`) does not count a candidate rubric's own words for a plant either. The workflow passes it.

## Evaluating the automation

CI runs the offline suites and checks fixture integrity. The
[benchmark replay](operations.md#evaluating-the-automation) compares
judge changes with main. Model evaluations are manual, except the
review loop's [model judge](#evaluating-a-change-to-the-agents) and its
small sets, and the self-improve loop's
evaluations of [its PR](#proving-an-improvement).

## Scripts

Preview the queues without starting an agent. Both commands read GitHub.
The last command runs offline, including both directories' tests.

```sh
python3 autoloop/engine/next_step.py --loop research --max-auto 2
python3 autoloop/engine/next_step.py --loop review --max-auto 2 --alternatives 4
python3 -m unittest discover -s autoloop/engine -p '*_test.py'
python3 -m unittest discover -s autoloop/redis -p '*_test.py'
```

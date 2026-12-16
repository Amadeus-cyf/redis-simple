---
name: evaluate-autoresearch
description: Evaluate redis-simple's auto-research agent across pull requests. Use for idea quality, implementation correctness, review precision and recall, optimization yield, or token and CI costs. For the speed of one change use benchmark-against-baseline.
---

# Evaluate auto-research

Use the read-only evaluator from the repository root. It needs Python 3
and an authenticated `gh` for collection. Replaying a snapshot is offline.

```sh
python3 .claude/automation/eval_agent.py --limit 10 --save snapshot.json
python3 .claude/automation/eval_agent.py --snapshot snapshot.json
```

Keep snapshots and audits outside tracked files. Record the collection date
and PR numbers. Use repeated `--pr N` for a fixed comparison, including an
owner's PR to assess its review. Use `--runs 0` to skip transcript access.

## Independent checks

For a requested quality audit, use the full head SHA in the snapshot.
Assess the proposal and code before reading the auto-review verdict. Record
the evidence behind each judgment in the review report. Omit an assessment
if there is no independent evidence for it.

- **Idea.** Read the original proposal, profile or baseline and earlier
  attempts. A worthwhile experiment has a plausible mechanism, a material
  target and evidence it could reach the target. A repeat needs new
  evidence. A sound idea can have a negative result.
- **Implementation.** Check the diff and reproduce the promised behavior
  and relevant edge cases. For Redis semantics use the repository's
  differential checks. A merge or green CI alone cannot establish correctness.
- **Review.** Compare the tagged must-fix and should-fix findings with the
  code at each reviewed commit. Use subsequent fixes, independent tests and
  follow-up bugs to confirm each defect. Count a repeated report of the
  same open issue once as valid and any duplicates as redundant (invalid).
  Count a missed defect once if it was in scope when reviewed. Leave the
  review unaudited when the available evidence cannot establish misses.

For example, an audit of a hypothetical PR with three findings could be
saved as `audit.json`. Substitute the real PR, SHA and independent labels.

```json
[
  {"pr": 42, "head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
   "worthwhile": true, "correct": false,
   "review": {"valid": 2, "invalid": 1, "missed": 1}}
]
```

```sh
python3 .claude/automation/eval_agent.py --snapshot snapshot.json --audit audit.json
```

Valid plus invalid must equal the snapshot's finding count. Precision divides
valid by reported findings. Recall divides valid by valid plus missed.
State how many PRs were audited. Compare like workloads and sample sizes.
Never infer an improvement from a missing result or a smaller denominator.
Check the failed job and step before attributing a coordinator failure to an
agent. An unavailable tool, bot refusal or denied permission may prevent
the agent from completing its task regardless of implementation quality.

## Resource use

The PR table covers each selected head. The resource section also shows
a separate window of recent live agent runs, even if no PR was opened.
Do not divide that window's tokens by another cohort's optimization count.
Use `--rates rates.json` only with supplied USD per minute for each observed
runner label. Keep model estimates, runner estimates and actual bills distinct.

#!/usr/bin/env python3
"""Which evaluations the review loop starts for the week's improvement.

The improve agent's pull request (improve_step.py) changes the agents.
Once the review loop has given its head an LGTM, every evaluation that
scores a definition it changes (eval_change.EVALUATIONS: review-eval.yml
for auto-review.md, edit-eval.yml for auto-fix.md or auto-research.md,
implementation-eval.yml for auto-research.md) runs that head's definition
and main's on main's tasks, with main's scorer, and posts its scorecard on
the pull request: the before and after that the owner reads before
merging. A score decides nothing: no planner, gate, or step reads it. A
task the pull request adds is not main's yet, so it first runs once the
pull request merges.

The review loop's Decide asks pending() on main's live runs, and the
worker's `evals` job starts what it returns: each evaluation once for
each version of the definitions it scores (its key: their names and
contents, so a push or a merge of main that leaves them as they were
starts nothing), at most PER_PULL times for one pull request, never while
Claude waits for a usage limit or the week's pace, and never while a run
of that evaluation is queued or running, since its concurrency group
keeps one waiting run and a newer one cancels it. GitHub holds the
state: each run the loop starts names the pull request and the key (the
workflow's run-name). A run the owner starts by hand names no key and
counts toward no cap.

Usage:
  improve_evals.py pending   what the loop would start now
"""

import argparse
import hashlib
import json
import re
import sys

import eval_change
import improve_step
from gh_rest import Rest, RestError
import loop_paths

loop_paths.include(loop_paths.REVIEW)
import review_step  # noqa: E402

REPOSITORY = review_step.REPOSITORY
# The evaluations the loop starts. The model judge (change-eval.yml) has
# its own start, for every version of a change (change_judge.py).
WORKFLOWS = ("review-eval.yml", "edit-eval.yml", "implementation-eval.yml")
# Runs of each definition on each task: the evaluations' own default.
ATTEMPTS = 1
# Runs of one evaluation the loop starts for one pull request; past them
# the owner starts more by hand.
PER_PULL = 2


def definitions(workflow):
    """The definitions an evaluation scores (eval_change.EVALUATIONS)."""
    return {path for path, name, _ in eval_change.EVALUATIONS
            if name == workflow}


def key(files, paths):
    """The version of the definitions in `paths` that a pull request
    changes, from its changed files as GitHub lists them: twelve hex
    digits of a digest of each such file's status, names, and blob. None
    when it changes none of them."""
    lines = sorted(
        f"{file.get('status')} {file.get('previous_filename') or ''} "
        f"{file['filename']} {file.get('sha') or ''}"
        for file in files
        if file["filename"] in paths or
        file.get("previous_filename") in paths)
    if not lines:
        return None
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:12]


def started(runs, workflow):
    """[(pull request, key)] for each run of `workflow` the loop started:
    dispatched from main, its name carrying a key (the workflow's
    run-name, `<name> #<pr> <key> on <model>`)."""
    title = re.compile(re.escape(workflow.removesuffix(".yml")) +
                       r" #([1-9][0-9]*) ([0-9a-f]{12})(?: on \S+)?")
    found = []
    for run in runs:
        match = title.fullmatch(run.get("display_title") or "")
        if (match and run.get("event") == "workflow_dispatch" and
                run.get("head_branch") == "main"):
            found.append((int(match[1]), match[2]))
    return found


def lgtm(pull, reviews, review_comments, issue_comments):
    """Whether the review loop's LGTM is on the pull request's head: the
    review agent's last tagged review is an LGTM on it, and its LGTM
    comment names it, as when review_step.decide_pr leaves it to the
    owner to merge."""
    head = pull["head"]["sha"]
    events = review_step.review_events(reviews, review_comments)
    if (not events or events[-1]["kind"] != "lgtm" or
            not review_step.same_commit(events[-1]["head"], head)):
        return False
    return any((comment.get("body") or "").startswith(
        review_step.LGTM_COMMENT) and head in comment["body"]
        for comment in issue_comments)


def choose(number, files, runs):
    """The evaluations to start for improve pull request `number`, whose
    head has the LGTM, as [{"workflow", "key"}], and why the others
    start nothing. `files` are its changed files; `runs` maps each
    workflow to its latest runs dispatched from main."""
    start, held = [], []
    for workflow in WORKFLOWS:
        version = key(files, definitions(workflow))
        if version is None:
            continue
        name = workflow.removesuffix(".yml")
        keys = [found for pr, found in started(runs[workflow], workflow)
                if pr == number]
        if version in keys:
            held.append(f"{name} scored this version")
        elif len(keys) >= PER_PULL:
            held.append(f"{name} ran {PER_PULL} times for it, the most for "
                        "one pull request: the owner starts more")
        elif any(run.get("status") != "completed"
                 for run in runs[workflow]):
            held.append(f"{name} waits until its queued or running run "
                        "ends, which a new one could cancel")
        else:
            start.append({"workflow": workflow, "key": version})
    if not start and not held:
        held.append("it changes no definition an evaluation scores")
    return start, held


def pending(rest, waits=None, repository=REPOSITORY):
    """The evaluations to start, {"pr", "head", "attempts", "runs":
    [{"workflow", "key"}]}, or None, and why; never while Claude waits
    (`waits` says why it does), and None on any error: an evaluation
    never fails a run."""
    if waits:
        return None, f"Claude waits: {waits}"
    base = f"repos/{repository}"
    try:
        pulls = sorted(
            (pull for pull in rest.get_all(f"{base}/pulls?state=open")
             if pull["head"]["ref"].startswith(improve_step.BRANCH_PREFIX)
             and not pull.get("draft") and
             (pull["head"].get("repo") or {}).get("full_name") ==
             repository),
            key=lambda pull: pull["number"])
        why, runs = [], None
        for pull in pulls:
            number = pull["number"]
            if not lgtm(pull, rest.get_all(f"{base}/pulls/{number}/reviews"),
                        rest.get_all(f"{base}/pulls/{number}/comments"),
                        rest.get_all(f"{base}/issues/{number}/comments")):
                why.append(f"#{number} waits for the review loop's LGTM "
                           "on its head")
                continue
            if runs is None:
                runs = {workflow: rest.get(
                    f"{base}/actions/workflows/{workflow}/runs"
                    "?event=workflow_dispatch&branch=main&per_page=100"
                )["workflow_runs"] for workflow in WORKFLOWS}
            start, held = choose(
                number, rest.get_all(f"{base}/pulls/{number}/files"), runs)
            if start:
                return ({"pr": number, "head": pull["head"]["sha"],
                         "attempts": ATTEMPTS, "runs": start},
                        f"#{number}'s definitions at the head the review "
                        "loop gave an LGTM")
            why.append(f"#{number}: " + "; ".join(held))
    except (RestError, KeyError, TypeError, ValueError) as error:
        return None, f"GitHub could not say: {error}"
    return None, "; ".join(why) or "no improve pull request is open"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("pending", help="what the loop would start now")
    parser.parse_args(argv)
    choice, why = pending(Rest())
    print(json.dumps({"evals": choice, "why": why}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

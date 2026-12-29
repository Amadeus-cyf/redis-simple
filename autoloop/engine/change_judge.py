#!/usr/bin/env python3
"""Which pull request the review loop has the model judge grade.

The model judge (change-eval.yml, eval_change.py) reads a pull request's
change to what decides, briefs, runs, or judges the automation
(eval_change.SUBJECT) against main's rubric, and flags dimensions, which the
fix agent answers. The review loop's Decide asks pending() for at most one pull
request a run, and the worker's judge job starts change-eval.yml for it.

A pull request the loop drives is graded once it is ready for review,
once for each version of its change to those paths (its key: their names
and contents, so a push or a merge of main that leaves them as they were
starts nothing), within the caps below, and never while Claude waits for
a usage limit or the week's pace. A change that covers more than CLAUDE.md
goes first: a server change often edits a sentence there. GitHub holds
the state: each run the loop starts names the pull request and the key
(change-eval.yml's run-name), so nothing is logged to count them. A run
that a usage limit stopped has an artifact that says so and when the limit
resets (LIMITED): it counts toward no cap, and its version is graded again
after the reset. A run the owner starts by hand names no key and counts
toward no cap either. Flags give
the fix agent a step (review_step.open_flags), so these caps bound those
steps too. No gate reads them.

Usage:
  change_judge.py key --pr N   the version of #N's change (empty: none)
  change_judge.py pending      what the loop would start now
"""

import argparse
import datetime
import hashlib
import json
import re
import sys

import eval_change
from gh_rest import Rest, RestError
import loop_paths
import model_quota

loop_paths.include(loop_paths.REVIEW, loop_paths.PROJECT)
import review_step  # noqa: E402

REPOSITORY = eval_change.REPOSITORY
WORKFLOW = "change-eval.yml"
# A run the loop starts is called so (change-eval.yml's run-name).
TITLE = "change-eval #{pr} {key}"
_TITLE = re.compile(r"change-eval #([1-9][0-9]*) ([0-9a-f]{12})")
# The artifact of each job that a usage limit stopped (change-eval.yml), with
# the reset in Unix seconds, 0 when Claude did not say, and the job's number.
LIMITED = re.compile(r"usage-limit-([0-9]{1,11})-[0-9]+")
# Runs of the rubric for one grading: a judgment varies from run to run,
# and two show whether a flag holds.
ATTEMPTS = 2
# Gradings the loop starts in a day (Asia/Tokyo), and for one pull
# request; past them the owner starts a run by hand.
DAILY = 2
PER_PULL = 3
TOKYO = datetime.timezone(datetime.timedelta(hours=9), "Asia/Tokyo")
UNGRADED = "a version of its change to the agents that no run has graded"
# The project's rules, which changes to the server edit too.
RULES = "CLAUDE.md"


def covered(files):
    """Those of a pull request's changed files (as GitHub lists them) that
    a grading is shown (eval_change.graded), under their new name or their
    old one."""
    return [file for file in files
            if eval_change.graded(file["filename"]) or
            eval_change.graded(file.get("previous_filename") or "")]


def key(files):
    """The version of a pull request's change to eval_change.SUBJECT, from
    its changed files as GitHub lists them: twelve hex digits of a digest
    of each such file's status, names, and blob. None when it changes
    none of them."""
    lines = sorted(
        f"{file.get('status')} {file.get('previous_filename') or ''} "
        f"{file['filename']} {file.get('sha') or ''}"
        for file in covered(files))
    if not lines:
        return None
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:12]


def started(runs):
    """[(pull request, key, when, run)] for each grading the loop started:
    a change-eval.yml run dispatched from main whose name carries a key."""
    found = []
    for run in runs:
        match = _TITLE.fullmatch(run.get("display_title") or "")
        if (match and run.get("event") == "workflow_dispatch" and
                run.get("head_branch") == "main"):
            when = datetime.datetime.fromisoformat(
                run["created_at"].replace("Z", "+00:00"))
            found.append((int(match[1]), match[2], when, run))
    return found


def limited(rest, run, repository=REPOSITORY):
    """When the usage limit resets that stopped this run: None for a run it
    did not stop. A reset Claude did not say counts as FALLBACK after the
    run's end."""
    if run.get("status") != "completed":
        return None
    found = rest.get(f"repos/{repository}/actions/runs/{run['id']}"
                     "/artifacts?per_page=100")
    for artifact in found["artifacts"]:
        match = LIMITED.fullmatch(artifact["name"])
        if match:
            ended = datetime.datetime.fromisoformat(
                run["updated_at"].replace("Z", "+00:00"))
            return (model_quota.reset_time(int(match[1]), ended) or
                    ended + model_quota.FALLBACK)
    return None


def choose(pulls, files_of, runs, now, stopped=lambda run: None):
    """The grading to start, {"pr", "key", "head", "attempts"}, or None,
    and why. `pulls` are the pull requests the loop drives, in the order
    it handles them, which this keeps, but for one that changes only RULES
    of what the rubric covers: it waits until no other has a version to
    grade. `files_of(number)` lists one's changed files; `runs` are
    change-eval.yml's latest runs, of which `stopped` ones do not count."""
    graded = started(runs)
    day = now.astimezone(TOKYO).date()
    today = sum(when.astimezone(TOKYO).date() == day and not stopped(run)
                for _, _, when, run in graded)
    if today >= DAILY:
        return None, (f"{today} gradings started today, the most a day "
                      f"({DAILY})")
    capped, rules_only = [], None
    for pull in pulls:
        if pull.get("draft"):
            continue
        number = pull["number"]
        files = files_of(number)
        version = key(files)
        if version is None:
            continue
        keys = [name for pr, name, _, run in graded
                if pr == number and not stopped(run)]
        if version in keys:
            continue
        if len(keys) >= PER_PULL:
            capped.append(f"#{number}")
            continue
        choice = {"pr": number, "key": version,
                  "head": pull["head"]["sha"], "attempts": ATTEMPTS}
        if any(file["filename"] != RULES for file in covered(files)):
            return choice, UNGRADED
        rules_only = rules_only or choice
    if rules_only:
        return rules_only, UNGRADED
    if capped:
        return None, (f"{', '.join(capped)} had {PER_PULL} gradings, the "
                      "most for one pull request: the owner starts more")
    return None, "no ungraded change to the agents"


def changed_files(rest, number, repository=REPOSITORY):
    return rest.get_all(f"repos/{repository}/pulls/{number}/files")


def pending(rest, now, limit=None, pace=None, repository=REPOSITORY,
            max_auto=1):
    """choose() on what GitHub says now, why, and when a usage limit that
    stopped a grading resets, in Unix seconds; never while Claude waits.
    `limit` says why a usage limit makes it wait, if one does: GitHub is
    asked nothing then. `pace()` says why the week's pace does, or None:
    reading the week's quota downloads a transcript, so it is called only
    for a version to grade. None on any error: a grading never fails a
    run."""
    if limit:
        return None, f"Claude waits: {limit}", None
    try:
        pulls = rest.get_all(f"repos/{repository}/pulls?state=open")
        order, _ = review_step.handled(pulls, repository, max_auto)
        runs = rest.get(f"repos/{repository}/actions/workflows/{WORKFLOW}"
                        "/runs?event=workflow_dispatch&branch=main"
                        "&per_page=100")["workflow_runs"]
        resets = {}

        def stopped(run):
            if run["id"] not in resets:
                resets[run["id"]] = limited(rest, run, repository)
            return resets[run["id"]]

        choice, why = choose(order, lambda number: changed_files(
            rest, number, repository), runs, now, stopped)
    except (RestError, KeyError, TypeError, ValueError) as error:
        return None, f"GitHub could not say: {error}", None
    if not choice:
        return None, why, None
    due = f"#{choice['pr']} is due, but Claude waits: "
    # The coordinator's log has no line for a grading's limit.
    back = max(filter(None, resets.values()), default=now)
    if back > now:
        return None, due + ("a usage limit, until "
                            f"{back.astimezone(TOKYO):%Y-%m-%d %H:%M} "
                            "(Asia/Tokyo)"), int(back.timestamp())
    ahead = pace() if pace else None
    if ahead:
        return None, due + ahead, None
    return choice, why, None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    version = commands.add_parser("key")
    version.add_argument("--pr", type=int, required=True)
    commands.add_parser("pending")
    arguments = parser.parse_args(argv)
    rest = Rest()
    if arguments.command == "key":
        print(key(changed_files(rest, arguments.pr)) or "")
        return 0
    now = datetime.datetime.now(datetime.timezone.utc)
    choice, why, _ = pending(rest, now, max_auto=2)
    print(json.dumps({"judge": choice, "why": why}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

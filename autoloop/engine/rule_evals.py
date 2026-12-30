#!/usr/bin/env python3
"""Which small evaluation the review loop starts for an ordinary pull request
that changes an agent's rules.

An improve pull request has to prove its changes, on every task
(improve_evals.py). Any other one that changes the rules of an agent gets a
small set of that agent's tasks (eval/small-sets.json: the rules' file, the
evaluation's workflow and its inputs), run once by its rules and once by
main's. The scorecard is a comment and decides nothing: a set this small
shows a rule that breaks an agent, not one that is a little worse. The model
judge's rubric has one too: changes with known answers, which it grades by
both rubrics while scripts compare (eval_rubric.against).

Each version of a rules file gets one run, once the pull request is ready for
review and while Claude does not wait: at most PER_PULL of one evaluation for
a pull request, and DAILY in all. Changed files that one evaluation scores
share the run. GitHub holds the state: a run's name
carries the pull request and the version (`review-eval #250
small-0123456789ab on ...`).
A run that ended with failed jobs, as after a usage limit or a lost runner,
goes on RETRY_AFTER later, once its workflow is not busy and Claude does not
wait: its failed jobs run again, TRIES times in all, and the finished ones
stay. The rubric's ends without a failed job at a limit, and without a
scorecard, so the loop starts that version again after the reset. One that
the owner cancelled stays so.

Usage:
  rule_evals.py pending      what the loop would start now
"""

import datetime
import functools
import hashlib
import json
import re
import sys
from pathlib import Path

import change_judge
from gh_rest import Rest, RestError
import loop_paths

loop_paths.include(loop_paths.REVIEW, loop_paths.IMPROVE, loop_paths.PROJECT)
import improve_evals  # noqa: E402
import improve_step  # noqa: E402
import review_step  # noqa: E402

REPOSITORY = change_judge.REPOSITORY
SETS = json.loads((Path(loop_paths.PROJECT) / "eval" / "small-sets.json"
                   ).read_text())
RUBRIC = "rubric-eval.yml"
TITLE = re.compile(r"[a-z-]+ #([1-9][0-9]*) (small-[0-9a-f]{12})(?: .+)?")
DAILY = 3             # runs in a day (Asia/Tokyo)
PER_PULL = 2
TRIES = 3             # of one run, the first included
# From a failed try to the next: a usage limit may have stopped it, which the
# loop's log does not have, so its window has to pass.
RETRY_AFTER = improve_evals.RETRY_AFTER
RERUNS = datetime.timedelta(days=30)    # how long GitHub reruns a run


def version(*files):
    """What names one version of the rules files that a run scores, from
    GitHub's entries for them."""
    return "small-" + hashlib.sha256(" ".join(
        f"{file['filename']} {file['sha']}" for file in files
    ).encode()).hexdigest()[:12]


def together(files):
    """[(the changed rules files that one run scores, their workflow, its
    inputs)]. Files that differ in their tasks alone share a run: an
    evaluation keeps one comment, which a second run would replace."""
    shared = {}
    for path, file in sorted(files.items()):
        inputs = dict(SETS[path])
        tasks = inputs.pop("tasks")
        shared.setdefault(tuple(sorted(inputs.items())), []).append(
            (file, tasks))
    for inputs, changed in shared.items():
        inputs = dict(inputs, tasks=" ".join(tasks for _, tasks in changed))
        yield [file for file, _ in changed], inputs.pop("workflow"), inputs


def started(runs):
    """[(pull request, version, when)] of the runs that the loop started."""
    return [(int(match[1]), match[2],
             review_step.parse_time(run["created_at"])) for run in runs
            if run.get("event") == "workflow_dispatch" and
            run.get("head_branch") == "main" and
            (match := TITLE.fullmatch(run.get("display_title") or ""))]


def failed(runs, number, key, now):
    """The run of this version whose failed jobs are to run again, or None:
    its last one, when it has tries left and GitHub still takes them."""
    last = next((run for run in runs if started([run]) and
                 started([run])[0][:2] == (number, key)), {})
    return last if (last.get("conclusion") == "failure" and
                    last.get("run_attempt", 1) < TRIES and
                    now - review_step.parse_time(last["created_at"]) < RERUNS
                    ) else None


def choose(pulls, files_of, runs_of, now):
    """What to start, as {"pr", "head", "start": [one run], "comments": []}
    (improve_evals.pending's form), or None, and why. A run that failed is
    named as "again" instead, with nothing in "start". `files_of(number)`
    lists a pull request's files, `runs_of(workflow)` the latest runs."""
    day = now.astimezone(change_judge.TOKYO).date()
    names = sorted({one["workflow"] for one in SETS.values()})
    whys = []
    for pull in pulls:
        number = pull["number"]
        if pull.get("draft") or pull["head"]["ref"].startswith(
                improve_step.BRANCH_PREFIX):
            continue
        files = {file["filename"]: file for file in files_of(number)
                 if file["filename"] in SETS and
                 file.get("status") != "removed"}
        if not files:
            continue
        runs = {name: runs_of(name) for name in names}
        done = {name: started(found) for name, found in runs.items()}
        today = sum(when.astimezone(change_judge.TOKYO).date() == day
                    for found in done.values() for _, _, when in found)
        for changed, workflow, inputs in together(files):
            mine = [key for pr, key, _ in done[workflow] if pr == number]
            # The waiting one of two in a concurrency group is cancelled.
            busy = any(run.get("status") != "completed"
                       for run in runs[workflow])
            if version(*changed) in mine:
                last = failed(runs[workflow], number, version(*changed), now)
                if last and busy:
                    whys.append(f"{workflow} is busy")
                elif last and now < RETRY_AFTER + review_step.parse_time(
                        last["updated_at"]):
                    whys.append(f"{workflow}'s run {last['id']} for "
                                f"#{number} failed less than "
                                f"{RETRY_AFTER.seconds // 3600} hours ago")
                elif last:
                    return {"pr": number, "head": pull["head"]["sha"],
                            "comments": [], "start": [],
                            "again": last["id"]}, (
                        f"the failed jobs of {workflow}'s run {last['id']} "
                        f"for #{number} run again")
                continue
            if len(mine) >= PER_PULL:
                whys.append(f"#{number} had {PER_PULL} runs of {workflow}")
            elif today >= DAILY:
                whys.append(f"{today} started today, the most a day")
            elif busy:
                whys.append(f"{workflow} is busy")
            else:
                return {"pr": number, "head": pull["head"]["sha"],
                        "comments": [], "start": [{
                            "workflow": workflow, "key": version(*changed),
                            "inputs": {"definition_ref": pull["head"]["sha"],
                                       "baseline": "true", "attempts": "1",
                                       **inputs}}]}, (
                    f"a small set for #{number}'s " + " and ".join(
                        file["filename"] for file in changed))
    return None, "; ".join(whys) or "no rules that no small set has run on"


def pending(rest, now, limit=None, pace=None, repository=REPOSITORY,
            max_auto=1):
    """choose() on what GitHub says now, and why; never while Claude waits
    (change_judge.pending). None on any error: this never fails a run."""
    if limit:
        return None, f"Claude waits: {limit}"
    try:
        order, _ = review_step.handled(
            rest.get_all(f"repos/{repository}/pulls?state=open"), repository,
            max_auto)

        def over(run):
            """Whether a usage limit stopped it, which has reset since."""
            back = change_judge.limited(rest, run, repository) if (
                TITLE.fullmatch(run.get("display_title") or "")) else None
            return back is not None and back <= now

        @functools.cache
        def runs_of(workflow):
            runs = rest.get(
                f"repos/{repository}/actions/workflows/{workflow}/runs"
                "?event=workflow_dispatch&branch=main&per_page=100"
            )["workflow_runs"]
            return runs if workflow != RUBRIC else [
                run for run in runs if not over(run)]

        choice, why = choose(
            order, lambda number: change_judge.changed_files(
                rest, number, repository), runs_of, now)
    except (RestError, KeyError, TypeError, ValueError) as error:
        return None, f"GitHub could not say: {error}"
    ahead = pace() if choice and pace else None
    if ahead:
        return None, f"#{choice['pr']} is due, but Claude waits: {ahead}"
    return choice, why


def main():
    choice, why = pending(Rest(), datetime.datetime.now(
        datetime.timezone.utc), max_auto=2)
    print(json.dumps({"start": choice, "why": why}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

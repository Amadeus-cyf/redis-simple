#!/usr/bin/env python3
"""Starts a loop again: at once, or when Claude's quota is back.

A loop runs on GitHub's events and an hourly schedule, and GitHub starts
few of those hours (ten fires in 54 hours in December 2026, up to eight
hours apart). So a step that waited for the quota went on long after the
reset. Record asks this script for the next run instead:

  now    after a run whose work was saved because GitHub refused its token
         or a push, or because its time was over (coordinator.GOES_ON), and
         after a turn that opens new work, since more may be owed: starts
         the loop. The review and the self-improve loop also start each
         other when an improvement is the other's to move.
  later  while the quota makes a step wait, and for a while after a failed
         run: starts resume.yml, which sleeps until then and starts the
         loop. One waits for each loop, and another time replaces it
         (resume.yml's concurrency group): the run that starts asks for the
         other wait again when it is still needed.
  main-ci  at the end of a ci run of main that merge_phase.py started: the
         end of such a run wakes nothing, so a minute later, when GitHub
         calls the run finished, each loop starts.
  ended  at the end of an evaluation that a loop started, for the same
         reason: a minute later, the self-improve loop starts. It reads
         what the evaluation said, or starts one that waited for it.
  wait   resume.yml's own command. A GitHub job ends after six hours, so it
         sleeps at most LONGEST. When the quota is still away then, the run
         it starts holds its step, and its Record asks for the next wait.

None of it calls Claude. The run that starts plans again with every limit,
so a wrong or an extra start costs a planning run and nothing else. It is
told nothing: what a run was asked for would be lost with the next one that
ends without a start. The loops find what is due on GitHub and in the run log
(owed.py).

Usage:
  restart.py now (--plan FILE | --loop LOOP)
  restart.py later --plan FILE --until SECONDS
  restart.py main-ci
  restart.py ended
  restart.py wait --until SECONDS --loop LOOP
"""

import argparse
import datetime
import json
import subprocess
import sys
import time
from pathlib import Path

import owed
from gh_rest import Rest, RestError

WORKFLOW = "resume.yml"
LOOPS = {"review": "auto-review-fix.yml", **owed.WORKFLOWS}
# resume.yml's run-name, by which a wait that already runs is found.
TITLE = "resume {loop} at {at}"
TOKYO = datetime.timezone(datetime.timedelta(hours=9), "Asia/Tokyo")
SPARE = 60                  # after the reset, for clocks that differ
LONGEST = 5.5 * 3600        # resume.yml's job may run twenty minutes longer


def tokyo(seconds):
    return datetime.datetime.fromtimestamp(seconds, TOKYO)


def start(loop):
    """The `gh` arguments that start a loop's next run."""
    arguments = ["workflow", "run", LOOPS[loop], "--ref", "main"]
    if loop == "review":
        return [*arguments, "-f", "kind=auto", "-f",
                "hint=goes on after a wait"]
    return [*arguments, "-f", "resume=true"]


def later(rest, repository, loop, until):
    """The `gh` arguments that start the wait, or None while one for this
    loop and minute runs or is queued."""
    at = f"{tokyo(until):%Y-%m-%d %H:%M}"
    title = TITLE.format(loop=loop, at=at)
    try:
        runs = rest.get(f"repos/{repository}/actions/workflows/{WORKFLOW}"
                        "/runs?event=workflow_dispatch&per_page=30")
        if any(run.get("display_title") == title and
               run.get("status") != "completed"
               for run in runs["workflow_runs"]):
            return None
    except (RestError, KeyError, TypeError):
        pass                # A second wait replaces the first.
    return ["workflow", "run", WORKFLOW, "--ref", "main",
            "-f", f"loop={loop}", "-f", f"until={int(until)}",
            "-f", f"at={at}"]


def seconds(until, now):
    """How long resume.yml sleeps."""
    return min(max(until + SPARE - now, 0), LONGEST)


def gh(arguments):
    subprocess.run(["gh", *arguments], check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("main-ci")
    commands.add_parser("ended")
    for name in ("now", "later", "wait"):
        command = commands.add_parser(name)
        which = command.add_mutually_exclusive_group(required=True)
        if name != "later":
            which.add_argument("--loop", choices=LOOPS)
        if name != "wait":
            which.add_argument("--plan")
        if name != "now":
            command.add_argument("--until", required=True, type=int)
    arguments = parser.parse_args(argv)
    if arguments.command == "wait":
        pause = seconds(arguments.until, time.time())
        # A limit's reset, the moment when the week's pace allows more, or
        # the next try after a failure.
        print("The loop waits until "
              f"{tokyo(arguments.until):%Y-%m-%d %H:%M} (Asia/Tokyo). This "
              f"run sleeps for {pause / 60:.0f} minutes of that.", flush=True)
        time.sleep(pause)
        gh(start(arguments.loop))
        return 0
    if arguments.command in ("main-ci", "ended"):
        from coordinator import REPOSITORY
        for loop in (LOOPS if arguments.command == "main-ci" else
                     [owed.SELF_IMPROVE]):
            # It takes the place of a wait for the quota. The run it starts
            # asks for that one again when it still has to wait.
            wanted = later(Rest(), REPOSITORY, loop, time.time())
            if wanted:
                gh(wanted)
        return 0
    if arguments.command == "now" and arguments.loop:
        gh(start(arguments.loop))
        return 0
    plan = json.loads(Path(arguments.plan).read_text())
    # Without a loop of its own, a plan is the review loop's to go on with.
    loop = plan.get("loop") or "review"
    if arguments.command == "now":
        gh(start(loop))
        return 0
    from coordinator import REPOSITORY
    wanted = later(Rest(), REPOSITORY, loop, arguments.until)
    if wanted:
        gh(wanted)
    print("::notice title=The loop waits::Until "
          f"{tokyo(arguments.until):%Y-%m-%d %H:%M} (Asia/Tokyo). "
          "resume.yml then starts the loop.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Starts a loop again: at once, or when Claude's quota is back.

A loop runs on GitHub's events and an hourly schedule, and GitHub starts
few of those hours (ten fires in 54 hours in December 2026, up to eight
hours apart). So a step that waited for the quota went on long after the
reset. Record asks this script for the next run instead:

  now    after a run whose work was saved because GitHub refused its token
         or a push, or because its time was over (coordinator.GOES_ON):
         starts the loop.
  later  while the quota makes a step wait: starts resume.yml, which sleeps
         until then and starts the loop. One waits for each loop, and
         another time replaces it (resume.yml's concurrency group).
  wait   resume.yml's own command. A GitHub job ends after six hours, so it
         sleeps at most LONGEST. When the quota is still away then, the run
         it starts holds its step, and its Record asks for the next wait.

None of it calls Claude. The run that starts plans again with every limit,
so a wrong or an extra start costs a planning run and nothing else.

Usage:
  restart.py now --plan FILE
  restart.py later --plan FILE --until SECONDS
  restart.py wait --until SECONDS --loop LOOP [--hint HINT]
"""

import argparse
import datetime
import json
import subprocess
import sys
import time
from pathlib import Path

import designs
from gh_rest import Rest, RestError

WORKFLOW = "resume.yml"
LOOPS = {"review": "auto-review-fix.yml", "research": "auto-research.yml"}
# resume.yml's run-name, by which a wait that already runs is found.
TITLE = "resume {loop} at {at}"
TOKYO = datetime.timezone(datetime.timedelta(hours=9), "Asia/Tokyo")
SPARE = 60                  # after the reset, for clocks that differ
LONGEST = 5.5 * 3600        # resume.yml's job may run twenty minutes longer


def tokyo(seconds):
    return datetime.datetime.fromtimestamp(seconds, TOKYO)


def start(loop, hint=""):
    """The `gh` arguments that start a loop's next run. A research turn
    keeps what its owner had asked it for (auto-research.yml's inputs)."""
    arguments = ["workflow", "run", LOOPS[loop], "--ref", "main"]
    if loop == "review":
        return [*arguments, "-f", "kind=auto", "-f",
                "hint=goes on after a wait"]
    arguments += ["-f", "resume=true"]
    asked = designs.requested(hint)
    if asked:
        arguments += ["-f", f"design={asked}"]
    elif hint == "improve":
        arguments += ["-f", "improve=true"]
    return arguments


def later(rest, repository, loop, hint, until):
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
            "-f", f"at={at}", "-f", f"hint={hint}"]


def seconds(until, now):
    """How long resume.yml sleeps."""
    return min(max(until + SPARE - now, 0), LONGEST)


def gh(arguments):
    subprocess.run(["gh", *arguments], check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("now", "later", "wait"):
        command = commands.add_parser(name)
        if name == "wait":
            command.add_argument("--loop", required=True, choices=LOOPS)
            command.add_argument("--hint", default="")
        else:
            command.add_argument("--plan", required=True)
        if name != "now":
            command.add_argument("--until", required=True, type=int)
    arguments = parser.parse_args(argv)
    if arguments.command == "wait":
        pause = seconds(arguments.until, time.time())
        print(f"Sleeps {pause / 60:.0f} minutes; Claude's quota is back at "
              f"{tokyo(arguments.until):%Y-%m-%d %H:%M} (Asia/Tokyo).",
              flush=True)
        time.sleep(pause)
        gh(start(arguments.loop, arguments.hint))
        return 0
    plan = json.loads(Path(arguments.plan).read_text())
    # Without a loop of its own, a plan is the review loop's to go on with.
    loop, hint = plan.get("loop") or "review", plan.get("hint") or ""
    if plan.get("action") == "improve":
        hint = "improve"    # Sunday's turn, which may go on after Sunday.
    if arguments.command == "now":
        gh(start(loop, hint))
        return 0
    from coordinator import REPOSITORY
    wanted = later(Rest(), REPOSITORY, loop, hint, arguments.until)
    if wanted:
        gh(wanted)
    print("::notice title=Waiting for Claude's quota::Until "
          f"{tokyo(arguments.until):%Y-%m-%d %H:%M} (Asia/Tokyo). "
          "resume.yml then starts the loop.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

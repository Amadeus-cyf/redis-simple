#!/usr/bin/env python3
"""Shows how far each approved design is, in one issue a design.

The owner approves a design once, and its phases are then built without
another word. Its issue says which are on main, which one is in review, and
why the next one waits. The research loop's Record job brings it up to date
after every run, from main's designs, the open pull requests and the run's
own plan and log line. It writes only when something changed, and closes the
issue once every phase is built. Nothing reads the issue: what is due comes
from the design itself (designs.py).

Usage:
  design_progress.py --plan plan.json --line line.json
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

import designs
import loop_paths
from gh_rest import Rest

loop_paths.include(loop_paths.RESEARCH, loop_paths.PROJECT)
import owed  # noqa: E402
import project  # noqa: E402

BOT = "github-actions%5Bbot%5D"
TITLE = "Progress of the {name} design"


def held(name, plan):
    """Why only the owner can let the design go on, or None."""
    return next((f"**waits for you**: {reason[len(name) + 2:]}"
                 for reason in plan.get("waits_for_owner", [])
                 if reason.startswith(f"{name}: ")), None)


def next_state(name, plan, line):
    """Why the phase that is next has no pull request yet."""
    if owed.name_of(line.get("asked") or "") != f"design:{name}":
        return "next"
    if line.get("agent"):
        return (f"next: the last run ended as `{line.get('outcome')}` "
                "without its pull request")
    return f"next: {line.get('why') or plan.get('reason') or 'waits'}"


def states(name, design, pulls, plan, line):
    """What to say of each phase, in order."""
    review = {designs.phase_of(pull["head"]["ref"]): pull["number"]
              for pull in pulls}
    built = {phase["number"] for phase in design["phases"]
             if phase["status"] == "built"}
    following = designs.next_phase(design)
    found = []
    for phase in design["phases"]:
        number = phase["number"]
        missing = [need for need in designs.needs(phase) if need not in built]
        if number in built:
            found.append("built")
        elif (name, number) in review:
            found.append(f"in review: #{review[name, number]}")
        elif phase is following and held(name, plan):
            found.append(held(name, plan))
        elif phase is following and not any(review):
            found.append(next_state(name, plan, line))
        elif missing:
            found.append("after " + ", ".join(map(str, missing)))
        else:
            found.append("can start: one phase is built at a time")
    return found


def body(name, design, found):
    built = found.count("built")
    rows = "\n".join(
        f"| {phase['number']}. {phase['title'].replace('|', '/')} | "
        f"{' '.join(text.split()).replace('|', '/')} |"
        for phase, text in zip(design["phases"], found))
    return (f"{built} of {len(found)} phases of [{name}]"
            f"(https://github.com/{project.REPOSITORY}/blob/main/"
            f"{designs.FOLDER}/{name}.md) are on main. Merging the design "
            "approved all of them, so none needs another request.\n\n"
            f"| Phase | State |\n| --- | --- |\n{rows}\n\n"
            "The research loop keeps this up to date. To stop the design, "
            "close its open phase without merging.\n")


def update(rest, write, all_designs, plan, line,
           repository=project.REPOSITORY):
    """Opens, edits or closes the issues. `write(method, path, fields)`
    changes GitHub. Only the bot's own issues count: another's may have the
    same title."""
    pulls = [pull for pull in rest.get_all(
        f"repos/{repository}/pulls?state=open")
        if (pull["head"].get("repo") or {}).get("full_name") == repository]
    issues = {}
    for issue in rest.get_all(
            f"repos/{repository}/issues?state=all&creator={BOT}"):
        if "pull_request" not in issue:
            issues.setdefault(issue["title"], issue)
    for name, design in all_designs.items():
        if design["problems"]:
            continue
        found = states(name, design, pulls, plan, line)
        done = found.count("built") == len(found)
        title, text = TITLE.format(name=name), body(name, design, found)
        issue = issues.get(title)
        if issue is None:
            if not done:
                write("POST", f"repos/{repository}/issues",
                      {"title": title, "body": text})
            continue
        change = {}
        if (issue.get("body") or "").strip() != text.strip():
            change["body"] = text
        # One the owner closed while phases are left stays closed.
        if done and issue["state"] == "open":
            change.update(state="closed", state_reason="completed")
        if change:
            write("PATCH", f"repos/{repository}/issues/{issue['number']}",
                  change)


def send(method, path, fields):
    subprocess.run(["gh", "api", "-X", method, path, "--silent", "--input",
                    "-"], input=json.dumps(fields), text=True, check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--plan", required=True)
    parser.add_argument("--line", required=True)
    arguments = parser.parse_args(argv)
    update(Rest(), send, designs.load(),
           json.loads(Path(arguments.plan).read_text(encoding="utf-8")),
           json.loads(Path(arguments.line).read_text(encoding="utf-8")))
    return 0


if __name__ == "__main__":
    sys.exit(main())

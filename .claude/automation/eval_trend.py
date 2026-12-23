#!/usr/bin/env python3
"""How the review and fix agents do from week to week, from what they left
on GitHub and in the run log. Read-only, and no model runs.

For the pull requests merged in a week: the review rounds until the LGTM,
the must-fix and should-fix points and their answers, the cost of the
agents' runs, and how many a later fix on main had to correct, in lines the
pull request had added. And the runs that week that a usage limit stopped
or that failed. agent-report.yml writes it every Monday.

It decides nothing: the agents can read it, and few pull requests a week
make every number noisy.

Usage: eval_trend.py [--weeks N]   (from a checkout with main's history)
"""

import argparse
import collections
import datetime
import re
import statistics
import subprocess
import sys

import agent_evidence as evidence
import coordinator
import review_loop
import review_step
from gh_rest import Rest, RestError

BASE = evidence.BASE
SERIOUS = ("must-fix", "should-fix")
STOPPED = "usage-limit"
FAILED = ("failure", "no-progress")
# A commit on main that corrects an earlier one, by its title.
CORRECTS = re.compile(
    r"^(?:\[auto-fix\]|(?:[\w /-]+: )?fix(?:es)?\b|revert\b)", re.IGNORECASE)
NUMBER = re.compile(r"\(#(\d+)\)$")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? ")


def week(time):
    """The Monday of a time's week."""
    day = review_step.parse_time(time).date()
    return (day - datetime.timedelta(days=day.weekday())).isoformat()


def git(root, *arguments):
    return subprocess.run(["git", "-C", root, *arguments], check=True,
                          capture_output=True).stdout.decode(
                              errors="replace")


def removed(root, commit):
    """{file: [(first, last), ...]}: the lines of its parent that a commit
    changed or deleted."""
    found, name = collections.defaultdict(list), None
    for line in git(root, "diff", "--no-color", "--no-ext-diff", "-U0",
                    "--no-renames", f"{commit}^", commit).split("\n"):
        if line.startswith("--- "):
            name = line[6:] if line.startswith("--- a/") else None
        elif (match := HUNK.match(line)) and name:
            count = int(match[2] if match[2] is not None else 1)
            if count:
                found[name].append((int(match[1]),
                                    int(match[1]) + count - 1))
    return found


def corrected(root, since):
    """{pull request: the later pull requests or commits that corrected
    lines it had added}, from main's commits since a date."""
    result = collections.defaultdict(set)
    for line in git(root, "log", "--first-parent", f"--since={since}",
                    "--format=%H %s", "HEAD").splitlines():
        commit, _, title = line.partition(" ")
        if not CORRECTS.match(title):
            continue
        for name, ranges in removed(root, commit).items():
            spans = [part for first, last in ranges
                     for part in ("-L", f"{first},{last}")]
            for entry in git(root, "blame", "--line-porcelain", *spans,
                             f"{commit}^", "--", name).splitlines():
                if entry.startswith("summary ") and (
                        origin := NUMBER.search(entry)):
                    number = NUMBER.search(title)
                    result[int(origin[1])].add(
                        f"#{number[1]}" if number else commit[:7])
    return result


def observe(data, now):
    """A merged pull request's review: its rounds and its points' last
    answers, or None when the review agent has not read it."""
    loop = review_loop.Loop(data, evidence.REPOSITORY, now)
    if not loop.events:
        return None
    answers = collections.Counter()
    for index, event in enumerate(loop.events):
        said = (loop.fix(index) or {}).get("statuses", {})
        answers.update(said.get(point["label"], "no reply")
                       for point in event["points"]
                       if point["severity"] in SERIOUS)
    return {"pr": data["pull"]["number"],
            "week": week(data["pull"]["merged_at"]),
            "rounds": sum(e["kind"] == "round" for e in loop.events),
            "answers": dict(answers)}


def spent(rest, log):
    """{pull request: (dollars, whether every run's cost is known)}."""
    costs = {}
    for record in log:
        number = record.get("pr")
        if (not number or not record.get("agent") or
                record.get("provider") == "codex" or
                record.get("outcome") in coordinator.NO_TRANSCRIPT):
            continue
        usage = evidence.agent_usage(rest, record.get("run"),
                                     record.get("slot", 1)) or {}
        dollars, known = costs.get(number, (0, True))
        costs[number] = (dollars + usage.get("total_cost_usd", 0),
                         known and "total_cost_usd" in usage)
    return costs


def collect(rest, root, weeks, now):
    start = now.date() - datetime.timedelta(days=now.weekday(),
                                            weeks=weeks - 1)
    since = f"{start}T00:00:00Z"
    rows, page = [], 1
    while True:
        pulls = rest.get(f"{BASE}/pulls?state=closed&sort=updated"
                         f"&direction=desc&per_page=100&page={page}")
        for pull in pulls:
            if (pull.get("merged_at") or "") >= since and (row := observe(
                    review_loop.gather(rest, evidence.REPOSITORY,
                                       pull["number"]), now)):
                rows.append(row)
        if len(pulls) < 100 or pulls[-1]["updated_at"] < since:
            break
        page += 1
    log = [record for record in evidence.run_log(rest)
           if str(record.get("time")) >= since]
    numbers = {row["pr"] for row in rows}
    return {"rows": rows, "log": log, "start": start,
            "costs": spent(rest, [r for r in log if r.get("pr") in numbers]),
            "corrected": corrected(root, since)}


def line(data, name):
    """A week's row of the table."""
    rows = [row for row in data["rows"] if row["week"] == name]
    runs = [r for r in data["log"] if r.get("agent") and
            r.get("outcome") != "dry-run" and week(r["time"]) == name]
    answers = collections.Counter()
    for row in rows:
        answers.update(row["answers"])
    costs = [data["costs"][row["pr"]] for row in rows
             if row["pr"] in data["costs"]]
    cost = "—"
    if costs:
        mark = "" if all(known for _, known in costs) else "≥ "
        mean = sum(dollars for dollars, _ in costs) / len(costs)
        cost = f"{mark}${mean:.2f}"
    again = sorted(row["pr"] for row in rows if data["corrected"].get(
        row["pr"]))
    return "| " + " | ".join(str(cell) for cell in (
        name, len(rows),
        f"{statistics.median(r['rounds'] for r in rows):g}" if rows else "—",
        sum(answers.values()), answers["fixed"], answers["declined"],
        answers["answered"] + answers["no reply"], cost, len(runs),
        sum(r.get("outcome") == STOPPED for r in runs),
        sum(r.get("outcome") in FAILED for r in runs),
        ", ".join(f"#{n}" for n in again) or "0")) + " |"


def report(data, weeks):
    names = [(data["start"] + datetime.timedelta(weeks=n)).isoformat()
             for n in range(weeks)]
    lines = [
        "# The review and fix agents, week by week", "",
        "| Week from | Merged and reviewed | Median rounds | Points | Fixed "
        "| Declined | Other | Cost per PR | Agent runs | Stopped by a usage "
        "limit | Failed | Corrected later |",
        "| --- |" + " ---: |" * 10 + " --- |",
        *(line(data, name) for name in names), "",
        "- **Points** are must-fix and should-fix, with the answer each got. "
        "**Other**: answered without either word, or no answer.",
        "- **Cost per PR** is what the agents' transcripts report. ≥ means "
        "that one of them is missing.",
        "- **Corrected later**: a later fix or revert on main changed lines "
        "that the pull request had added."]
    details = [f"- #{number}: by {', '.join(sorted(later))}"
               for number, later in sorted(data["corrected"].items())
               if number in {row["pr"] for row in data["rows"]}]
    return "\n".join(lines + ([""] + details if details else [])) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--weeks", type=int, default=6)
    arguments = parser.parse_args(argv)
    if arguments.weeks < 1:
        parser.error("expected at least one week")
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        text = report(collect(Rest(), coordinator.ROOT, arguments.weeks,
                              now), arguments.weeks)
    except (RestError, subprocess.CalledProcessError, ValueError,
            KeyError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(text, end="")
    coordinator.write_summary(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

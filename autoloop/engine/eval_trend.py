#!/usr/bin/env python3
"""How the review and fix agents do from week to week, from what they left
on GitHub and in the run log. Read-only, and no model runs.

For the pull requests merged in a week: the review rounds until the LGTM,
the must-fix and should-fix points and their answers, the cost of the
agents' runs, and how many a later fix on main had to correct, in lines the
pull request had added. And the runs that week that a usage limit stopped
or that failed. agent-report.yml writes it every Monday, up to the week
that has just ended.

It decides nothing: the agents can read it, and few pull requests a week
make every number noisy.

A workflow's token gets 1,000 requests an hour for the whole repository,
which the review loop's runs share, so a report makes at most --requests of
them. A pull request the review agent has not read costs one, and a run's
transcript one: the newest are read first, and a cost that lacks one is
marked.

Usage: eval_trend.py [--weeks N] [--requests N]
(from a checkout with main's history)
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
import designs
import review_loop
import review_step
from gh_rest import RateLimitError, Rest, RestError

BASE = evidence.BASE
REQUESTS = 600
SERIOUS = ("must-fix", "should-fix")
STOPPED = "usage-limit"
REVIEW_LOOP = ("auto-review", "auto-fix")
# Who took the review loop's steps: the design agents on a design, and
# until the loops were split, on 2026-12-22, the implementation agent made
# its fixes.
AGENTS = REVIEW_LOOP + (designs.AGENT, designs.REVIEWER, "auto-implement")
# A commit on main that corrects an earlier one, by its title.
CORRECTS = re.compile(
    r"^(?:\[auto-fix\]|(?:[\w /-]+: )?fix(?:es)?\b|revert\b)", re.IGNORECASE)
NUMBER = re.compile(r"\(#(\d+)\)$")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? ")


def week(time):
    """The Monday of a time's week."""
    day = review_step.parse_time(time).date()
    return (day - datetime.timedelta(days=day.weekday())).isoformat()


def window(weeks, now):
    """The first day of the table's weeks, and the day after their last. A
    Monday's report ends with the week before: its own has just begun."""
    yesterday = now.date() - datetime.timedelta(days=1)
    last = yesterday - datetime.timedelta(days=yesterday.weekday())
    return (last - datetime.timedelta(weeks=weeks - 1),
            last + datetime.timedelta(weeks=1))


def git(root, *arguments):
    return subprocess.run(["git", "-C", root, *arguments], check=True,
                          capture_output=True).stdout.decode(
                              errors="replace")


def removed(root, commit):
    """{file: [(first, last), ...]}: the lines of its parent that a commit
    changed or deleted. A submodule has none to blame."""
    found, name = collections.defaultdict(list), None
    for line in git(root, "diff", "--no-color", "--no-ext-diff", "-U0",
                    "--no-renames", "--ignore-submodules=all", f"{commit}^",
                    commit).split("\n"):
        if line.startswith("--- "):
            # git ends a name that has a space in it with a tab.
            name = (line[6:].rstrip("\t") if line.startswith("--- a/")
                    else None)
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
    said = {}  # A contested point is answered again after a later review.
    for index in range(len(loop.events)):
        said.update((loop.fix(index) or {}).get("statuses", {}))
    # What an LGTM lists are earlier rounds' points, left for the owner.
    answers = collections.Counter(
        said.get(point["label"], "no reply")
        for event in loop.events if event["kind"] != "lgtm"
        for point in event["points"] if point["severity"] in SERIOUS)
    return {"pr": data["pull"]["number"],
            "opened": data["pull"]["created_at"],
            "week": week(data["pull"]["merged_at"]),
            "rounds": sum(e["kind"] == "round" for e in loop.events),
            "answers": dict(answers)}


def reviewed(rest, number, now):
    """observe() of a pull request, or None without reading more than its
    reviews when none is the review agent's."""
    reviews = rest.get_all(f"{BASE}/pulls/{number}/reviews")
    if not any(review_step.by_review_agent(review) for review in reviews):
        return None
    return observe(review_loop.gather(rest, evidence.REPOSITORY, number,
                                      reviews), now)


def by_review_loop(record):
    """Whether a run's agent took one of the review loop's steps."""
    return (record.get("agent") in AGENTS and
            coordinator.AGENTS.get(record.get("action")) in REVIEW_LOOP)


def transcripts(rest):
    """{(run, slot): the artifacts with its transcript's name}."""
    found = collections.defaultdict(list)
    for slot in (1, 2):
        name = evidence.transcript_name(slot)
        for artifact in rest.get_all(f"{BASE}/actions/artifacts?name={name}",
                                     key="artifacts"):
            run = (artifact.get("workflow_run") or {}).get("id")
            found[run, slot].append(artifact)
    return found


def cost(rest, files):
    """The dollars a transcript reports, or None. A rate limit ends the
    report: it says nothing about the transcript."""
    try:
        return (evidence.transcript_usage(rest, files) or {}).get(
            "total_cost_usd")
    except RateLimitError:
        raise
    except evidence.UNREADABLE:
        return None


def spent(rest, log, files, limit):
    """{pull request: (dollars, whether every run's cost is known)}, from
    the newest run back until the report has made `limit` requests."""
    costs = {}
    for record in reversed(log):
        number = record.get("pr")
        if (not number or record.get("provider", "claude") != "claude" or
                record.get("outcome") in coordinator.NO_TRANSCRIPT):
            continue
        dollars = None
        if rest.requests < limit:
            dollars = cost(rest, files.get(
                (record.get("run"), record.get("slot", 1)), []))
        total, known = costs.get(number, (0, True))
        costs[number] = (total + (dollars or 0),
                         known and dollars is not None)
    return costs


def collect(rest, root, weeks, now, limit=REQUESTS):
    start, end = window(weeks, now)
    since, until = f"{start}T00:00:00Z", f"{end}T00:00:00Z"
    rows, page = [], 1
    while True:
        pulls = rest.get(f"{BASE}/pulls?state=closed&sort=updated"
                         f"&direction=desc&per_page=100&page={page}")
        for pull in pulls:
            if not since <= (pull.get("merged_at") or "") < until:
                continue
            if rest.requests >= limit:
                raise RestError(f"{weeks} weeks need more than {limit} "
                                "requests: ask for fewer weeks")
            if row := reviewed(rest, pull["number"], now):
                rows.append(row)
        if len(pulls) < 100 or pulls[-1]["updated_at"] < since:
            break
        page += 1
    everything = evidence.run_log(rest)
    log = [record for record in everything if by_review_loop(record)]
    # A pull request's runs can be older than the table's first week.
    numbers = {row["pr"] for row in rows}
    costs = spent(rest, [r for r in log if r.get("pr") in numbers],
                  transcripts(rest), limit)
    logged = everything[0]["time"] if everything else None
    for row in rows:
        if row["pr"] in costs and review_step.parse_time(
                row["opened"]) < review_step.parse_time(logged):
            costs[row["pr"]] = (costs[row["pr"]][0], False)
    return {"rows": rows, "log": log, "start": start,
            "logged": week(logged) if logged else None, "costs": costs,
            "corrected": corrected(root, since)}


def line(data, name):
    """A week's row of the table."""
    rows = [row for row in data["rows"] if row["week"] == name]
    runs = [r for r in data["log"] if r.get("outcome") != "dry-run" and
            week(r["time"]) == name]
    counts = (len(runs), sum(r.get("outcome") == STOPPED for r in runs),
              sum(r.get("outcome") in coordinator.FAILED for r in runs))
    if not data["logged"] or name < data["logged"]:
        counts = ("—",) * 3
    answers = collections.Counter()
    for row in rows:
        answers.update(row["answers"])
    costs = [data["costs"][row["pr"]] for row in rows
             if row["pr"] in data["costs"]]
    dollars = "—"
    if costs:
        mark = "" if all(known for _, known in costs) else "≥ "
        mean = sum(total for total, _ in costs) / len(costs)
        dollars = f"{mark}${mean:.2f}"
    again = sorted(row["pr"] for row in rows if data["corrected"].get(
        row["pr"]))
    return "| " + " | ".join(str(cell) for cell in (
        name, len(rows),
        f"{statistics.median(r['rounds'] for r in rows):g}" if rows else "—",
        sum(answers.values()), answers["fixed"], answers["declined"],
        answers["answered"] + answers["no reply"], dollars, *counts,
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
        "- **Cost per PR** is what the agents' transcripts report, over the "
        "pull request's whole life. ≥ means that a run's is missing, was "
        "left unread to spare GitHub's hourly limit, or is older than the "
        "run log.",
        "- **Agent runs** and the two columns after it are the review and "
        "fix agents'. — is a week before the run log, which keeps "
        f"{coordinator.LOG_DAYS} days.",
        "- **Failed** includes runs that were cancelled or out of time, that "
        "left their step where it was, or whose result GitHub could not "
        "confirm.",
        "- **Corrected later**: a later fix or revert on main changed lines "
        "that the pull request had added. A fix is known by its title, so a "
        "feature named for what it fixes counts too: read the later pull "
        "request first."]
    details = [f"- #{number}: by {', '.join(sorted(later))}"
               for number, later in sorted(data["corrected"].items())
               if number in {row["pr"] for row in data["rows"]}]
    return "\n".join(lines + ([""] + details if details else [])) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--weeks", type=int, default=6)
    parser.add_argument("--requests", type=int, default=REQUESTS,
                        help="the most GitHub requests to make")
    arguments = parser.parse_args(argv)
    if arguments.weeks < 1:
        parser.error("expected at least one week")
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        text = report(collect(Rest(), coordinator.ROOT, arguments.weeks,
                              now, arguments.requests), arguments.weeks)
    except (RestError, subprocess.CalledProcessError, ValueError,
            KeyError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(text, end="")
    coordinator.write_summary(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

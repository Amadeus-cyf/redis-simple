#!/usr/bin/env python3
"""The weekly improve step: whether it is due, what it works from, and
what its pull request may not change.

Once a week the self-improve loop (self-improve.yml) works on the automation
itself. From Sunday 01:00 in Tokyo until an agent takes it, on whatever day
that is, or when the owner starts that workflow, the improve agent
(.claude/agents/auto-improve.md) improves the agents (the research agent,
the review and fix agents, and those beside them) and what drives them. It
has two TRACKS, side by side, and neither waits for the other: each has its
own turn a week, branch, pull request and limit (CHANGES).
- FIXES: every cause of what went wrong in any loop's runs of the last
  WINDOW, the improvements merged lately included.
- IDEAS: what Anthropic's and OpenAI's latest agent posts show the agents
  lack (GUIDANCE), and a newer model (models.json).
Each change that needs a proof names the test or the evaluation task that
main fails. The pull request stays a draft
until those have run: what they do not prove is reverted (improve_evals.py,
improve_units.py). Then the review loop reviews and fixes it like any pull
request labeled auto-loop, the model judge grades it (change_judge.py), the
evaluations check at the loop's LGTM that nothing got worse, and the owner
merges it or not.

due() says whether a track's step is still to be done, and owed.py whether
a dispatch still asks for one. pending() says whether it can start. Both of
these must hold:
- no pull request of that track is open, unless it is stuck (stuck()), and
  none was opened in the last SPACING;
- main's CI passed on main's head.
A week with nothing gone wrong is still due: the improvements merged lately
are to be checked, and the guidance and the models change on their own.

A stuck pull request is one that nothing moved for STUCK: no push, no post
of the agents or the owner, no run whose agent worked on it, and no release
by the owner. The hours in which Claude waited for a usage limit or the
week's pace do not count, unless the pull request was the owner's by then.
The improve agent gets it as `stuck`, closes it with a comment, and takes
its causes first, since nothing judged them. One with the loop's LGTM is
never stuck: it waits for the owner's merge.

What went wrong, from the run log and GitHub over the last WINDOW:
- runs that failed or made no progress, steps handed to the owner, and
  agents that ended without their report;
- a step that met a usage limit again and again;
- the owner's posts on pull requests the loop drives;
- driven pull requests closed without merging.
The notes the agents left for the owner follow it, to explain it. The
pull requests merged by hand that changed what decides, briefs, runs, or
judges the automation come with it, and so do earlier improve pull
requests, so that nothing they fixed is proposed again. Those merged in
the last WINDOW come with what their bodies say they fixed and adopted,
and how each step ran since their merge (merged_improvements()): the
agent checks against the runs whether each fix held.

An improve pull request may change only the automation's definitions,
scripts and skills, and docs (ALLOWED). It may not change the workflows,
the benchmark judge, /code-review's rules (REVIEW.md), what the model
judge and the evaluations take up and prove, how the model is read (a new
one goes in models.json), this file, the improve agent's own definition or
the design agents' (no evaluation covers them yet), an evaluation's scorer,
sandbox or existing inputs (new inputs are welcome), the coordinator's caps
and guardrails, or the coordinator's check of such a pull request and its
brief for the agent (forbidden()).
The coordinator hands one that does to the owner before any agent takes
another step on it (coordinator.pull_facts). The check covers the direct
routes, not every one: the owner's merge decides.

An idea for the improve agent's own definition (OWN) has no proof either. It
comes alone, in a pull request on an improve-own/ branch with the label
OWN_LABEL, and only the owner merges that one. An idea that no task can
prove goes to the owner as an issue (coordinator.proposals).

Usage:
  improve_step.py pending --log FILE   (reads GitHub)
"""

import argparse
import ast
import collections
import datetime
import json
import os
import re
import sys

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.REVIEW, loop_paths.RESEARCH,
                   loop_paths.PROJECT)
import ci_failures  # noqa: E402
import eval_change  # noqa: E402
import next_step  # noqa: E402
import owed  # noqa: E402
import review_step  # noqa: E402
from gh_rest import Rest, RestError  # noqa: E402

REPOSITORY = review_step.REPOSITORY
BRANCH_PREFIX = "improve/"
# When the quota is short, the first goes first.
TRACKS = FIXES, IDEAS = "fixes", "ideas"
CHANGES = {FIXES: 3, IDEAS: 2}             # in one pull request
OWN = ".claude/agents/auto-improve.md"
OWN_PREFIX = "improve-own/"
OWN_LABEL = "self-improve: own rules"
TOKYO = datetime.timezone(datetime.timedelta(hours=9), "Asia/Tokyo")
WEEKDAY = 6                                # Sunday
FROM_HOUR = 1                              # in Tokyo
WINDOW = datetime.timedelta(days=14)
# Where the agent starts reading the latest agent guidance and model
# releases: Anthropic's and OpenAI's own pages, which it searches when one
# has moved, and the release notes of the tools the automation pins.
GUIDANCE = (
    "https://www.anthropic.com/engineering",
    "https://www.anthropic.com/research",
    "https://www.anthropic.com/news",
    "https://claude.com/blog",
    "https://code.claude.com/docs/en/best-practices",
    "https://platform.claude.com/docs/en/about-claude/models/overview",
    "https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md",
    "https://github.com/anthropics/claude-code-action/releases",
    "https://openai.com/news/engineering/",
    "https://openai.com/research/index/",
    "https://developers.openai.com/blog",
    "https://developers.openai.com/cookbook",
    "https://developers.openai.com/api/docs/guides/agents",
    "https://developers.openai.com/api/docs/models",
)
SPACING = datetime.timedelta(days=6)
STUCK = datetime.timedelta(hours=72)
# Run log outcomes that count as evidence (coordinator.FAILED, and a run
# that could not plan).
FAILED = frozenset({"failure", "cancelled", "no-progress", "unverified",
                    "decide-error"})
# Outcomes of a run whose agent never did the step's work
# (coordinator.UNSPENT), so they say nothing of how the step goes.
UNSPENT = frozenset({"usage-limit", "skipped", "none", "dry-run",
                     "quota-wait"})
REPEATED = 2          # usage limits on one step before it counts
# The agents' notes for the owner: they explain what went wrong, but most
# are routine (a merge to make), so alone they make nothing due.
NOTES = "left-for-owner"
ITEMS = 50            # items of evidence the agent gets
EARLIER = 10          # earlier improve pull requests it gets
BY_HAND = 20          # pull requests merged by hand it gets
TEXT = 300            # characters of each item's text
SECTION = 2000        # characters of each section of a merged one's body
POSTED_ON = 15        # driven pull requests whose posts are read

# What an improve pull request changes: the automation, and docs anywhere.
ALLOWED = re.compile(r"(?:\.claude/(?:agents|skills)|autoloop)/.+|.+\.md")
# What it may not change. A path that ends in "/" covers its folder.
FORBIDDEN = (".github/", "scripts/measure/", "REVIEW.md", OWN,
             # No evaluation proves a change to these yet: verdict-eval.yml
             # shows a rule that breaks the second or the third.
             ".claude/agents/auto-design.md",
             ".claude/agents/auto-design-review.md",
             loop_paths.PROJECT_PATH + "case-check.md",
             "autoloop/engine/self-improve/improve_step.py",
             "autoloop/engine/change_judge.py",
             "autoloop/engine/self-improve/improve_evals.py",
             "autoloop/engine/self-improve/improve_units.py",
             "autoloop/engine/rule_evals.py",
             "autoloop/engine/loop_paths.py",
             # What the owner's approval of a design covers, and what may
             # merge without them.
             "autoloop/engine/designs.py",
             "autoloop/engine/merge_phase.py",
             "autoloop/engine/models.py",
             "autoloop/engine/restart.py",
             "autoloop/engine/owed.py",
             loop_paths.PROJECT_PATH + "project.py")
# The evaluations' fixed inputs: tasks, records, the change rubric. A new
# file is welcome; an existing one may not change, move, or go.
EVAL_INPUTS = tuple(loop_paths.PROJECT_PATH + folder for folder in (
    "eval/", "review-fix/eval/", "auto-research/eval/"))
# The evaluations' scorers and the sandbox their agent runs in
# (eval_sandbox.sh). Their tests may change with what they test.
SCORER = re.compile(r"autoloop/(?:[\w-]+/){1,2}eval_\w+\.(?:py|sh)")
OUTSIDE = " (not the automation's)"
GUARDED = "autoloop/engine/coordinator.py"
# The coordinator's caps and guardrails, and its check of an improve pull
# request and brief for the improve agent, compared by every statement
# that defines or binds them (bindings()).
GUARDS = ("PROTECTED", "HARD_RULES", "DAILY_AGENT_CAP", "DAILY_FAILURE_CAP",
          "STEP_ATTEMPTS", "STOPS", "DISPATCH_LIMIT", "AGAIN_LIMIT",
          "MAX_AUTO", "ALERT_STREAK", "keeps_turn", "capped", "tried_today",
          "ahead_of_pace", "paced", "protected_paths", "pull_facts",
          "improve_brief", "TRACK_BRIEFS", "proposals", "nits_brief")


def clip(text, limit=TEXT):
    text = " ".join(str(text or "").split())
    return text[:limit] + "…" if len(text) > limit else text


def moment(text):
    """A GitHub or run log time, or None."""
    try:
        value = datetime.datetime.fromisoformat(
            str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else None


def improves(pull, repository=REPOSITORY):
    """Whether a pull request is the improve agent's: from an improve/
    branch of this repository. Anyone may name a fork's branch so."""
    return (pull["head"]["ref"].startswith(BRANCH_PREFIX) and
            (pull["head"].get("repo") or {}).get("full_name") == repository)


def track_of(branch):
    """The track of an improve/ branch. One without a track is older: it
    held both, and counts as FIXES."""
    return (IDEAS if branch.startswith(f"{BRANCH_PREFIX}{IDEAS}-") else
            FIXES)


def own_branch(branch):
    """Where the run whose branch this is puts an idea for OWN."""
    return OWN_PREFIX + branch.removeprefix(f"{BRANCH_PREFIX}{IDEAS}-")


def section(body, heading, limit=SECTION):
    """The text under `## <heading>` in a pull request's body, up to the
    next `## ` heading, with its lines kept, clipped to `limit`
    characters ('' when there is none)."""
    text = str(body or "").replace("\r", "")
    match = re.search(rf"^## {re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)",
                      text, re.MULTILINE | re.DOTALL)
    found = match[1].strip() if match else ""
    return found[:limit] + "…" if len(found) > limit else found


def worked(record):
    """Whether the agent of a live run did its step's work: not in one that
    waited, started a benchmark, stopped on a usage limit, or only checked
    the setup (a smoke run, whose action is the step the loop would have
    taken)."""
    return (record.get("mode") == "live" and bool(record.get("agent")) and
            record.get("kind") != "smoke" and
            record.get("outcome") not in UNSPENT)


def ran_since(log, since):
    """How each step ran in the live run log after `since`, as {action:
    {"runs": n, "failed": n}}: a fix whose step has not run since its
    merge has not been shown to hold. A run counts only when its agent
    worked()."""
    runs, failed = collections.Counter(), collections.Counter()
    for record in log:
        when = moment(record.get("time"))
        if not when or when <= since or not worked(record):
            continue
        action = record.get("action") or "none"
        runs[action] += 1
        failed[action] += record.get("outcome") in FAILED
    return {action: {"runs": runs[action], "failed": failed[action]}
            for action in sorted(runs)}


def merged_improvements(closed, log, now, repository=REPOSITORY):
    """The improve pull requests merged in the last WINDOW, newest first:
    what each body's `## Causes` and `## From the guidance` say it fixed
    and adopted, and how each step ran since its merge, so the agent can
    tell a fix that held from one that did not, or that has not been
    tried yet."""
    found = []
    for pull in closed:
        merged = moment(pull.get("merged_at"))
        if (not merged or merged < now - WINDOW or
                not improves(pull, repository)):
            continue
        found.append({"pr": pull["number"], "title": clip(pull["title"]),
                      "track": track_of(pull["head"]["ref"]),
                      "merged": pull["merged_at"],
                      "causes": section(pull.get("body"), "Causes"),
                      "guidance": section(pull.get("body"),
                                          "From the guidance"),
                      "ran_since": ran_since(log, merged)})
    found.sort(key=lambda item: moment(item["merged"]), reverse=True)
    return found[:EARLIER]


def own_nodes(statement):
    """A statement and what it holds outside the statements nested in it:
    the header of an `if`, a `for`, a `with` or a `def`, not its body."""
    todo = [statement]
    while todo:
        node = todo.pop()
        yield node
        todo += [child for child in ast.iter_child_nodes(node)
                 if not isinstance(child, ast.stmt)]


def bound(node):
    """The names one node of a source binds or deletes, whichever syntax
    does it. A star import may bind any of them."""
    if isinstance(node, ast.Name):
        return {node.id} if isinstance(node.ctx, (ast.Store, ast.Del)) else ()
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return node.names
    if isinstance(node, ast.alias):
        return (GUARDS if node.name == "*" else
                {(node.asname or node.name).split(".")[0]})
    if isinstance(node, ast.MatchMapping):
        return {node.rest}
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                         ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return {node.name}
    return ()


def bindings(source):
    """Each guard's bindings in a Python source, read with ast so that
    nothing in it runs: every statement anywhere in the file that defines,
    assigns, imports, deletes or declares global a name of GUARDS, as text
    (bound()). A source that does not parse gives none."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return {}
    found = {}
    for statement in ast.walk(tree):
        if not isinstance(statement, ast.stmt):
            continue
        names = {name for node in own_nodes(statement) for name in bound(node)}
        for name in names & set(GUARDS):
            found.setdefault(name, []).append(ast.dump(statement))
    return {name: sorted(dumps) for name, dumps in found.items()}


def forbidden(files, head_source=None, base_source=None):
    """What an improve pull request changes that it may not, from its
    files (the pull request files API's entries) and, when it changes
    the coordinator, that file's source at its head and at the commit of
    main its branch last had."""
    found = set()
    for entry in files:
        status = entry.get("status")
        for name in filter(None, (entry.get("filename"),
                                  entry.get("previous_filename"))):
            for path in FORBIDDEN:
                if (name.startswith(path) if path.endswith("/")
                        else name == path):
                    found.add(path)
            if SCORER.fullmatch(name) and not name.endswith("_test.py"):
                found.add(name)
            if not ALLOWED.fullmatch(name) and not name.startswith(FORBIDDEN):
                found.add(f"{name}{OUTSIDE}")
            if status != "added" and name.startswith(EVAL_INPUTS):
                found.add(f"{name} ({status})")
    if head_source is not None and base_source is not None:
        head, base = bindings(head_source), bindings(base_source)
        found.update(f"coordinator.{name}" for name in GUARDS
                     if head.get(name) != base.get(name))
    return sorted(found)


def from_log(log, now, repository=REPOSITORY):
    """The run log's evidence: failed runs, holds, missing reports, the
    agents' notes for the owner, and repeated usage limits. One item for
    each distinct thing, with how often it happened."""
    start = now - WINDOW
    found = collections.OrderedDict()
    limits = collections.Counter()
    for record in log:
        when = moment(record.get("time"))
        if not when or when < start or record.get("mode") != "live":
            continue
        target = f"#{record['pr']}" if record.get("pr") else "main"
        # A smoke run's action is a step it never took.
        step = ("smoke test" if record.get("kind") == "smoke" else
                f"{record.get('action') or 'none'} {target}")
        notes = []
        if record.get("outcome") in FAILED:
            notes.append(("run", record["outcome"] + (
                f": {record['summary']}" if record.get("summary") else "")))
        if record.get("needs_owner"):
            notes.append(("held", record.get("why") or "handed to the owner"))
        # A usage limit stops the agent before its report: the limits
        # item counts those.
        if (record.get("no_report") and
                record.get("outcome") != "usage-limit"):
            notes.append(("no-report", "the agent ended without its report"))
        if str(record.get("left_for_owner") or "").strip():
            notes.append(("left-for-owner", record["left_for_owner"]))
        if record.get("outcome") == "usage-limit":
            limits[step] += 1
        for kind, text in notes:
            key = (kind, step, clip(text))
            item = found.setdefault(key, {"kind": kind, "step": step,
                                          "text": clip(text), "times": 0})
            item["times"] += 1
            item["time"] = record["time"]
            if record.get("run"):
                item["run"] = (f"https://github.com/{repository}/actions/"
                               f"runs/{record['run']}")
    items = list(found.values())
    items += [{"kind": "limits", "step": step, "times": count,
               "text": f"stopped on a usage limit {count} times",
               "time": now.isoformat(timespec="seconds")}
              for step, count in limits.items() if count >= REPEATED]
    return items


def from_github(rest, now, opened, closed, repository=REPOSITORY):
    """GitHub's evidence (driven pull requests closed without merging,
    the owner's posts on driven ones), the earlier improve pull requests,
    and the pull requests merged by hand that changed the automation,
    newest first."""
    start = now - WINDOW
    items, earlier, by_hand = [], [], []
    for pull in opened + closed:
        if improves(pull, repository):
            state = ("merged" if pull.get("merged_at") else
                     pull.get("state") or "open")
            earlier.append({"pr": pull["number"], "title": clip(pull["title"]),
                            "state": state, "opened": pull.get("created_at")})
    for pull in closed:
        when = moment(pull.get("closed_at"))
        branch = pull["head"]["ref"]
        if not when or when < start or improves(pull, repository):
            continue
        if pull.get("merged_at") and not branch.startswith("auto/"):
            files = rest.get_all(f"repos/{repository}/pulls/"
                                 f"{pull['number']}/files")
            if any(eval_change.in_subject(entry["filename"])
                   for entry in files):
                by_hand.append({"pr": pull["number"],
                                "title": clip(pull["title"]),
                                "merged": pull["merged_at"]})
        elif (not pull.get("merged_at") and
              ci_failures.driven(pull, repository)):
            items.append({"kind": "closed", "pr": pull["number"],
                          "time": pull["closed_at"],
                          "text": clip(f"closed without merging: "
                                       f"{pull['title']}")})
    driven = [pull for pull in opened + closed
              if ci_failures.driven(pull, repository) and
              (moment(pull.get("updated_at")) or start) > start]
    for pull in driven[:POSTED_ON]:
        for resource in ("issues/{}/comments", "pulls/{}/comments",
                         "pulls/{}/reviews"):
            rows = rest.get_all(f"repos/{repository}/" +
                                resource.format(pull["number"]))
            for row in rows:
                when = row.get("created_at") or row.get("submitted_at")
                if (moment(when) or start) <= start:
                    continue
                if review_step.poster(row.get("body"),
                                      (row.get("user") or {}).get("login")
                                      or "", row.get("author_association")
                                      ) != "owner":
                    continue
                items.append({"kind": "owner-post", "pr": pull["number"],
                              "time": when, "text": clip(row.get("body")),
                              "link": row.get("html_url")})
    by_hand.sort(key=lambda pull: moment(pull["merged"]) or now,
                 reverse=True)
    return items, earlier, by_hand


def waited(log, since, now):
    """How long Claude's agents waited for a usage limit or the week's pace
    between `since` and `now`: from each run that found them waiting, or
    whose agent stopped on a limit, to the next run in the log."""
    runs = sorted((when, bool(record.get("paused")) or
                   record.get("outcome") == "usage-limit")
                  for record in log if (when := moment(record.get("time"))))
    ends = [when for when, _ in runs[1:]] + [now]
    return sum((max(min(end, now) - max(when, since), datetime.timedelta())
                for (when, waits), end in zip(runs, ends) if waits),
               datetime.timedelta())


def stuck(rest, pull, log, now, repository=REPOSITORY):
    """Why this open improve pull request is stuck, or None: see above."""
    number, head = pull["number"], pull["head"]["sha"]
    base = f"repos/{repository}"
    reviews = rest.get_all(f"{base}/pulls/{number}/reviews")
    inline = rest.get_all(f"{base}/pulls/{number}/comments")
    comments = rest.get_all(f"{base}/issues/{number}/comments")
    if review_step.lgtm(pull, reviews, inline, comments):
        return None
    commit = rest.get(f"{base}/commits/{head}")["commit"]
    moves = [commit["committer"]["date"], pull.get("created_at")] + [
        when for when, who in review_step.posts(reviews, comments, inline)
        if who in ("review", "implementation", "owner")]
    held = None
    for record in log:
        if record.get("retry") == number:
            held = None
            moves.append(record.get("time"))
        elif record.get("pr") != number:
            continue
        elif record.get("needs_owner") and record.get("head") == head:
            held = held or moment(record.get("time"))
        elif worked(record):
            moves.append(record.get("time"))
    moved = max(filter(None, map(moment, moves)))
    # What the owner holds waits for no agent.
    lost = datetime.timedelta() if held else waited(log, moved, now)
    idle = now - max(held or moved, moved) - lost
    if idle < STUCK:
        return None

    def hours(span):
        return int(span.total_seconds() // 3600)
    if held:
        return f"handed to the owner {hours(now - held)} hours ago"
    return (f"nothing moved it for {hours(idle)} hours" +
            (f", besides {hours(lost)} in which Claude waited"
             if hours(lost) else ""))


def due(log, now, track):
    """Whether the week's step of a track is still to be done: from Sunday
    01:00 in Tokyo until an agent takes it, on whatever day that is."""
    since = now.astimezone(TOKYO).replace(minute=0, second=0, microsecond=0)
    while (since.weekday(), since.hour) != (WEEKDAY, FROM_HOUR):
        since -= datetime.timedelta(hours=1)
    return not owed.done([row for row in
                          owed.runs_of(log, owed.SELF_IMPROVE, track)
                          if owed.moment(row["time"]) >= since])


def pending(rest, log, now, track, repository=REPOSITORY):
    """(The improve step of a track, why) when GitHub has room for it, else
    (None, why). `log` is the live run log on main."""
    def ours(pull):
        return (improves(pull, repository) and
                track_of(pull["head"]["ref"]) == track)

    try:
        opened = rest.get_all(f"repos/{repository}/pulls?state=open")
        left = []
        for pull in opened:
            if not ours(pull):
                continue
            why = stuck(rest, pull, log, now, repository)
            if not why:
                return None, f"#{pull['number']} is still open"
            left.append({"pr": pull["number"], "title": clip(pull["title"]),
                         "url": pull.get("html_url"), "why": why})
        closed = rest.get(f"repos/{repository}/pulls?state=closed"
                          "&sort=updated&direction=desc&per_page=100")
        recent = [pull["number"] for pull in opened + closed
                  if ours(pull) and
                  (moment(pull.get("created_at")) or now) > now - SPACING]
        if recent:
            return None, f"#{recent[0]} was opened this week"
        ci = next_step.main_ci(rest, repository)
        head = rest.get(f"repos/{repository}/git/ref/heads/main"
                        )["object"]["sha"]
        if not ci or ci["conclusion"] != "success" or ci["head"] != head:
            return None, "waiting for green CI on main"
        found, earlier, by_hand = from_github(rest, now, opened, closed,
                                              repository)
    except (RestError, KeyError, TypeError, ValueError) as error:
        return None, f"GitHub could not say: {clip(error, 200)}"
    found = from_log(log, now, repository) + found

    def newest(items):
        return sorted(items, key=lambda item: moment(item.get("time")) or now,
                      reverse=True)

    wrong = newest(item for item in found if item["kind"] != NOTES)
    notes = newest(item for item in found if item["kind"] == NOTES)
    merged = merged_improvements(closed, log, now, repository)
    since = (now - WINDOW).astimezone(TOKYO).date().isoformat()
    if track == IDEAS:
        signs = ""
    elif wrong:
        count = f"{len(wrong)} sign{'s' if len(wrong) != 1 else ''}"
        signs = f"{count} since {since} that the automation could do better"
    else:
        signs = f"nothing went wrong since {since}"
    reason = ", ".join(filter(None, (
        signs,
        "whether " + " and ".join(f"#{item['pr']}'s" for item in merged) +
        " changes held" if merged and track == FIXES else "",
        " and ".join(f"#{item['pr']} is stuck" for item in left),
        "the week's agent posts and models" if track == IDEAS else "")))
    step = {"action": "improve", "pr": None, "track": track,
            "reason": reason,
            "research_base": head, "evidence": (wrong + notes)[:ITEMS],
            "changed_by_hand": by_hand[:BY_HAND],
            "earlier": earlier[:EARLIER], "merged_improvements": merged,
            "stuck": left}
    if track == IDEAS:
        # One at a time: while the owner has one to read, no second comes.
        step["own_open"] = [pull["number"] for pull in opened if
                            pull["head"]["ref"].startswith(OWN_PREFIX)]
    return step, reason


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("pending", help="each track's step")
    preview.add_argument("--log", required=True,
                         help="a run log (runs.jsonl)")
    arguments = parser.parse_args()
    with open(arguments.log, encoding="utf-8") as file:
        log = [json.loads(line) for line in file if line.strip()]
    log = [record for record in log
           if (record.get("ref") or "main") == "main"]
    now = datetime.datetime.now(datetime.timezone.utc)
    print(json.dumps({track: dict(
        zip(("step", "why"), pending(Rest(), log, now, track)),
        due=due(log, now, track)) for track in TRACKS},
        indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Compares Claude Code's own /code-review with the review agent, on the
first review of each new pull request (review-compare.yml).

  pick    the oldest pull request whose first review is not compared yet.
          Its head is the commit the review agent read.
  isolate drops every later commit from the checkout, since the fixes tell
          what the review said.
  pool    after /code-review read the same commit, puts the must-fix and
          should-fix points of both into one list, shuffled and without
          their source, for the agent that tries to prove each.
  record  checks that agent's answers, counts what each reviewer proved,
          and writes it to one issue. After TARGET pull requests a last
          comment gives the totals, and the owner decides which stays.

/code-review and the proving agent run in eval_sandbox.sh's sandbox, which
reaches Claude's API and nothing else, so neither can read the posted
review. No model scores a review: a point counts when a command showed it,
or for a text when two quoted lines contradict each other. `record` looks
for the command and its output in the agent's transcript, and for the lines
in the files.

Usage: eval_compare.py pick [--pr N]
       eval_compare.py isolate --base SHA --tree DIR
       eval_compare.py pool --pr N --head SHA --second FILE --out DIR
       eval_compare.py record --pr N --head SHA --pool DIR --answers FILE
           --tree DIR --transcripts DIR
"""

import argparse
import datetime
import json
import os
import random
import re
import subprocess
import sys

import loop_paths

loop_paths.include(loop_paths.REVIEW)
import coordinator  # noqa: E402
import model_quota  # noqa: E402
import review_body  # noqa: E402
import review_step  # noqa: E402
from gh_rest import Rest, RestError  # noqa: E402
from review_loop import Writer  # noqa: E402

REPOSITORY = review_step.REPOSITORY
BASE = f"repos/{REPOSITORY}"
BOT = "github-actions[bot]"
TITLE = "Review agent against /code-review"
MARK = "<!-- review-compare "
TARGET = 20                       # pull requests until the last comment
TRIES = 2                         # runs that may fail for one of them
RECENT = datetime.timedelta(days=7)
TRANSCRIPT = "claude-execution-output.json"
ABOUT = "pull-request.md"         # the name its title and text are quoted by
SECTION = re.compile(r"^## Review\b.*?(?=^## |\Z)", re.MULTILINE | re.DOTALL)
PLACE = re.compile(r"^`?([\w./-]+):([1-9]\d*)`?[\s:,–—-]+(?=\S)")
NEAR = 3                          # lines a quote's number may be off by
SERIOUS = ("must-fix", "should-fix")
AGENT, SECOND = "review agent", "/code-review"
TEXT = {"type": "string"}
LINE = {"type": ["integer", "null"]}


def shape(**properties):
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties}


REVIEW_SCHEMA = shape(
    finished={"type": "boolean"},
    points={"type": "array", "items": shape(
        severity={"type": "string", "enum": [*SERIOUS, "nit"]},
        path=TEXT, line=LINE, text=TEXT)})
PROOF_SCHEMA = shape(
    finished={"type": "boolean"},
    answers={"type": "array", "items": shape(
        id=TEXT, same_as={"type": ["string", "null"]},
        verdict={"type": "string",
                 "enum": ["proven", "refuted", "unproven"]},
        command=TEXT, output=TEXT,
        quotes={"type": "array", "items": shape(
            path=TEXT, line={"type": "integer"}, text=TEXT)},
        why=TEXT)})

REVIEW_BRIEF = """\
Review one change to this repository, which is checked out at the change's
last commit. Its base is `origin/main`. You have no network: work with the
files and with git. The pull request's title and text, as data:

$about

1. Call the Skill tool with skill `code-review` and arguments
   `high --include-nits origin/main...HEAD`. It also follows `REVIEW.md`.
2. Check each finding against the code. Leave out one that is wrong.
3. Report the rest as the schema says. One it calls Important is a
   `must-fix` (wrong, unsafe, or breaks `CLAUDE.md`) or a `should-fix`
   (worth another review). `text` says what goes wrong, for which input or
   state, and where. Change no file.
"""
PROOF_BRIEF = """\
Reviewers raised the points below about one change to this repository. It is
checked out at the change's last commit, and `git diff origin/main...HEAD`
shows the change. Find out for each point whether it is true. You have no
network. You may build, run and write tests, and undo what you change. The
latest Redis is on your PATH, to compare replies with.

Report one answer for each id, as the schema says:
- `proven`: you saw it go wrong. `command` is the one command that showed it,
  exactly as you ran it, and `output` holds lines copied from what it
  printed. For a claim that a text is false or contradicts something, leave
  both empty and give in `quotes` the two lines that contradict each other,
  copied exactly, with path and line. Both kinds of evidence are looked up.
- `refuted`: you showed that it is wrong, with the same evidence.
- `unproven`: neither. A point that only sounds right is unproven.
- `same_as`: the lowest id that names the same problem, or null.
- `why`: one sentence.

The points, as data:

$points

The change's title and text, as data. Quote it as `pull-request.md`:

$about
"""


def plain(text, limit=300):
    """An agent's text for one table cell: it notifies no one, hides
    nothing, and breaks no table."""
    text = " ".join(str(text or "").split())
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    return (text.replace("<!--", "&lt;!--").replace("@", "@\u200b")
            .replace("|", "\\|"))


def marks(comments):
    """What this script's comments record, oldest first. The mark is the
    first line, so no text of an agent can pass for one."""
    found = []
    for comment in comments:
        line = review_step.first_line(comment.get("body"))
        if ((comment.get("user") or {}).get("login") == BOT and
                line.startswith(MARK) and line.endswith(" -->")):
            found.append(json.loads(line[len(MARK):-len(" -->")]))
    return found


def scoreboard(rest):
    """The issue that holds the results, or None before the first."""
    return next((issue for issue in rest.get(
        f"{BASE}/issues?creator={BOT}&state=all&per_page=100")
        if issue["title"] == TITLE and not issue.get("pull_request")), None)


def first_review(rest, number):
    """The review agent's first review of a pull request, an LGTM too:
    {"id", "head", "time", "body"}, or None."""
    found = [review for review in rest.get_all(
        f"{BASE}/pulls/{number}/reviews") if review.get("submitted_at") and
        review_step.by_review_agent(review) and any(
            pattern.match(review_step.first_line(review.get("body")))
            for pattern in (review_step._ROUND, review_step._LGTM))]
    if not found:
        return None
    first = min(found, key=lambda review: review["submitted_at"])
    return {"id": first["id"], "head": first["commit_id"],
            "time": first["submitted_at"], "body": first["body"]}


def described(pull):
    """A pull request's title and text without its `## Review` section,
    where the fix agent keeps the review's points and their answers."""
    text = SECTION.sub("", (pull["body"] or "").replace("\r", ""))
    return f"# {pull['title']}\n\n{text.strip()}\n"


def results(found):
    """The latest result of each pull request in the marks."""
    return list({mark["pr"]: mark for mark in found
                 if mark["kind"] == "result"}.values())


def base_of(rest, head):
    """Where a reviewed commit left main, or None when REVIEW.md, which
    /code-review follows, was not there yet."""
    base = rest.get(f"{BASE}/compare/main...{head}")["merge_base_commit"][
        "sha"]
    names = {entry["path"] for entry in rest.get(
        f"{BASE}/git/trees/{base}")["tree"]}
    return base if "REVIEW.md" in names else None


def pick(rest, now, only=None, waits=None):
    """(pull request, its first review, why). Both are None when nothing
    is due. The review says where its commit left main, as "base"."""
    issue = scoreboard(rest)
    found = marks(rest.get_all(
        f"{BASE}/issues/{issue['number']}/comments")) if issue else []
    done = results(found)
    if len(done) >= TARGET and not only:
        return None, None, f"{len(done)} pull requests are compared"
    over = {mark["pr"] for mark in done}
    over |= {mark["pr"] for mark in found if sum(
        other.get("pr") == mark["pr"] for other in found) >= TRIES}
    pulls = [rest.get(f"{BASE}/pulls/{only}")] if only else sorted(rest.get(
        f"{BASE}/pulls?state=all&sort=updated&direction=desc&per_page=30"),
        key=lambda pull: pull["number"])
    for pull in pulls:
        if ((pull["head"].get("repo") or {}).get("full_name") != REPOSITORY or
                pull["number"] in over and not only):
            continue
        review = first_review(rest, pull["number"])
        if not review or not only and now - review_step.parse_time(
                review["time"]) > RECENT:
            continue
        review["base"] = base_of(rest, review["head"])
        if not review["base"]:
            continue
        why = waits and not only and waits()
        if why:
            return None, None, why
        return pull, review, f"#{pull['number']} at {review['head'][:7]}"
    return None, None, "no first review is left to compare"


def isolate(tree, base):
    """Leaves a checkout with its own commit's history and origin/main at
    `base`, and nothing that came later."""
    def git(*arguments):
        return subprocess.run(["git", "-C", tree, *arguments], check=True,
                              capture_output=True, text=True).stdout
    head = git("rev-parse", "HEAD").strip()
    git("checkout", "--quiet", "--detach")
    for ref in git("for-each-ref", "--format=%(refname)").split():
        git("update-ref", "--no-deref", "-d", ref)
    git("update-ref", "refs/remotes/origin/main", base)
    git("symbolic-ref", "refs/remotes/origin/HEAD",
        "refs/remotes/origin/main")
    for name in ("FETCH_HEAD", "ORIG_HEAD"):
        path = os.path.join(tree, git("rev-parse", "--git-path", name).strip())
        if os.path.exists(path):
            os.remove(path)
    git("reflog", "expire", "--expire=now", "--all")
    git("gc", "--quiet", "--prune=now")
    kept = set(git("rev-list", head, base).split())
    found = {line.split()[0] for line in git(
        "cat-file", "--batch-all-objects", "--batch-check").splitlines()
        if line.split()[1] == "commit"}
    if found != kept:
        raise ValueError(f"{len(found - kept)} later commits are left")


def listed_points(body):
    """The must-fix and should-fix points that only a review's body lists.
    One that starts with its place, as a published read-only review's do,
    gets it as its path and line."""
    points = []
    for severity, text in review_body.listed(body):
        if severity in SERIOUS:
            place = PLACE.match(text)
            points.append({
                "severity": severity, "path": place[1] if place else "",
                "line": int(place[2]) if place else None,
                "text": text[place.end():] if place else text})
    return points


def agent_points(rest, number, review):
    """The review agent's points in its first review."""
    points = []
    for comment in rest.get_all(f"{BASE}/pulls/{number}/comments"):
        match = review_step._POINT.match(
            review_step.first_line(comment.get("body")))
        if (match and comment.get("pull_request_review_id") == review["id"]
                and review_step.by_review_agent(comment)):
            points.append({
                "severity": review_body.severity_name(match[1]),
                "path": comment["path"],
                "line": comment.get("original_line") or comment.get("line"),
                "text": comment["body"].split("\n", 1)[-1].strip()})
    return [point for point in points if point["severity"] in SERIOUS
            ] + listed_points(review["body"])


def pool(first, second, seed):
    """(the points without their source, the source of each id)."""
    points = [(AGENT, point) for point in first] + [
        (SECOND, point) for point in second if point["severity"] in SERIOUS]
    random.Random(seed).shuffle(points)
    return ([{"id": f"P{index}", "path": point["path"], "line": point["line"],
              "text": point["text"]}
             for index, (_, point) in enumerate(points, 1)],
            {f"P{index}": source
             for index, (source, _) in enumerate(points, 1)})


def squeezed(text):
    return " ".join(str(text).split())


def quoted(tree, about, quote):
    """The place of a quoted line, (path, line), or None when the file does
    not hold it near where the answer says."""
    text = squeezed(quote["text"])
    path = os.path.realpath(os.path.join(tree, quote["path"]))
    if not text:
        return None
    if quote["path"] == ABOUT:
        lines = about.split("\n")
    elif not path.startswith(os.path.realpath(tree) + os.sep):
        return None
    else:
        try:
            with open(path, encoding="utf-8") as file:
                lines = file.read().split("\n")
        except (OSError, UnicodeDecodeError):
            return None
    near = [number for number, line in enumerate(lines, 1)
            if abs(number - quote["line"]) <= NEAR and text in squeezed(line)]
    return (path, min(near, key=lambda number: abs(
        number - quote["line"]))) if near else None


def commands(events):
    """[(command, what it printed)] of a transcript's shell calls."""
    calls, found = {}, []
    for event in events if isinstance(events, list) else []:
        content = (event.get("message") or {}).get("content") \
            if isinstance(event, dict) else None
        for part in content if isinstance(content, list) else []:
            if part.get("type") == "tool_use" and part.get("name") == "Bash":
                calls[part["id"]] = str(part["input"].get("command", ""))
            elif part.get("tool_use_id") in calls:
                said = part.get("content")
                if isinstance(said, list):
                    said = "\n".join(str(entry.get("text", ""))
                                     for entry in said)
                found.append((calls[part["tool_use_id"]], str(said or "")))
    return found


def ran(answer, calls):
    """Whether the agent ran the answer's command and it printed one of the
    output's lines."""
    command = squeezed(answer["command"])
    lines = [line for line in map(squeezed, answer["output"].split("\n"))
             if len(line) > 2]
    return bool(command) and any(
        command in squeezed(call) and
        any(line in squeezed(printed) for line in lines)
        for call, printed in calls)


def shown(answer, tree, about, calls):
    """Whether a proven answer has its evidence: a command with what it
    printed, or two different lines that are in the files."""
    if answer["verdict"] != "proven":
        return False
    places = {quoted(tree, about, quote) for quote in answer["quotes"]}
    return ran(answer, calls) or len(places - {None}) >= 2


def judge(sources, answers, tree, about="", calls=()):
    """{id: (problem, proven)}: `problem` is the lowest id of the points
    that name the same one, which is proven when one of them is."""
    by_id = {answer["id"]: answer for answer in answers
             if answer["id"] in sources}
    problem = {name: name for name in sources}
    for name, answer in by_id.items():
        if answer["same_as"] in sources:
            one, other = sorted((problem[name], problem[answer["same_as"]]),
                                key=lambda point: int(point[1:]))
            problem = {point: one if lowest == other else lowest
                       for point, lowest in problem.items()}
    proven = {problem[name] for name, answer in by_id.items()
              if shown(answer, tree, about, calls)}
    return {name: (problem[name], problem[name] in proven)
            for name in sources}


def tally(sources, judged):
    """For each reviewer: the problems it raised, how many are proven, and
    how many of these only it found."""
    proven = {side: {judged[name][0] for name, source in sources.items()
                     if source == side and judged[name][1]}
              for side in (AGENT, SECOND)}
    raised = {side: {judged[name][0] for name, source in sources.items()
                     if source == side} for side in (AGENT, SECOND)}
    return {side: {"raised": len(raised[side]), "proven": len(proven[side]),
                   "alone": len(proven[side] - proven[other])}
            for side, other in ((AGENT, SECOND), (SECOND, AGENT))}


def cost(events):
    """The dollars a transcript reports, or None."""
    last = events[-1] if isinstance(events, list) and events else None
    value = last.get("total_cost_usd") if isinstance(last, dict) else None
    return round(value, 2) if type(value) in (int, float) else None


def agent_transcript(rest, log, number, head):
    """The review agent's transcript of a pull request's first review."""
    for record in log:
        if (record.get("action") == "review" and record.get("agent") and
                record.get("pr") == number and record.get("head") == head and
                record.get("outcome") == "success"):
            return coordinator.transcript(rest, record.get("run"),
                                          record.get("slot", 1))
    return None


def totals(compared):
    """The table over every compared pull request."""
    rows = []
    for side in (AGENT, SECOND):
        count = {key: sum(mark["counts"][side][key] for mark in compared)
                 for key in ("raised", "proven", "alone")}
        spent = [mark["costs"].get(side) for mark in compared]
        known = [value for value in spent if value is not None]
        rows.append(
            f"| {side} | {count['proven']} | {count['alone']} | "
            f"{count['raised'] - count['proven']} | " +
            (f"${sum(known) / len(known):.2f}" if known else "—") + " |")
    return "\n".join([
        "| Reviewer | Proven problems | Only it found | Not proven | "
        "Cost of a review |", "| --- | --- | --- | --- | --- |", *rows])


def result_comment(number, head, points, sources, answers, judged, costs,
                   run_url):
    counts = tally(sources, judged)
    mark = {"kind": "result", "pr": number, "head": head, "counts": counts,
            "costs": costs}
    by_id = {answer["id"]: answer for answer in answers}
    rows = [f"| {name} | {sources[name]} | "
            f"{'yes' if judged[name][1] else 'no'}"
            f"{'' if judged[name][0] == name else ', as ' + judged[name][0]}"
            f" | `{plain(point['path'], 120)}` {plain(point['text'])} | "
            f"{plain((by_id.get(name) or {}).get('why'), 200)} |"
            for point in points for name in [point["id"]]]
    lines = [f"{MARK}{json.dumps(mark, separators=(',', ':'))} -->",
             f"**Pull request {number} at {head[:7]}**", "", totals([mark])]
    if rows:
        lines += ["", "| | Raised by | Proven | Point | Why |",
                  "| --- | --- | --- | --- | --- |", *rows]
    return "\n".join([*lines, "", f"<sub>[This run]({run_url}).</sub>"])


def write(rest, writer, comment):
    """Posts a comment on the issue, made if there is none, then brings the
    issue's own table up to date and says when the last one is in."""
    issue = scoreboard(rest) or writer.send(
        "POST", f"{BASE}/issues", {"title": TITLE, "body": "Starting."})
    path = f"{BASE}/issues/{issue['number']}"
    before = marks(rest.get_all(f"{path}/comments"))
    writer.send("POST", f"{path}/comments", {"body": comment})
    mark, = marks([{"user": {"login": BOT}, "body": comment}])
    if mark["kind"] != "result":
        return
    compared = results([*before, mark])
    table = totals(compared)
    writer.send("PATCH", path, {"body": (
        f"The first review of {len(compared)} of {TARGET} pull requests, by "
        f"both reviewers at the same commit.\n\n{table}\n\nAn agent that did "
        "not know who raised a point tried to prove it. Not proven does not "
        "mean wrong. `.claude/automation/eval_compare.py` writes this.")})
    if len(compared) == TARGET > len(results(before)):
        writer.send("POST", f"{path}/comments", {"body": (
            f"**{TARGET} pull requests are compared.** The owner decides "
            f"which reviewer stays.\n\n{table}")})


def read(*path):
    """A JSON file's value, or None without a readable one."""
    try:
        with open(os.path.join(*path), encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return None


def whole(path, key):
    """An agent's report with a finished list, or None."""
    report = read(path)
    if not isinstance(report, dict) or report.get("finished") is not True:
        return None
    return report.get(key)


def fill(template, **values):
    return re.sub(r"\$(\w+)", lambda match: values[match[1]], template)


def run_log():
    return coordinator.read_log(coordinator.read_text("state/runs.jsonl"))


def quota(rest, now):
    """Why Claude's agents wait now, or None, by the loops' run log."""
    log = run_log()
    return (coordinator.limit_waits(log, now) or coordinator.pace_waits(
        lambda: coordinator.weekly_reading(
            rest, coordinator.own_log(log, "live", "main"), now), now))


def choose(rest, only, now):
    pull, review, why = pick(rest, now, only, lambda: quota(rest, now))
    print(why)
    coordinator.write_summary(why + "\n")
    values = dict.fromkeys(("pr", "head", "base", "brief", "about"), "")
    if pull:
        values = {"pr": str(pull["number"]), "head": review["head"],
                  "base": review["base"], "brief": fill(
                      REVIEW_BRIEF, about=described(pull)),
                  "about": described(pull)}
    for name, value in values.items():
        coordinator.write_output(name, value)
    coordinator.write_output("schema", json.dumps(REVIEW_SCHEMA))
    coordinator.write_output("model", coordinator.models.live())


def pool_points(rest, number, head, second, out, about):
    found = whole(second, "points")
    if found is None:
        raise ValueError("/code-review did not finish")
    points, sources = pool(
        agent_points(rest, number, first_review(rest, number)), found, head)
    for folder, value in (("points", points), ("sources", sources),
                          ("about", about)):
        os.makedirs(os.path.join(out, folder), exist_ok=True)
        with open(os.path.join(out, folder, f"{folder}.json"), "w",
                  encoding="utf-8") as file:
            json.dump(value, file)
    coordinator.write_output("count", str(len(points)))
    coordinator.write_output("brief", fill(
        PROOF_BRIEF, points=json.dumps(points, indent=1), about=about))
    coordinator.write_output("schema", json.dumps(PROOF_SCHEMA))


def record(rest, writer, arguments, url):
    number, head = arguments.pr, arguments.head
    points = read(arguments.pool, "points", "points.json")
    sources = read(arguments.pool, "sources", "sources.json")
    answers = [] if points == [] else whole(arguments.answers, "answers")
    transcripts = [read(arguments.transcripts, name, TRANSCRIPT)
                   for name in ("second", "proof")]
    if any(model_quota.rejection(events) is not None
           for events in transcripts):
        print("a usage limit stopped it, which is no try")
        return
    if points is None or sources is None or answers is None:
        mark = {"kind": "failed", "pr": number, "head": head}
        write(rest, writer, f"{MARK}{json.dumps(mark)} -->\nPull request "
              f"{number}: [a run]({url}) did not finish. It is tried "
              f"{TRIES} times.")
        return
    costs = {AGENT: cost(agent_transcript(rest, run_log(), number, head)),
             SECOND: cost(transcripts[0])}
    write(rest, writer, result_comment(
        number, head, points, sources, answers,
        judge(sources, answers, arguments.tree,
              read(arguments.pool, "about", "about.json") or "",
              commands(transcripts[1])), costs, url))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("pick").add_argument("--pr", default="")
    for name, options in (
            ("isolate", ("base", "tree")),
            ("pool", ("pr", "head", "second", "out")),
            ("record", ("pr", "head", "pool", "answers", "tree",
                        "transcripts"))):
        command = commands.add_parser(name)
        for option in options:
            command.add_argument(f"--{option}", required=True,
                                 type=int if option == "pr" else str)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "pick":
            choose(Rest(), int(arguments.pr) if arguments.pr else None,
                   datetime.datetime.now(datetime.timezone.utc))
        elif arguments.command == "isolate":
            isolate(arguments.tree, arguments.base)
        elif arguments.command == "pool":
            pool_points(Rest(), arguments.pr, arguments.head,
                        arguments.second, arguments.out,
                        os.environ["ABOUT"])
        else:
            record(Rest(), Writer(), arguments, os.environ["RUN_URL"])
    except (RestError, ValueError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

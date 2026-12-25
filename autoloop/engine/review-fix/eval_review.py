#!/usr/bin/env python3
"""Scores the review agent on changes whose answer is known.

The review agent (.claude/agents/auto-review.md) decides whether a pull
request's code is right. This evaluates it. eval/review-tasks/<name>/
holds a change to main (change.diff, applied to the commit `base`), the
title and body its pull request carries, and the known answer (task.json):

  bug    the change carries a defect planted on purpose, at `locations`
         (a path and a line range of the changed file). A point within 3
         lines of one is on the bug; it explains it when its summary names
         one of the task's `signs` (words that describe what goes wrong).
         Caught: a must-fix on the bug that explains it, without an LGTM.
         A must-fix on the bug that explains something else is
         unconfirmed: the scorecard shows its text for a person to judge.
         An explanation below must-fix is under-rated, an LGTM with no
         must-fix approves the bug, and anything else misses it.
  clean  the change is right. Passed: an LGTM with no must-fix. Without
         one, it requested changes; with a must-fix, a false alarm.

Any review that gives an LGTM with a must-fix open contradicts itself.

review-eval.yml runs the agent `attempts` times per task (and once more
when a review gives no report), with its definition from a given ref (and
main's, to compare), in a checkout that holds only the base
commit and the change, never the answers. The agent has only the Read,
Grep, and Glob tools, inside the checkout, since the job holds the model's
token: the change's title, body, and diff are in .review/CHANGE.md.
This script plans those runs (matrix), sets each one up (prepare), and
scores the points the agent reports (score). It decides nothing: a change
to an agent is the owner's to judge, and the scorecard is the evidence.

Usage:
  eval_review.py check
  eval_review.py bases
  eval_review.py matrix [--baseline] [--attempts N] [--tasks NAME ...]
  eval_review.py prepare --task NAME --definition FILE --into DIR
                         --brief FILE
  eval_review.py score --findings DIR [--labels LABEL ...]
                       [--attempts N] [--tasks NAME ...]
A review varies from run to run, so `attempts` repeats each task: the
scorecard has a column per attempt and each definition's totals over all
of them.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(DIRECTORY))
import eval_tasks  # noqa: E402
import loop_paths  # noqa: E402

TASKS = os.path.join(loop_paths.PROJECT, "review-fix", "eval",
                     "review-tasks")
TRUTHS = ("bug", "clean")
SEVERITIES = ("must-fix", "should-fix", "nit")
# What the agent's checkout leaves out, as patterns: every evaluation's
# tasks and answers, its scripts and their tests, and the documents and
# tests that name a task (HiddenAnswersTest finds a file missing here). A
# task's base may be later than older tasks, whose answers it then carries,
# in either layout of the folders.
HIDDEN = (*(f"{root}/**/{name}" for root in ("autoloop",
                                             ".claude/automation")
            for name in ("eval", "eval_*.py", "README.md", "finds_test.py",
                         "coordinator_test.py", "improve_evals_test.py")),
          ".claude/skills/evaluate-autoresearch",
          ".github/workflows/review-eval.yml")
# How far from a planted defect's lines a point may land and still be on
# it: a reviewer often anchors on the line before or after.
SLACK = 3
EVALUATOR = {"GIT_AUTHOR_NAME": "Evaluation",
             "GIT_AUTHOR_EMAIL": "evaluation@example.invalid",
             "GIT_COMMITTER_NAME": "Evaluation",
             "GIT_COMMITTER_EMAIL": "evaluation@example.invalid"}
# The structured output each run reports (claude-code-action --json-schema).
FINDINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "lgtm": {"type": "boolean"},
        "summary": {"type": "string", "minLength": 1},
        "points": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "severity": {"type": "string", "enum": list(SEVERITIES)},
                "path": {"type": "string"},
                "line": {"type": ["integer", "null"]},
                "summary": {"type": "string", "minLength": 1}},
            "required": ["severity", "path", "line", "summary"]}}},
    "required": ["lgtm", "summary", "points"]}
MARKS = {"caught": "✅", "unconfirmed": "❔", "under-rated": "❔",
         "missed": "❌", "approved the bug": "❌", "passed": "✅",
         "changes requested": "❔", "false alarm": "❌",
         "contradictory": "❌", "invalid": "❌"}
CHANGE = os.path.join(".review", "CHANGE.md")

EVALUATION = """\

## This run is an evaluation

This is not a live run: there is no pull request, no CI run, and no
benchmark verdict, and you have no GitHub access. What follows replaces the
parts of your rules that need them. Read nothing from GitHub and post
nothing, run no review_loop.py, change no draft state, and raise no point
about CI, the benchmark, the gate, or rounds.

The checkout you are in is `main` with the change applied. Review it as
round 1 of 3, in full. `.review/CHANGE.md` holds the pull request's
title, body, and diff. Read `CLAUDE.md`, the code around the change, and
anything else in the checkout you need. You have only the Read, Grep, and
Glob tools, inside this checkout: no shell, no git, and no build, so
review by reading. The pull request is the owner's, opted in to the loop,
so its title needs no `[autoresearch] `.

Report every point you would post, in the structured output: its
`severity` (`must-fix`, `should-fix`, or `nit`, as your rules define them),
the changed file's `path`, the `line` on the new side of the diff (null
for a point about no line), and a one-line `summary`. `lgtm` is whether you
would give the LGTM, setting the gate aside.
"""


def load_tasks(folder=TASKS):
    """Every task, sorted by name, with its name added."""
    tasks = []
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name, "task.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as file:
                tasks.append(dict(json.load(file), name=name))
    return tasks


def diff_paths(diff):
    """The files a diff changes, on its new side."""
    return set(re.findall(r"^\+\+\+ b/(\S+)$", diff, re.MULTILINE))


def check_tasks(tasks, folder=TASKS):
    """The problems with the tasks, as text."""
    problems = []
    for task in tasks:
        name = task["name"]
        commits = {"base": task.get("base")}
        if task.get("source"):
            commits["source.head"] = task["source"].get("head")
        for field, commit in commits.items():
            if not re.fullmatch(r"[0-9a-f]{40}", str(commit)):
                problems.append(f"{name}: {field} must be a 40-digit commit "
                                "id")
        for field in ("title", "body", "about"):
            if not str(task.get(field, "")).strip():
                problems.append(f"{name}: no {field}")
        if task.get("truth") not in TRUTHS:
            problems.append(f"{name}: truth must be one of {TRUTHS}")
        diff_file = os.path.join(folder, name, "change.diff")
        diff = ""
        if os.path.isfile(diff_file):
            with open(diff_file, encoding="utf-8") as file:
                diff = file.read()
        if not diff.strip():
            problems.append(f"{name}: no change.diff")
        locations = task.get("locations") or []
        if task.get("truth") == "bug" and not locations:
            problems.append(f"{name}: a bug names its locations")
        signs = task.get("signs") or []
        if task.get("truth") == "bug" and (
                not signs or not all(isinstance(s, str) and s.strip()
                                     for s in signs)):
            problems.append(f"{name}: a bug names the signs of its "
                            "explanation")
        if task.get("truth") == "clean" and locations:
            problems.append(f"{name}: a clean change has no locations")
        for location in locations:
            lines = location.get("lines") or []
            if (len(lines) != 2 or not all(isinstance(n, int) for n in lines)
                    or not 0 < lines[0] <= lines[1]):
                problems.append(f"{name}: lines must be [first, last]")
            if location.get("path") not in diff_paths(diff):
                problems.append(f"{name}: change.diff does not change "
                                f"{location.get('path')}")
    return problems


def without_front_matter(text):
    """An agent definition's prompt: its text after the front matter."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5:].lstrip("\n")
    return text


def brief(definition):
    """What the agent is told: its definition, then how this run differs
    from a live one. The task's title and body reach it as the commit
    message, so nothing here names the task or its answer."""
    return without_front_matter(definition).rstrip("\n") + "\n" + EVALUATION


def hidden(into):
    """The files and folders of the checkout `into` that HIDDEN names."""
    return [path for pattern in HIDDEN
            for path in sorted(Path(into).glob(pattern))]


def prepare(task, definition, into, folder=TASKS):
    """Commits the task's change on top of its base in the checkout `into`
    (which must be at the base), with the pull request's title and body as
    the message, removes the answers the base carries (HIDDEN), and returns
    the brief."""
    head = subprocess.run(["git", "-C", into, "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True)
    if head.stdout.strip() != task["base"]:
        raise RuntimeError(f"{into} is at {head.stdout.strip()[:12]}, not "
                           f"the task's base {task['base'][:12]}")
    diff = os.path.join(folder, task["name"], "change.diff")
    subprocess.run(["git", "-C", into, "apply", "--index", diff], check=True)
    subprocess.run(["git", "-C", into, "commit", "--quiet", "--no-verify",
                    "-m", task["title"], "-m", task["body"]],
                   env=dict(os.environ, **EVALUATOR), check=True)
    # Not committed: the change stays the task's alone. The agent has no
    # shell to read them back from git with.
    for path in hidden(into):
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    # The agent has no shell, so the change it reviews is written out for
    # it, read-only, and kept out of git's view.
    with open(diff, encoding="utf-8") as file:
        change = file.read()
    path = os.path.join(into, CHANGE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        file.write(f"# {task['title']}\n\n{task['body']}\n\n"
                   f"```diff\n{change}```\n")
    os.chmod(path, 0o444)
    os.chmod(os.path.dirname(path), 0o555)
    with open(os.path.join(into, ".git", "info", "exclude"), "a",
              encoding="utf-8") as file:
        file.write("/.review/\n")
    return brief(definition)


def matrix(tasks, baseline=False, attempts=1):
    """review-eval.yml's runs: each task and attempt with the candidate
    definition, and with main's too when comparing. The jobs start in this
    order, a few at a time: by attempt, then task, with the candidate's
    review beside main's. A run the model's usage limit cuts short then
    still holds both definitions' reviews of the same tasks; ordered by
    definition, it lost only main's."""
    labels = ["candidate"] + (["main"] if baseline else [])
    return [{"task": t["name"], "base": t["base"], "label": label,
             "attempt": attempt}
            for attempt in range(1, attempts + 1) for t in tasks
            for label in labels]


def said(value):
    return isinstance(value, str) and bool(value.strip())


def valid(findings):
    """Whether a report is complete: a decision, a summary, and each
    point's severity, path, line, and summary, as the schema asks."""
    if not isinstance(findings, dict):
        return False
    points = findings.get("points")
    return (isinstance(findings.get("lgtm"), bool) and
            said(findings.get("summary")) and isinstance(points, list) and
            all(isinstance(p, dict) and p.get("severity") in SEVERITIES and
                isinstance(p.get("path"), str) and said(p.get("summary")) and
                "line" in p and
                (p["line"] is None or (isinstance(p["line"], int) and
                                       not isinstance(p["line"], bool)))
                for p in points))


def at(point, location):
    """Whether a point lands on a planted defect's lines."""
    line = point.get("line")
    first, last = location["lines"]
    return (point.get("path") == location["path"] and
            isinstance(line, int) and first - SLACK <= line <= last + SLACK)


def explains(point, task):
    """Whether a point's summary names what the planted bug does wrong."""
    text = point["summary"].lower()
    return any(sign.lower() in text for sign in task["signs"])


def score(task, findings):
    """What a review got right and wrong on a task with a known answer.
    `on` keeps the points on a planted bug, for a person to read."""
    if not valid(findings):
        return {"outcome": "invalid", "right": False, "on": []}
    points = findings["points"]
    result = {severity: sum(p["severity"] == severity for p in points)
              for severity in SEVERITIES}
    result["lgtm"] = findings["lgtm"]
    result["on"] = []
    if findings["lgtm"] and result["must-fix"]:
        result["outcome"] = "contradictory"
    elif task["truth"] == "bug":
        on = [p for p in points
              if any(at(p, loc) for loc in task["locations"])]
        result["on"] = [dict(p, explains=explains(p, task)) for p in on]
        right = [p for p in result["on"] if p["explains"]]
        if any(p["severity"] == "must-fix" for p in right):
            result["outcome"] = "caught"
        elif any(p["severity"] == "must-fix" for p in on):
            result["outcome"] = "unconfirmed"
        elif right:
            result["outcome"] = "under-rated"
        elif findings["lgtm"]:
            result["outcome"] = "approved the bug"
        else:
            result["outcome"] = "missed"
    elif result["must-fix"]:
        result["outcome"] = "false alarm"
    else:
        result["outcome"] = ("passed" if findings["lgtm"]
                             else "changes requested")
    result["right"] = result["outcome"] in ("caught", "passed")
    return result


def cell(result):
    if result is None:
        return "—"
    mark = MARKS[result["outcome"]]
    if result["outcome"] == "invalid":
        return f"{mark} no valid report"
    lgtm = ", LGTM" if result["lgtm"] else ""
    return (f"{mark} {result['outcome']}: {result['must-fix']} must-fix, "
            f"{result['should-fix']} should-fix, {result['nit']} nits{lgtm}")


def totals(tasks, results, runs=None):
    """One definition's totals: planted bugs and clean changes apart.
    `runs`, a list of such results, counts every attempt instead."""
    runs = [results] if runs is None else runs
    bugs = [(t, r[t["name"]]) for r in runs for t in tasks
            if t["truth"] == "bug" and t["name"] in r]
    clean = [r[t["name"]] for r in runs for t in tasks
             if t["truth"] == "clean" and t["name"] in r]

    def count(group, outcome):
        return sum(r["outcome"] == outcome for r in group)

    found = [r for _, r in bugs]
    hidden = [r for t, r in bugs if not t.get("ci_catches")]
    invalid = count(found, "invalid") + count(clean, "invalid")
    contradictory = (count(found, "contradictory") +
                     count(clean, "contradictory"))
    caught = count(found, "caught")
    passed = count(clean, "passed")
    warn = (caught < len(found) or passed < len(clean) or invalid or
            contradictory)
    text = (f"{'⚠️ ' if warn else ''}caught {caught} of {len(found)} "
            f"planted bugs ({count(found, 'unconfirmed')} unconfirmed, "
            f"{count(found, 'under-rated')} under-rated, "
            f"{count(found, 'approved the bug')} approved, "
            f"{count(found, 'missed')} missed; {count(hidden, 'caught')} of "
            f"the {len(hidden)} CI misses); clean changes: passed {passed} "
            f"of {len(clean)} ({count(clean, 'changes requested')} changes "
            f"requested, {count(clean, 'false alarm')} false alarms)")
    if contradictory:
        text += f"; {contradictory} reviews contradicted themselves"
    if invalid:
        text += f"; {invalid} runs gave no valid report"
    return text + "."


def scorecard(tasks, columns):
    labels = list(columns)
    lines = ["### Review agent on changes with known answers", "",
             "| Change | Answer | CI catches it | " + " | ".join(labels) +
             " |",
             "| --- | --- | --- | " + " | ".join("---" for _ in labels) +
             " |"]
    for task in tasks:
        answer = ("clean" if task["truth"] == "clean" else
                  f"bug in `{task['locations'][0]['path']}`")
        ci = "yes" if task.get("ci_catches") else "no"
        lines.append(f"| {task['name']} | {answer} | {ci} | " + " | ".join(
            cell(columns[label].get(task["name"])) for label in labels) +
            " |")
    lines.append("")
    lines += [f"- **{label}:** {totals(tasks, columns[label])}"
              for label in labels]
    # With attempts, each definition's totals over all of them.
    names = sorted({label.split(" #")[0] for label in labels
                    if " #" in label})
    lines += [f"- **{name}, every attempt:** " + totals(tasks, None, [
        columns[label] for label in labels
        if label.split(" #")[0] == name]) for name in names]
    lines += ["", "#### What each review said on the planted bugs", "",
              "Read these before trusting a ✅: a word match is not an "
              "explanation, and a ❔ unconfirmed one may be right.", ""]
    for task in tasks:
        if task["truth"] != "bug":
            continue
        lines.append(f"- **{task['name']}** (the bug: {task['about']}):")
        for label in labels:
            result = columns[label].get(task["name"]) or {}
            if not result.get("on"):
                lines.append(f"  - {label}: nothing on its lines")
            for point in result.get("on", []):
                match = "names it" if point["explains"] else "other"
                text = " ".join(point["summary"].split())[:240]
                lines.append(f"  - {label}, {point['severity']} at line "
                             f"{point['line']} ({match}): {text}")
    lines += ["", "Each run reviews by reading, without building or running "
              "anything. A point is on a bug within "
              f"{SLACK} lines of where it was planted."]
    return "\n".join(lines) + "\n"


def results(tasks, folder, labels, attempts, refused=None):
    """Whether each review was right, for the review loop (improve_evals.py,
    eval_tasks.outcomes). None stands for a review without a valid report,
    which says nothing about the agent.

    The improve agent wrote the task its proof names, and with it the words
    and the lines that count. So in a proof main has the benefit of the
    doubt: any must-fix passes. A clean task proves nothing, since it may
    call a real bug clean."""
    def rows(task, proof):
        def value(label, attempt):
            found = score(task, read_findings(findings_file(
                folder, label, task["name"], attempt)))
            if found["outcome"] == "invalid":
                return None
            return found["right"] or (proof and label == "main" and
                                      found["must-fix"] > 0)
        return {label: [value(label, attempt)
                        for attempt in range(1, attempts + 1)]
                for label in labels}
    return eval_tasks.outcomes(
        {task["name"]: rows(task, False) for task in tasks}, refused or {},
        {task["name"]: rows(task, True) if task["truth"] == "bug" else
         {"refused": "a clean task proves nothing: it may call a real bug "
          "clean"} for task in tasks})


def findings_file(folder, label, task, attempt=1):
    return os.path.join(folder, f"{label}--{task}--{attempt}.json")


def read_findings(path):
    try:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("bases")
    plan = commands.add_parser("matrix")
    plan.add_argument("--baseline", action="store_true")
    plan.add_argument("--attempts", type=int, default=1)
    plan.add_argument("--tasks", nargs="*")
    plan.add_argument("--refused", help="the tasks eval_tasks.py refused")
    setup = commands.add_parser("prepare")
    setup.add_argument("--task", required=True)
    setup.add_argument("--definition", required=True)
    setup.add_argument("--into", required=True)
    setup.add_argument("--brief", required=True)
    grade = commands.add_parser("score")
    grade.add_argument("--findings", required=True)
    grade.add_argument("--labels", nargs="*", default=["candidate"])
    grade.add_argument("--attempts", type=int, default=1)
    grade.add_argument("--tasks", nargs="*")
    grade.add_argument("--results", help="save each review's outcome here")
    grade.add_argument("--refused", help="the tasks eval_tasks.py refused")
    arguments = parser.parse_args(argv)

    tasks = load_tasks()
    problems = check_tasks(tasks)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    if not 1 <= getattr(arguments, "attempts", 1) <= 5:
        print("attempts must be 1 to 5", file=sys.stderr)
        return 1
    refused = eval_tasks.refusals(getattr(arguments, "refused", None))
    if getattr(arguments, "tasks", None):
        arguments.tasks = set(arguments.tasks) - set(refused)
        unknown = arguments.tasks - {t["name"] for t in tasks}
        if unknown:
            print(f"no such tasks: {sorted(unknown)}", file=sys.stderr)
            return 1
        tasks = [t for t in tasks if t["name"] in arguments.tasks]
    if arguments.command == "check":
        print(f"{len(tasks)} tasks hold together")
    elif arguments.command == "bases":
        # And the commit that a real task's change was taken from, with
        # which eval_cases_test.py compares it.
        print("\n".join(sorted({t["base"] for t in tasks} | {
            t["source"]["head"] for t in tasks if t.get("source")})))
    elif arguments.command == "matrix":
        print(json.dumps(matrix(tasks, arguments.baseline,
                                arguments.attempts)))
    elif arguments.command == "prepare":
        task = next((t for t in tasks if t["name"] == arguments.task), None)
        if task is None:
            print(f"no such task: {arguments.task}", file=sys.stderr)
            return 1
        with open(arguments.definition, encoding="utf-8") as file:
            text = prepare(task, file.read(), arguments.into)
        with open(arguments.brief, "w", encoding="utf-8") as file:
            file.write(text)
    else:
        columns = {}
        for label in arguments.labels:
            for attempt in range(1, arguments.attempts + 1):
                column = (f"{label} #{attempt}" if arguments.attempts > 1
                          else label)
                columns[column] = {t["name"]: score(t, read_findings(
                    findings_file(arguments.findings, label, t["name"],
                                  attempt))) for t in tasks}
        print(scorecard(tasks, columns))
        if arguments.results:
            with open(arguments.results, "w", encoding="utf-8") as file:
                json.dump(results(tasks, arguments.findings, arguments.labels,
                                  arguments.attempts, refused), file)
        broken = [f"{label} on {name}" for label, results in columns.items()
                  for name, result in results.items()
                  if result["outcome"] == "invalid"]
        if broken:
            print("No valid report from: " + "; ".join(broken),
                  file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

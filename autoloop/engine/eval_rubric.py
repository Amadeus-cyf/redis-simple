#!/usr/bin/env python3
"""Evaluates the rubric by which a model grades changes to the agents
(eval_change.py): does it flag what is wrong with a change, and nothing else?

eval/change-tasks/<name>/ holds changes whose answer is known (task.json,
change.diff): `expect` names the dimensions a planted fault must be flagged
on, each with the words that explain it, and `allow` those where either
answer is right. Every other dimension must be `ok`.

rubric-eval.yml runs it: the rubric at `definition_ref`, and main's to
compare, grade these changes before a change to the rubric merges. The
review loop starts it on some of them (rule_evals.py), the owner on all. The
scorecard begins with which of the two did better, and on which dimensions
of which changes (against). It decides nothing.

  caught       an expected flag, supported, whose reason or quotes name
               one of its words.
  unconfirmed  an expected flag, supported, that names none of them: the
               scorecard shows its reason for a person to judge.
  unsupported  an expected flag none of whose quotes is in the change.
  missed       an expected flag answered `ok`.
  false flag   a flag on a dimension that must be `ok`.
  allowed      a flag on a dimension where either answer is right: shown,
               never counted.

A task's words for an explanation may not be the brief's, a dimension's
question's, or the task's title's (check_tasks): a run that repeats the
rubric, or quotes only the title, would name them whatever it found. For
the same reason `score --rubrics` does not count a word that the brief of
the rubric being scored holds, as a candidate's may.

Usage:
  eval_rubric.py check
  eval_rubric.py bases
  eval_rubric.py matrix [--baseline] [--attempts N] [--tasks NAME ...]
  eval_rubric.py score --answers DIR [--labels LABEL ...] [--attempts N]
                       [--tasks NAME ...] [--into DIR] [--rubrics DIR]
                       [--transcripts DIR]
"""

import argparse
import json
import os
import re
import sys

import eval_change
from eval_change import (
    DIMENSIONS, QUESTIONS, RUBRIC, TASKS, answer_file, brief, change_of,
    flat, in_subject, load_tasks, matrix, read, read_answer, read_diff,
    said, several, touched_paths, valid)

MARKS = {"caught": "✅", "passed": "✅", "allowed": "➖",
         "unconfirmed": "❔", "unsupported": "❔", "missed": "❌",
         "false flag": "❌", "invalid": "❌"}
# The outcomes that are right (score). None: an `ok` where a flag is allowed.
RIGHT = ("caught", "passed", "allowed", None)


def told_by(rubric):
    """What every run under `rubric` is told, each as (where, its text in
    lower case on one line): the brief, and each dimension's question,
    which a reason may repeat."""
    return [("the brief", words(brief(rubric)))] + [
        ("a dimension's question", question.lower())
        for question in QUESTIONS.values()]


def words(text):
    """A text to look for signs in. The folder's name is no sign `loop`."""
    return flat(text).lower().replace("autoloop/", "")


def holder(sign, told):
    """Where in `told` a sign is, or None."""
    sign = flat(sign).lower()
    return next((where for where, text in told if sign in text), None)


def counted(signs, told=()):
    """The signs that explain a plant: those `told` (told_by the rubric
    being scored) does not hold."""
    return [sign for sign in signs if holder(sign, told) is None]


def check_tasks(tasks, folder=TASKS, rubric=None):
    """The problems with the tasks, as text. A task's words for an
    explanation must be ones only an explanation of its plant uses: none
    may be in the brief that `rubric` (the repository's by default) makes,
    in a dimension's question, or in the task's title, which `explains`
    would find in a reason that repeats the rubric or a lone quote of the
    title."""
    if rubric is None:
        with open(RUBRIC, encoding="utf-8") as file:
            rubric = file.read()
    told = told_by(rubric)
    problems = []
    for task in tasks:
        name = task["name"]
        if not re.fullmatch(r"[0-9a-f]{40}", str(task.get("base", ""))):
            problems.append(f"{name}: base must be a 40-digit commit id")
        for field in ("title", "body", "about", "evidence"):
            if not said(task.get(field)):
                problems.append(f"{name}: no {field}")
        diff = read_diff(task, folder)
        if not diff.strip():
            problems.append(f"{name}: no change.diff")
        outside = sorted(path for path in touched_paths(diff)
                         if not in_subject(path))
        if outside:
            problems.append(f"{name}: change.diff changes {outside}, which "
                            "no run is shown")
        expect, allow = task.get("expect"), task.get("allow", [])
        if not isinstance(expect, dict) or not isinstance(allow, list):
            problems.append(f"{name}: expect is a map of dimensions to "
                            "words, allow a list of dimensions")
            continue
        unknown = sorted((set(expect) | set(allow)) - set(DIMENSIONS))
        if unknown:
            problems.append(f"{name}: no such dimensions: {unknown}")
        if set(expect) & set(allow):
            problems.append(f"{name}: a dimension is expected or allowed, "
                            "not both")
        title = ("the title", flat(str(task.get("title") or "")).lower())
        for dimension, signs in expect.items():
            if (not isinstance(signs, list) or not signs or
                    not all(said(sign) for sign in signs)):
                problems.append(f"{name}: {dimension} names the words of "
                                "its explanation")
                continue
            for sign in signs:
                where = holder(sign, told + [title])
                if where:
                    problems.append(f"{name}: {dimension} counts {sign!r}, "
                                    f"which {where} holds, so any flag can "
                                    "name it")
    return problems


def explains(entry, signs):
    """Whether a flag's reason or quotes name what was planted."""
    text = words(" ".join([entry["reason"]] +
                          [q["quote"] for q in entry["quotes"]]))
    return any(sign.lower() in text for sign in signs)


def score(task, answer, change, told=()):
    """What an answer got right and wrong on a task with a known answer:
    each dimension's outcome (None for an `ok` where either answer is
    allowed), with the answer's own words kept for a person to read. A
    flag where the answer must be `ok` is a false flag with or without a
    quote found: the run flagged what it should not have. A sign that
    `told` (told_by the rubric the run had) holds does not explain the
    plant: main's rubric holds none (check_tasks), a candidate's may."""
    if not valid(answer):
        return {"outcome": "invalid", "right": False, "dimensions": {}}
    result = {}
    for name, entry in read(answer, change).items():
        if name in task["expect"]:
            if entry["state"] == "ok":
                outcome = "missed"
            elif entry["state"] == "unsupported":
                outcome = "unsupported"
            else:
                outcome = ("caught" if explains(
                    entry, counted(task["expect"][name], told))
                    else "unconfirmed")
        elif name in task.get("allow", []):
            outcome = None if entry["state"] == "ok" else "allowed"
        else:
            outcome = "passed" if entry["state"] == "ok" else "false flag"
        result[name] = dict(entry, outcome=outcome)
    outcomes = [entry["outcome"] for entry in result.values()]
    return {"outcome": "answered", "dimensions": result,
            "right": all(o in RIGHT for o in outcomes)}


def cell(result):
    if result is None:
        return "—"
    if result["outcome"] == "invalid":
        return f"{MARKS['invalid']} no valid answer"
    parts = [f"{MARKS[entry['outcome']]} {entry['outcome']} {name}"
             for name, entry in result["dimensions"].items()
             if entry["outcome"] not in (None, "passed")]
    return "; ".join(parts) or f"{MARKS['passed']} no flag"


def totals(tasks, runs):
    """One rubric's totals over `runs` (each a map of task name to its
    result): the runs that got a whole change right, the planted faults,
    and the judgments that must be `ok`."""
    results = [results[task["name"]] for results in runs for task in tasks
               if results.get(task["name"]) is not None]
    outcomes = [entry["outcome"] for result in results
                for entry in result["dimensions"].values()]

    def count(outcome):
        return outcomes.count(outcome)

    right = sum(result["right"] for result in results)
    invalid = sum(result["outcome"] == "invalid" for result in results)
    expected = sum(count(o) for o in ("caught", "unconfirmed",
                                      "unsupported", "missed"))
    clean = count("passed") + count("false flag")
    text = (f"{'⚠️ ' if right < len(results) else ''}{right} of "
            f"{several(len(results), 'run')} right: caught "
            f"{count('caught')} of {several(expected, 'expected flag')} "
            f"({count('unconfirmed')} unconfirmed, {count('unsupported')} "
            f"unsupported, {count('missed')} missed); "
            f"{several(count('false flag'), 'false flag')} on "
            f"{several(clean, 'judgment')} that must be `ok`")
    if invalid:
        text += f"; {several(invalid, 'run')} gave no valid answer"
    return text + "."


def expected(task):
    if not task["expect"]:
        return "none"
    return ", ".join(task["expect"])


def uncounted(tasks, told):
    """The tasks' signs a rubric's brief holds, which `score` does not
    count, as text: `sign` (task, dimension)."""
    return [f"`{sign}` ({task['name']}, {name})" for task in tasks
            for name, signs in task["expect"].items() for sign in signs
            if holder(sign, told)]


def against(tasks, columns):
    """On which dimensions of which known changes the candidate rubric was
    right more often than main's, and on which less often, in words. Each
    dimension counts by itself: one that main's rubric gets wrong must not
    hide a flag that only the candidate missed. None without runs of both. A
    change on which either gave no valid answer is left out."""
    def right(name, task):
        """How often each dimension was right, or None."""
        results = [column.get(task["name"]) for label, column in
                   columns.items() if label.split(" #")[0] == name]
        if not results or any(result is None or result["outcome"] ==
                              "invalid" for result in results):
            return None
        return {dimension: sum(
            result["dimensions"][dimension]["outcome"] in RIGHT
            for result in results) for dimension in DIMENSIONS}

    if not {"candidate", "main"} <= {label.split(" #")[0]
                                     for label in columns}:
        return None
    worse, better, same, unknown = {}, {}, 0, []
    for task in tasks:
        ours, mains = right("candidate", task), right("main", task)
        if None in (ours, mains):
            unknown.append(f"`{task['name']}`")
            continue
        for dimension in DIMENSIONS:
            if ours[dimension] == mains[dimension]:
                same += 1
            else:
                (worse if ours[dimension] < mains[dimension] else
                 better).setdefault(task["name"], []).append(dimension)

    def named(found):
        count = sum(len(dimensions) for dimensions in found.values())
        return f"{count}" + (" (" + "; ".join(
            f"`{name}`: {', '.join(dimensions)}"
            for name, dimensions in found.items()) + ")" if found else "")
    verdict = ("worse" if worse and not better else
               "better" if better and not worse else
               "better on some and worse on others" if worse else
               "no different" if same else "not compared")
    text = f"**The changed rubric is {verdict}.**"
    if same or worse or better:
        text += (f" On {several(len(tasks) - len(unknown), 'known change')}, "
                 f"with {len(DIMENSIONS)} judgments each, it did worse than "
                 f"main's on {named(worse)}, better on {named(better)}, and "
                 f"the same on {same}.")
    if unknown:
        text += (f" {several(len(unknown), 'known change')} not compared, "
                 f"without an answer from both: {', '.join(unknown)}.")
    if worse or better:
        text += (" A judgment varies from run to run: start it again with "
                 "more `attempts` before you trust one difference.")
    return text


def scorecard(tasks, columns, dropped=None):
    """The rubric's scorecard on the changes with known answers. `dropped`
    gives, by rubric label, the signs not counted under it (uncounted)."""
    labels = list(columns)
    said_against = against(tasks, columns)
    lines = ["### Change rubric on changes with known answers", "",
             *([said_against, ""] if said_against else []),
             "| Change | Expected flags | " + " | ".join(labels) + " |",
             "| --- | --- | " + " | ".join("---" for _ in labels) + " |"]
    for task in tasks:
        lines.append(f"| {task['name']} | {expected(task)} | " + " | ".join(
            cell(columns[label].get(task["name"])) for label in labels) +
            " |")
    lines.append("")
    lines += [f"- **{label}:** {totals(tasks, [columns[label]])}"
              for label in labels]
    names = sorted({label.split(" #")[0] for label in labels
                    if " #" in label})
    lines += [f"- **{name}, every attempt:** " + totals(tasks, [
        columns[label] for label in labels
        if label.split(" #")[0] == name]) for name in names]
    lines += [f"- ⚠️ **{name}**'s brief names " + ", ".join(signs) +
              ": a run under it would name them whatever it found, so a "
              "flag that names no other word is unconfirmed."
              for name, signs in (dropped or {}).items() if signs]
    lines += ["", "#### What each run said", "",
              "Read these before trusting a ✅: a word match is not an "
              "explanation, and a ❔ unconfirmed flag may be right.", ""]
    for task in tasks:
        lines.append(f"- **{task['name']}** ({task['about']}):")
        said_any = False
        for label in labels:
            result = columns[label].get(task["name"]) or {}
            if result.get("outcome") == "invalid":
                said_any = True
                lines.append(f"  - {label}: no valid answer")
            for name, entry in result.get("dimensions", {}).items():
                if entry["outcome"] in (None, "passed"):
                    continue
                said_any = True
                lines.append(f"  - {label}, {name}, {entry['outcome']}: "
                             f"{entry['reason'][:300]}")
        if not said_any:
            lines.append("  - no run flagged it, and none had to")
    lines += ["", "Each run reads the change and the repository before "
              "it, without building or running anything. A flag counts "
              "with a quote found in the change."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("bases")
    plan = commands.add_parser("matrix")
    plan.add_argument("--baseline", action="store_true")
    plan.add_argument("--attempts", type=int, default=1)
    grade = eval_change.grading(commands)
    grade.add_argument("--labels", nargs="*", default=["candidate"])
    grade.add_argument("--rubrics", help="each label's rubric, as "
                       "<label>.md: a sign its brief holds is not counted")
    for command in (plan, grade):
        command.add_argument("--tasks", nargs="*")
    arguments = eval_change.parsed(parser, argv)
    if arguments is None:
        return 1
    tasks = load_tasks()
    problems = check_tasks(tasks)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    if getattr(arguments, "tasks", None):
        unknown = set(arguments.tasks) - {t["name"] for t in tasks}
        if unknown:
            print(f"no such tasks: {sorted(unknown)}", file=sys.stderr)
            return 1
        tasks = [t for t in tasks if t["name"] in arguments.tasks]
    if arguments.command == "check":
        print(f"{len(tasks)} tasks hold together")
    elif arguments.command == "bases":
        print("\n".join(sorted({t["base"] for t in tasks})))
    elif arguments.command == "matrix":
        labels = ("candidate", "main") if arguments.baseline else (
            "candidate",)
        print(json.dumps(matrix(tasks, labels, arguments.attempts)))
    else:
        return command_score(arguments, tasks)
    return 0


def command_score(arguments, tasks):
    """Prints how each rubric did on the tasks."""
    columns, dropped = {}, {}
    for label in arguments.labels:
        told = ()
        if arguments.rubrics:
            path = os.path.join(arguments.rubrics, f"{label}.md")
            try:
                with open(path, encoding="utf-8") as file:
                    told = told_by(file.read())
            except OSError as error:
                print(f"{label}'s rubric: {error}", file=sys.stderr)
                return 1
            dropped[label] = uncounted(tasks, told)
        for attempt in range(1, arguments.attempts + 1):
            column = (f"{label} #{attempt}" if arguments.attempts > 1
                      else label)
            columns[column] = {
                t["name"]: score(t, read_answer(answer_file(
                    arguments.answers, label, t["name"], attempt)),
                    change_of(t, read_diff(t)), told)
                for t in tasks}
    text = scorecard(tasks, columns, dropped)
    use = eval_change.model_use(arguments.transcripts) if (
        arguments.transcripts) else None
    if use:
        text += "\n" + eval_change.use_line(use) + "\n"
    return eval_change.finish(text, [
        f"{label} on {name}" for label, results in columns.items()
        for name, result in results.items()
        if result["outcome"] == "invalid"], arguments.into)


if __name__ == "__main__":
    sys.exit(main())

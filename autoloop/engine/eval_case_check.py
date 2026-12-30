#!/usr/bin/env python3
"""Scores the agent that checks new evaluation tasks (case-check.md), which
tries to prove each one wrong before it counts (eval_hidden_write.py doubt),
on tasks that are right or wrong for a known reason.

Its cases (eval/check-tasks.json) come in one batch for each agent whose
tasks it reads. Each is a public task: `right` as it is, or `wrong` after a
change to its fields (`set`) that breaks one thing. `add` gives it what the
format asks of a new task and the public one lacks.

Scripts alone judge: the verdict is the known one, and the command that it
cites was run and printed what it says. These cases never go through the
checker themselves.

case-check-eval.yml runs it (verdict-eval.yml): by hand, or once for each
version of a pull request's change to the rules (rule_evals.py). It decides
nothing.

Usage:
  eval_case_check.py check
  eval_case_check.py plan --candidate COMMIT --into DIR
                          [--baseline] [--attempts N] [--tasks NAME ...]
  eval_case_check.py prepare --task NAME --definition FILE
                             --inputs DIR --into DIR
  eval_case_check.py score --runs DIR
"""

import collections
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

import eval_designs
import eval_edits
import eval_common as common
import eval_hidden as hidden
import eval_hidden_write as write
import eval_transcript
import eval_verdicts as shared
import loop_paths
from eval_cases import HOMES
from eval_designs import document
from eval_transcript import squeezed
from eval_verdicts import LABELS, MARKS, plain, read, runs_in

RULES = loop_paths.PROJECT_PATH + "case-check.md"
CHECKS = Path(loop_paths.PROJECT) / "eval" / "check-tasks.json"
CHECK_RUN = """
This run is an evaluation of you. The repository is a single commit here,
which every task's `base` names, without the public tasks: leave out what
needs them.
"""


def given(agent, name):
    """A public task as it is."""
    path = HOMES[agent] / name
    return (read(path / "task.json") if agent in write.FOLDERS else
            {"base": eval_edits.BASE} | read(f"{path}.json"))


def batch(agent, folder=None):
    """[(its name in the run, the case, the task as the checker gets it,
    {the other file of its folder: text})] of one agent's cases. The names
    say nothing, and nor does their order."""
    cases = read(folder or CHECKS)[agent]
    found = []
    for number, name in enumerate(sorted(cases, key=common.digest), 1):
        case = cases[name]
        path, files = HOMES[agent] / case["from"], {}
        task = given(agent, case["from"])
        if agent == "review":
            files["change.diff"] = (path / "change.diff").read_text()
        if agent == "design-review":
            # A plant or a commit would tell the checker what is wrong.
            files[eval_designs.TEXT] = document(case["from"], task)
            task.pop("document", None)
            for index, flaw in enumerate(task["flaws"], 1):
                flaw.pop("plant", None)
                # The label of the point that found it: nobody found a
                # planted one.
                flaw.setdefault("point", f"1.{index}")
        task.update(case.get("add", {}))
        for field, value in case.get("set", {}).items():
            task[field] = value
            if value is None:
                del task[field]
        found.append((f"case-{number}", dict(case, name=name), task, files))
    return found


def put_batch(agent, rows, root):
    """Writes the tasks of a batch as their writer would have."""
    for name, _, task, files in rows:
        path = write.folder_of(root, agent, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if files:
            path.mkdir()
            for file, text in files.items():
                (path / file).write_text(text)
            path = path / "task.json"
        path.write_text(json.dumps(task, indent=1, ensure_ascii=False))


def problems():
    """What is wrong with the cases, as text."""
    return [f"{agent}: {text}" for agent in read(CHECKS)
            for text in batch_problems(agent)]


def batch_problems(agent):
    """What is wrong with one agent's batch. Each task has to pass the
    scripts that a new one passes (eval_hidden_write.fault, but for its
    likeness to the public one), or it would never have reached the checker,
    which could refuse it for its form."""
    rows, found = batch(agent), []
    if len({task["base"] for _, _, task, _ in rows}) != 1:
        found.append("a batch needs one base")
    if {case["verdict"] for _, case, _, _ in rows} != {"right", "wrong"}:
        found.append("a batch needs right and wrong tasks")
    if len({case["from"] for _, case, _, _ in rows}) != len(rows):
        found.append("two of its tasks come from one")
    for _, case, _, _ in rows:
        if bool(case.get("set")) != (case["verdict"] == "wrong") or not case[
                "about"].strip():
            found.append(f"{case['name']}: a wrong task needs `set`, a right "
                         "one none, and each an `about`")
        if set(case.get("add", ())) & set(given(agent, case["from"])):
            found.append(f"{case['name']}: `add` changes what the public task "
                         "has")
    names = {name: case["name"] for name, case, _, _ in rows}
    with tempfile.TemporaryDirectory() as folder:
        put_batch(agent, rows, folder)
        if agent == "design-review":
            root = Path(folder) / agent
            said = [f"{name}: {text}" for name, task in
                    eval_designs.designs(root).items()
                    for text in (*eval_designs.faults(name, task, root), *(
                        f"the flaw {flaw.get('name')!r} needs a point"
                        for flaw in task["flaws"]
                        if not isinstance(flaw.get("point"), str)))]
        else:
            said = hidden.problems(agent, Path(folder))
    return found + [re.sub(r"^case-\d+", lambda match: names[match[0]], text)
                    for text in said]


def tasks():
    """{batch: the commit it runs on}"""
    return {name: batch(name)[0][2]["base"] for name in read(CHECKS)}


def plan(arguments):
    shared.plan(arguments, RULES, tasks(), write.DOUBTED,
                lambda name, folder: put_batch(name, batch(name), folder))


def prepare(arguments):
    """Sets one run up in a checkout of its base, and gives its brief."""
    into, rules = Path(arguments.into), Path(arguments.definition).read_text()
    base = shared.alone(into)
    found = into / "new-tasks"
    shutil.copytree(Path(arguments.inputs) / "cases" / arguments.task, found)
    for path in found.rglob("*.json"):
        path.write_text(json.dumps(read(path) | {"base": base}, indent=1,
                                   ensure_ascii=False) + "\n")
    common.output("text", write.checking(arguments.task, rules) + CHECK_RUN)


def grade_batch(agent, folder):
    """{case: (whether the verdict is the known one and shown, the agent's
    own words)}, or None when the run gave no answer. A run without a report
    was stopped, by a usage limit or its time: the verdict of a case that it
    had not reached is None, and says nothing of its rules."""
    said = write.verdicts(folder)
    events = common.read(folder / eval_transcript.FILE)
    if not said or not events:          # the transcript shows what it ran
        return None
    stopped = not isinstance(eval_transcript.report(events), dict)
    found = {}
    for name, case, _, _ in batch(agent):
        if stopped and name not in said:
            found[case["name"]] = None, ""
            continue
        row, ran = said.get(name, ({}, False))
        found[case["name"]] = (
            row.get("verdict") == case["verdict"] and ran,
            f"{row.get('verdict', 'no answer')}"
            f"{'' if ran else ', and did not run its command'}: "
            f"{squeezed(row.get('why', ''))}")
    return found


def score_batches(runs):
    """The scorecard of the checker's verdicts, as text."""
    rows, words = {}, []
    totals = collections.defaultdict(collections.Counter)
    for (label, name, attempt), folder in runs.items():
        column, found = f"{label} {attempt}", grade_batch(name, folder)
        if found is None:
            words.append(f"- `{name}`, {column}: not counted, it left no "
                         "answer or no transcript.")
            totals[label]["without a result"] += 1
            continue
        if missing := sum(good is None for good, _ in found.values()):
            words.append(f"- `{name}`, {column}: the run was stopped before "
                         f"it had answered for {missing} of {len(found)} "
                         "tasks. They are not counted.")
            totals[label]["not reached"] += missing
        known = {case["name"]: case["verdict"] for _, case, _, _ in
                 batch(name)}
        for case, (good, why) in found.items():
            cells = rows.setdefault(f"{name}: {case} ({known[case]})", {})
            if good is None:
                continue
            cells[column] = MARKS[good]
            totals[label][known[case], good] += 1
            if not good:
                words.append(f"- `{case}`, {column}: {plain(why)}")
    head = [f"- **{label}:** " + ", ".join(
        [f"{count[verdict, True]} of "
         f"{count[verdict, True] + count[verdict, False]} {verdict} tasks "
         f"{done}" for verdict, done in (("wrong", "refused"),
                                         ("right", "kept"))] +
        ([f"{count['not reached']} tasks not reached"]
         if count["not reached"] else []) +
        ([f"{count['without a result']} runs without a result"]
         if count["without a result"] else []))
        for label in LABELS if (count := totals.get(label))]
    return head, rows, words


def scorecard(runs):
    return shared.scorecard(runs, *score_batches(runs))


def score(arguments):
    print(scorecard(runs_in(arguments.runs)))


def check(_):
    return shared.told(problems(), f"{sum(map(len, read(CHECKS).values()))} "
                       "tasks hold together")


def main(argv=None):
    return shared.main(__doc__, (check, plan, prepare, score), argv)


if __name__ == "__main__":
    sys.exit(main())

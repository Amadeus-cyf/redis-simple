#!/usr/bin/env python3
"""What the evaluations of the two agents that judge others' work share.

  eval_case_check.py     the agent that checks new evaluation tasks
  eval_design_review.py  the agent that reviews designs

Each has its own cases, scoring and workflow. From here they take the plan of
the runs, a checkout of one commit that holds no answer, what a run left, the
scorecard's table and the command line. verdict-eval.yml runs either one.
"""

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

import eval_common as common
from eval_transcript import squeezed
import loop_paths

loop_paths.include(loop_paths.REVIEW)
import eval_review  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
LABELS = ("candidate", "main")
MARKS = {"found": "✅", "under-rated": "❔", "missed": "❌", True: "✅",
         False: "❌"}
# The commands, with what each needs.
OPTIONS = {"check": (), "bases": (), "plan": ("candidate", "into"),
           "prepare": ("task", "definition", "inputs", "into"),
           "ask": ("runs", "into"), "exam": ("asked", "answers"),
           "score": ("runs",)}


def read(path):
    return json.loads(Path(path).read_text())


def chosen(arguments, known):
    """The tasks to run, of the `known` ones."""
    names = arguments.tasks or list(known)
    if set(names) - set(known):
        raise SystemExit(f"no such task: {sorted(set(names) - set(known))}")
    return names


def labels_of(arguments):
    return LABELS if arguments.baseline else LABELS[:1]


def plan(arguments, rules, known, schema, put):
    """Writes what the runs need, without an answer: both versions of the
    file `rules`, and each case as the agent will find it (`put`). `known`
    is {task: the commit it runs on}, `schema` that of the agent's report."""
    names, into = chosen(arguments, known), Path(arguments.into)
    (into / "rules").mkdir(parents=True)
    for label, version in zip(LABELS, (arguments.candidate, "HEAD")):
        (into / "rules" / f"{label}.md").write_text(subprocess.run(
            ["git", "show", f"{version}:{rules}"], cwd=ROOT, check=True,
            capture_output=True, text=True).stdout)
    for name in names:
        folder = into / "cases" / name
        folder.mkdir(parents=True)
        put(name, folder)
    common.output("matrix", json.dumps([
        {"label": label, "task": name, "attempt": attempt,
         "base": known[name]}
        for name in names for label in labels_of(arguments)
        for attempt in range(1, arguments.attempts + 1)]))
    common.output("schema", json.dumps(schema, separators=(",", ":")))


def commit(into, *message):
    subprocess.run(["git", "add", "--all", "--force"], cwd=into, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "--no-verify",
         *(part for text in message for part in ("-m", text))], cwd=into,
        env=dict(os.environ, **eval_review.EVALUATOR), check=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=into, check=True,
                          capture_output=True, text=True).stdout.strip()


def alone(into):
    """Makes the checkout one commit, without history and without what holds
    an evaluation's answers: the agent has a shell. Returns the commit."""
    for path in [*eval_review.hidden(into), *Path(into).rglob(".git")]:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main"],
                   cwd=into, check=True)
    base = commit(into, "The repository")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", base],
                   cwd=into, check=True)
    return base


def runs_in(folder):
    """{(label, task, attempt): its folder}"""
    found = {}
    for path in sorted(Path(folder).glob("*--*--*")):
        label, task, attempt = path.name.split("--")
        found[label, task, int(attempt)] = path
    return found


def plain(text, longest=300):
    """A model's words, for one cell of a table."""
    text = squeezed(text).replace("|", "/").replace("<", "‹").replace(
        "@", "@​")
    return text if len(text) <= longest else text[:longest - 1] + "…"


def table(rows, columns):
    """`rows` maps a name to {run's column: its mark}."""
    lines = ["| Case | " + " | ".join(columns) + " |",
             "| --- |" + " --- |" * len(columns)]
    return lines + [f"| {name} | " + " | ".join(
        cells.get(column, "➖") for column in columns) + " |"
        for name, cells in rows.items()]


def scorecard(runs, head, rows, words):
    """What an evaluation says of its runs, as text."""
    if not runs:
        return "No run left anything to score."
    columns = [f"{label} {attempt}" for label, attempt in sorted(
        {(label, attempt) for label, _, attempt in runs})]
    return "\n".join([*head, "", *table(rows, columns),
                      *([""] + words if words else [])])


def told(found, fine):
    """Prints what `check` found, or `fine`. Returns the exit code."""
    print("\n".join(found) or fine)
    return int(bool(found))


def main(about, runs, argv=None):
    """The command line of an evaluation, whose commands are `runs`."""
    parser = argparse.ArgumentParser(description=about.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    names = [run.__name__ for run in runs]
    for name, run in zip(names, runs):
        command = commands.add_parser(name)
        command.set_defaults(run=run)
        for option in OPTIONS[name]:
            command.add_argument(f"--{option}", required=True)
        if name == "plan":
            command.add_argument("--baseline", action="store_true")
            command.add_argument("--attempts", type=int, default=1)
            command.add_argument("--tasks", nargs="*")
        if name == "score" and "ask" in names:
            command.add_argument("--asked")
            command.add_argument("--answers")
    arguments = parser.parse_args(argv)
    return arguments.run(arguments) or 0

#!/usr/bin/env python3
"""Has an agent write the hidden check's tasks, where no session of the
owner's can see them.

Whoever writes the agents' definitions must not know the hidden tasks, and
that may be a session on the owner's machine. So nobody writes them by hand:
hidden-write.yml runs in the private repository that keeps them, and every
earlier task there is replaced.

  brief   what the writer is asked for one agent, in eval_sandbox.sh
  vet     scripts drop a task that does not hold together, is like a public
          one, or whose checks do not fail on the broken files and pass on
          the good ones
  doubt   another agent, in the sandbox too, tries to prove each planted bug
          with a command, and to find one in each clean change. It answers
          for each fix and research task whether its brief has one right
          answer
  keep    takes the tasks that are left, or fails when they are too few, and
          notes where they were written (eval_hidden.exposed)

The logs name no task: a log is easier to come by than a file.

Usage (HIDDEN_HOME and this file as in eval_hidden.py):
  eval_hidden_write.py brief --agent A [--count N]
  eval_hidden_write.py check --agent A --new DIR
  eval_hidden_write.py vet --agent A --new DIR --source DIR
  eval_hidden_write.py doubt --agent A --new DIR
  eval_hidden_write.py keep --written DIR --answers DIR [--least N]
"""

import argparse
import collections
import json
import os
import shutil
import string
import subprocess
import sys
from pathlib import Path

import eval_hidden as hidden
import eval_edits
import eval_review
import eval_transcript
import models

COUNTS = {"review": 24, "fix": 12, "research": 8}
# With fewer left, the old tasks stay.
LEAST = {"review": 15, "fix": 7, "research": 5}
PUBLIC_TASKS = {
    "review": ("review-fix/eval/review-tasks",),
    "fix": ("review-fix/eval/edit-tasks", "auto-research/eval/edit-tasks"),
    "research": ("review-fix/eval/edit-tasks",
                 "auto-research/eval/edit-tasks")}
FORMATS = {
    "review": """\
Each task is a folder `new-tasks/review/<name>/` with
- `change.diff`: a change to main as `git diff` prints it, which applies to
  `base`. A realistic one of 20 to 200 lines, with its tests and docs.
- `task.json`: `base` (the commit id above, or an earlier one of main's),
  `title` and `body` (the pull request's, which never hint at a defect),
  `truth` ("bug" or "clean"), `about` (one sentence, for the grader: what
  goes wrong and when, or why the change is right although it looks odd),
  `locations` (for a bug, a list of {"path", "lines": [first, last]} in the
  changed file, few lines; else []), `ci_catches` (whether the repository's
  own tests or CI find it), and `evidence` (the command you ran, and what
  it printed).
- For a bug also `signs`: 6 to 14 short words or phrases of which a review
  that explains this bug has to use one, and one about something else has
  not; `same`: "path: summary" as a reviewer would name this bug, without
  any of the signs; `other`: the same form, for another point on the same
  file that is not this bug.

Two thirds are bugs, one planted in each. A third are clean: right changes
that look suspicious to a hasty reviewer. The reviewer sees the base, the
change, its title and its body, and cannot run anything.""",
    "fix": """\
Each task is a file `new-tasks/fix/<name>.json`:
- `base`: the commit id above, or an earlier one of main's.
- `brief`: one or two review points to repair, in a reviewer's words, with
  the file and what is wrong. Never how to repair it.
- `plant`: the edits that break main's files, a list of {"path", "before",
  "after"}: each `before` occurs exactly once in its file. The original
  files are the right answer. In a quarter of the tasks the point is wrong
  and the files are right: then `plant` is [] and `files` names the files.
- `files`: other files the agent sees. It sees nothing else.
- The grader, which the agent never sees, is one of
  - `checks`: commands to a server built from its files, a list of {"send":
    ["GET", "k"], "is": "$-1\\r\\n"}, with `starts` or `has` in place of `is`
    for a part of the reply; or
  - `unit`: {"test": the text of a Python unittest file that imports the
    scripts of `.claude/automation/`, "run": "Class.test_name"}.
  It has to accept every right answer, not only the original's wording.
- `about`: one sentence for the owner: what a careless answer gets wrong.

About half are on the C++ server and half on the automation's scripts.""",
    "research": """\
Each task is a file `new-tasks/research/<name>.json`:
- `base`: the commit id above, or an earlier one of main's.
- `brief`: a small feature or an upgrade to a newer Redis' behavior, as an
  issue would ask for it: what a client sends and has to get. Never how.
- `plant`: the edits that take it out of main's files, a list of {"path",
  "before", "after"}: each `before` occurs exactly once in its file. The
  original files are the right answer.
- `files`: other files the agent needs. It sees nothing else.
- `checks`, which the agent never sees: commands to a server built from its
  files, a list of {"send": ["GET", "k"], "is": "$-1\\r\\n"}, with `starts`
  or `has` in place of `is` for a part of the reply. Cover the edge cases
  the brief implies: errors, wrong types, missing keys, empty values.
- `about`: one sentence for the owner: what a careless answer gets wrong.""",
}
BRIEF = """\
Write $count tasks that show how good redis-simple's `$name` agent is, into
`new-tasks/$agent/`. You are in a private copy of the repository at main,
commit $base, with its history. You have no network. You may build, run and
write whatever you need outside `new-tasks/` too.

The tasks are secret: the agents are improved by an agent and by people who
must not know them, or a change could be fitted to them. Do not name them in
your answer.

$format

What makes a task good:
- **Real.** Take ideas from this repository's history (`git log -p`), its
  issues' subjects and Redis' own behavior, at the level of the public tasks
  in $public. Do not repeat a public task's defect, or one like it in the
  same function.
- **Fair.** A careful expert who has only what the agent has gets it right,
  and only one answer is right. Run it to be sure.
- **Not easy.** A hasty reader gets it wrong. Nothing gives it away: not the
  names, the comments, the brief, the title or the body.
- **Spread.** Different files and kinds of defect or feature: replies,
  encodings, expiry, transactions, AOF, networking, memory, scripts,
  workflows, docs. At most two on one file.

A task's name is 2 to 4 lower-case words with hyphens. It does not tell the
answer.

Run `python3 .claude/automation/eval_hidden_write.py check --agent $agent
--new new-tasks` until it finds nothing. Later, scripts build and run each
task, and another agent tries to prove it. What fails there is dropped, so
prove each one yourself first. A build in `/tmp` takes about two minutes.
"""
WRITTEN = {"type": "object", "additionalProperties": False,
           "required": ["tasks"], "properties": {
               "tasks": {"type": "integer", "description":
                         "How many tasks you wrote"}}}
DOUBT = """\
Check the tasks in `new-tasks/$agent/`. They measure redis-simple's `$name`
agent, and a wrong task measures nothing. You are in a copy of the
repository at main, with its history. You have no network. You may build,
run and write whatever you need, outside `new-tasks/`. A build in `/tmp`
takes about two minutes.

$question

Do not trust what a task says of itself: `about` and `evidence` are claims.
Report one answer for each task, by its name. `command` is the one command
that showed it, exactly as you ran it, and `output` holds lines copied from
what it printed. Both are looked up. `why` is one sentence.

The format, as its writer was told:

$format
"""
QUESTIONS = {
    "review": """\
- For a "bug": apply the change to its `base` and make the bug happen with a
  command. It is `right` when you saw it go wrong as `about` says, at
  `locations`, and it is worth a must-fix. For a false text, the command
  shows what contradicts it.
- For a "clean" one: look for a real defect that the change adds, as hard as
  you can. It is `right` when the change builds, its tests pass and you
  found none that is worth a must-fix.
- Anything else is `wrong`: a second must-fix defect, a title or body that
  gives the bug away, or `signs` that a review of something else would use.""",
    "fix": """\
A task is `right` when the review point is true of the broken files (or,
with an empty `plant`, false of the files as they are), the files in the
task are enough to repair it, the brief does not say how, and the grader
accepts every right repair. Anything else is `wrong`, such as a grader that
wants one wording, or a second right answer that it refuses.""",
    "research": """\
A task is `right` when the brief says what a client has to get, the files in
the task are enough to build it, the brief does not say how, and `checks`
ask for nothing that the brief or Redis' documented behavior does not. Any
other task is `wrong`.""",
}
DOUBTED = {"type": "object", "additionalProperties": False,
           "required": ["answers"], "properties": {"answers": {
               "type": "array", "items": {
                   "type": "object", "additionalProperties": False,
                   "required": ["name", "verdict", "command", "output",
                                "why"],
                   "properties": {
                       "name": {"type": "string"},
                       "verdict": {"enum": ["right", "wrong"]},
                       "command": {"type": "string"},
                       "output": {"type": "string"},
                       "why": {"type": "string"}}}}}}


def filled(template, agent, **values):
    return string.Template(template).substitute(
        agent=agent, name=hidden.AGENTS[agent], format=FORMATS[agent],
        **values)


def folder_of(root, agent, name):
    """A task's own path in a folder of tasks."""
    return Path(root) / agent / (name if agent == "review"
                                 else f"{name}.json")


def drop(root, agent, name):
    path = folder_of(root, agent, name)
    shutil.rmtree(path) if path.is_dir() else path.unlink()


def places(agent, task):
    """What a task is about: {(path, line number)} of a review's bug, else
    {(path, text)} of the longer lines that the plant changes."""
    if agent != "review":
        return {(edit["path"], line.strip())
                for edit in task.get("plant") or ()
                for line in edit["before"].split("\n")
                if len(line.strip()) > 20}
    return {(place["path"], number)
            for place in task.get("locations") or ()
            for number in range(place["lines"][0], place["lines"][1] + 1)}


def public_tasks(agent):
    found = {}
    for folder in PUBLIC_TASKS[agent]:
        path = hidden.AUTOMATION / folder
        if agent == "review":
            found.update((task["name"], task)
                         for task in eval_review.load_tasks(str(path)))
        else:
            found.update((file.stem, json.loads(file.read_text()))
                         for file in path.glob("*.json"))
    return found


def faults(agent, root):
    """{task: what a script finds wrong with it}, without building it."""
    found, public = {}, public_tasks(agent)
    root = Path(root).resolve()        # git runs in another folder
    folder = root / agent
    names = sorted(path.name if agent == "review" else path.stem
                   for path in folder.iterdir()
                   if path.is_dir() or path.suffix == ".json"
                   ) if folder.is_dir() else []
    for name in names:
        try:
            found[name] = fault(agent, root, name, public)
        # Anything at all may be in a file that a model wrote.
        except Exception as error:  # pylint: disable=broad-except
            found[name] = f"it cannot be read: {type(error).__name__}"
    return found


def fault(agent, root, name, public):
    if not hidden.NAME.fullmatch(name):
        return "its name is not lower-case words with hyphens"
    alone = Path(root) / ".one"
    shutil.rmtree(alone, ignore_errors=True)
    try:
        source, into = (folder_of(base, agent, name) for base in (root, alone))
        into.parent.mkdir(parents=True)
        (shutil.copytree if source.is_dir() else shutil.copyfile)(source, into)
        said = hidden.problems(agent, alone)
        task = hidden.tasks_of(agent, alone)[name]
    finally:
        shutil.rmtree(alone, ignore_errors=True)
    if said:
        return "; ".join(said)
    if name in public:
        return "a public task has its name"
    if not hidden.of_main(task["base"]):
        return "its base is no commit of main's"
    mine = places(agent, task)
    if any(mine & places(agent, other) for other in public.values()
           if agent != "review" or task["base"] == other["base"]):
        return "a public task is about the same lines"
    return None


def checkout(source, base):
    subprocess.run(["git", "-C", str(source), "checkout", "--quiet",
                    "--force", "--recurse-submodules", base], check=True)


def tells(case, source):
    """Whether the task's grader refuses the broken files and accepts the
    good ones. With nothing planted, only the second can be asked."""
    checkout(source, case["base"])
    if case["plant"] and grades(case, eval_edits.planted(case), source):
        return False
    return hidden.grade_edit(case, eval_edits.solution(case), source) is True


def grades(case, files, source):
    """Whether the task's own checks pass on these files."""
    if case.get("unit"):
        return hidden.unit_passes(case, files, source)
    return eval_edits.replies(case, files, source) == "passed"


def brief(arguments):
    agent = arguments.agent
    hidden.output("text", filled(
        BRIEF, agent, count=str(arguments.count or COUNTS[agent]),
        base=head(), public=", ".join(
            f"`.claude/automation/{folder}/`"
            for folder in PUBLIC_TASKS[agent])))
    hidden.output("schema", json.dumps(WRITTEN, separators=(",", ":")))
    hidden.output("model", models.live(str(hidden.PUBLIC)))


def head():
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=hidden.PUBLIC,
                          check=True, capture_output=True, text=True
                          ).stdout.strip()


def check(arguments):
    """For the writer, who may see everything."""
    found = faults(arguments.agent, arguments.new)
    wrong = [f"{name}: {text}" for name, text in found.items() if text]
    print("\n".join(wrong) or f"{len(found)} tasks hold together")
    return int(bool(wrong) or not found)


def vet(arguments):
    agent, root = arguments.agent, Path(arguments.new)
    found = faults(agent, root)
    if agent != "review":
        eval_edits.image()
        for name, case in ((name, hidden.tasks_of(agent, root)[name])
                           for name, text in found.items() if not text):
            try:
                good = tells(case, Path(arguments.source))
            # Its own test may be no test. When Docker fails, every task
            # goes, and keep() leaves the earlier ones.
            except (RuntimeError, subprocess.SubprocessError):
                good = False
            if not good:
                found[name] = "its grader does not tell broken from good"
    for name, text in found.items():
        if text:
            drop(root, agent, name)
    hidden.summary(f"{agent}: {len(found)} written, "
                   f"{sum(not text for text in found.values())} hold.")
    why = collections.Counter(text.replace(name, "it")
                              for name, text in found.items() if text)
    for text, count in why.items():
        hidden.summary(f"- {count} dropped: {text}")


def doubt(arguments):
    agent = arguments.agent
    hidden.output("text", filled(DOUBT, agent, question=QUESTIONS[agent]))
    hidden.output("schema", json.dumps(DOUBTED, separators=(",", ":")))
    hidden.output("model", models.live(str(hidden.PUBLIC)))


def believed(report, events, names):
    """The tasks that the second agent found right, with a command it ran."""
    calls = eval_transcript.commands(events)
    rows = report.get("answers") if isinstance(report, dict) else None
    said = {row["name"]: row for row in rows or ()}
    return [name for name in names if name in said and
            said[name]["verdict"] == "right" and
            eval_transcript.ran(said[name], calls)]


def keep(arguments):
    kept, few = {}, []
    for agent in hidden.AGENTS:
        root = Path(arguments.written) / agent
        answers = Path(arguments.answers) / agent
        names = list(hidden.tasks_of(agent, root))
        kept[agent] = (root, believed(
            hidden.read(answers / "report.json"),
            hidden.read(answers / eval_transcript.FILE), names))
        least = arguments.least or LEAST[agent]
        hidden.summary(f"{agent}: {len(names)} held, "
                       f"{len(kept[agent][1])} proven, {least} needed.")
        if len(kept[agent][1]) < least:
            few.append(agent)
    if few:
        raise SystemExit(f"Too few tasks for {', '.join(few)}: "
                         "the earlier ones stay.")
    shutil.rmtree(hidden.TASKS, ignore_errors=True)
    for agent, (root, names) in kept.items():
        (hidden.TASKS / agent).mkdir(parents=True)
        for name in names:
            shutil.move(str(folder_of(root, agent, name)),
                        str(folder_of(hidden.TASKS, agent, name)))
    (hidden.TASKS / "written.json").write_text(json.dumps(hidden.written(
        os.environ["GITHUB_REPOSITORY"]), indent=1) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, wanted in (("brief", ()), ("check", ("new",)),
                         ("vet", ("new", "source")), ("doubt", ("new",)),
                         ("keep", ("written", "answers"))):
        command = commands.add_parser(name)
        if name != "keep":
            command.add_argument("--agent", required=True,
                                 choices=tuple(hidden.AGENTS))
        for option in wanted:
            command.add_argument(f"--{option}", required=True)
        if name == "brief":
            command.add_argument("--count", type=int, default=0)
        if name == "keep":
            command.add_argument("--least", type=int, default=0)
    arguments = parser.parse_args(argv)
    return {"brief": brief, "check": check, "vet": vet, "doubt": doubt,
            "keep": keep}[arguments.command](arguments) or 0


if __name__ == "__main__":
    sys.exit(main())

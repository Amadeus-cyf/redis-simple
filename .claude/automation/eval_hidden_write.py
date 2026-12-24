#!/usr/bin/env python3
"""Has an agent write the hidden check's tasks, where no session of the
owner's can see them.

Whoever writes the agents' definitions must not know the hidden tasks, and
that may be a session on the owner's machine. So nobody writes them by hand:
hidden-write.yml runs in the private repository that keeps them, and every
earlier task there is replaced.

  brief   what the writer is asked for one agent, in eval_sandbox.sh
  vet     scripts drop a task that does not hold together, is like a public
          one on whatever commit, or whose checks do not fail on the broken
          files and pass on the good ones
  doubt   another agent, in the sandbox too, tries to prove each planted bug
          with a command, and to find one in each clean change. It answers
          for each fix and research task whether its brief has one right
          answer, and for each task whether it repeats a public one. Each
          answer is kept as it comes, so that an attempt that a usage limit
          stopped is gone on from
  keep    takes the tasks that are left, or fails when they are too few, and
          notes where they were written (eval_hidden.exposed)

What this prints names no task: a log is easier to come by than a file. So
`vet` prints only the kind of each fault, and `keep` reads the second
agent's report from its transcript, since GitHub prints a step's `env:`.

Usage (HIDDEN_HOME and this file as in eval_hidden.py):
  eval_hidden_write.py brief --agent A [--count N] [--new DIR]
  eval_hidden_write.py check --agent A --new DIR
  eval_hidden_write.py vet --agent A --new DIR --source DIR
  eval_hidden_write.py doubt --agent A --new DIR [--run DIR [--earlier DIR]]
  eval_hidden_write.py keep --written DIR --answers DIR [--least N]
"""

import argparse
import collections
import difflib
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
# With fewer left, the old tasks stay. Reviews have a number for each
# answer: without clean changes nothing would show a false alarm.
LEAST = {"review": {"bug": 10, "clean": 5}, "fix": {"task": 7},
         "research": {"task": 5}}
# Two briefs alike in this share of their words, in order, ask for the same.
# The public tasks' own are at most 0.32 alike.
SAME_BRIEF = 0.5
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
- **Real.** Take ideas from this repository's history (`git log -p`) and
  Redis' own behavior, at the level of the public tasks in $public. Do not
  repeat a public task's defect, or one like it in the same function.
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
Finish one task before you start the next: a usage limit can stop you at any
time, and only finished tasks count then.
"""
BEGUN = """
An earlier attempt was stopped. `{folder}/` holds {count} of its tasks, which
count toward the number above. Nothing shows which one is the newest, and it
may be unfinished. So run the `check` above first, and finish or remove what
it names. Prove each task again whose proof you cannot see. Then write the
rest.
"""
ANSWERED = """
An earlier attempt was stopped. `{folder}/` holds its answers to {count} of
the tasks. They stand: check only the tasks that have none there, and report
only those.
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

A task is also `wrong` when it repeats a public one in $public: the same
defect or feature, or one like it in the same function, in other words or
on another commit.

Do not trust what a task says of itself: `about` and `evidence` are claims.
Report one answer for each task, by its name. `command` is the one command
that showed it, exactly as you ran it, and `output` holds lines copied from
what it printed. Both are looked up. `why` is one sentence.

Finish one task before you start the next, and write its answer at once to
`$verdicts/<name>.json`: {"name", "verdict" ("right" or "wrong"), "command",
"output", "why"}. A usage limit can stop you at any time, and only the
answers there count then.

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


# Where the second agent writes its answers, in its checkout, and what is
# kept of an attempt beside its transcript.
VERDICTS, DIGESTS, EARLIER = "verdicts", "tasks.json", "earlier"


def filled(template, agent, **values):
    return string.Template(template).substitute(
        agent=agent, name=hidden.AGENTS[agent], format=FORMATS[agent],
        public=", ".join(f"`.claude/automation/{folder}/`"
                         for folder in PUBLIC_TASKS[agent]), **values)


def folder_of(root, agent, name):
    """A task's own path in a folder of tasks."""
    return Path(root) / agent / (name if agent == "review"
                                 else f"{name}.json")


def drop(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def longer(lines):
    """The lines that are long enough to say what a change is about."""
    return {line.strip() for line in lines if len(line.strip()) > 20}


def with_lines(task, folder):
    """A review task with `changed`: the longer lines that its change adds
    or removes."""
    lines = (Path(folder) / "change.diff").read_text().split("\n")
    return dict(task, changed=longer(
        line[1:] for line in lines if line.startswith(("+", "-")) and
        not line.startswith(("+++ ", "--- "))))


def places(agent, task):
    """Where a task's defect is: {(path, line number)} of a review's, else
    {(path, text)} of the longer lines that the plant changes."""
    if agent != "review":
        return {(edit["path"], line) for edit in task.get("plant") or ()
                for line in longer(edit["before"].split("\n"))}
    return {(place["path"], number)
            for place in task.get("locations") or ()
            for number in range(place["lines"][0], place["lines"][1] + 1)}


def alike(agent, task, other):
    """Whether a task is like a public one, `other`. Line numbers mean
    something only on the same commit. The text does on any: half of either
    change's lines (with_lines), a line that a plant changes, or a brief in
    nearly the same words."""
    same_place = bool(places(agent, task) & places(agent, other))
    if agent != "review":
        return same_place or difflib.SequenceMatcher(
            None, task["brief"].split(), other["brief"].split(),
            autojunk=False).ratio() >= SAME_BRIEF
    mine, public = task["changed"], other["changed"]
    both = mine & public
    return (same_place and task["base"] == other["base"] or
            bool(both) and 2 * len(both) >= min(len(mine), len(public)))


def public_tasks(agent):
    found = {}
    for folder in PUBLIC_TASKS[agent]:
        path = hidden.AUTOMATION / folder
        if agent == "review":
            found.update((task["name"], with_lines(task, path / task["name"]))
                         for task in eval_review.load_tasks(str(path)))
        else:
            found.update((file.stem, json.loads(file.read_text()))
                         for file in path.glob("*.json"))
    return found


def faults(agent, root):
    """{each file or folder there: None, or (the kind of fault, more of
    it)}, without building anything. A log may have the kind only."""
    found, public = {}, public_tasks(agent)
    root = Path(root).resolve()        # git runs in another folder
    folder = root / agent
    for path in sorted(folder.iterdir()) if folder.is_dir() else ():
        try:
            found[path.name] = fault(agent, root, path, public)
        # Anything at all may be in a file that a model wrote.
        except Exception as error:  # pylint: disable=broad-except
            found[path.name] = "it cannot be read", type(error).__name__
    return found


def fault(agent, root, path, public):
    name = path.name if agent == "review" else path.stem
    if path.name != folder_of(root, agent, name).name or (
            path.is_dir() != (agent == "review")):
        return "it is no task", ""
    if not hidden.NAME.fullmatch(name):
        return "its name is not lower-case words with hyphens", ""
    alone = Path(root) / ".one"
    shutil.rmtree(alone, ignore_errors=True)
    try:
        into = folder_of(alone, agent, name)
        into.parent.mkdir(parents=True)
        (shutil.copytree if path.is_dir() else shutil.copyfile)(path, into)
        said = hidden.problems(agent, alone)
        task = hidden.tasks_of(agent, alone)[name]
        if agent == "review":
            task = with_lines(task, into)
    finally:
        shutil.rmtree(alone, ignore_errors=True)
    if said:
        return "it does not hold together", "; ".join(said)
    if name in public:
        return "a public task has its name", ""
    if not hidden.of_main(task["base"]):
        return "its base is no commit of main's", ""
    like = [other for other in public if alike(agent, task, public[other])]
    if like:
        return "it is like a public task", ", ".join(like)
    return None


def tells(case, source):
    """Whether the task's grader refuses the broken files, if there are any,
    and accepts the good ones. A plant that keeps CMake from configuring
    does not count as refused: no check ran."""
    hidden.checkout(source, case["base"])
    broken, good = eval_edits.planted(case), eval_edits.original(case)
    if case.get("unit"):
        return not (case["plant"] and hidden.unit_passes(
            case, broken, source)) and hidden.unit_passes(case, good, source)
    if case["plant"]:
        return eval_edits.tells(case, source)
    return eval_edits.replies(case, good, source) == "passed"


def begun(agent, new):
    """What to tell a writer whose earlier attempt a usage limit stopped."""
    folder = Path(new or "new-tasks") / agent
    # A review task is a folder, any other a file (folder_of).
    count = sum(path.is_dir() == (agent == "review")
                for path in folder.glob("*"))
    return BEGUN.format(count=count, folder=folder) if count else ""


def brief(arguments):
    agent = arguments.agent
    hidden.output("text", filled(
        BRIEF, agent, count=str(arguments.count or COUNTS[agent]),
        base=head()) + begun(agent, arguments.new))
    hidden.output("schema", json.dumps(WRITTEN, separators=(",", ":")))
    hidden.output("model", models.live(str(hidden.PUBLIC)))


def head():
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=hidden.PUBLIC,
                          check=True, capture_output=True, text=True
                          ).stdout.strip()


def check(arguments):
    """For the writer, who may see everything."""
    found = faults(arguments.agent, arguments.new)
    wrong = [f"{name}: {': '.join(filter(None, said))}"
             for name, said in found.items() if said]
    print("\n".join(wrong) or f"{len(found)} tasks hold together")
    return int(bool(wrong) or not found)


def vet(arguments):
    agent, root = arguments.agent, Path(arguments.new)
    found = {name: said and said[0]
             for name, said in faults(agent, root).items()}
    for name, kind in found.items():
        if kind:
            drop(root / agent / name)
    if agent != "review":
        eval_edits.image()
        for name, case in hidden.tasks_of(agent, root).items():
            path = folder_of(root, agent, name)
            try:
                good = tells(case, Path(arguments.source))
            # Anything may be in it still. When Docker fails, every task
            # goes, and keep() leaves the earlier ones.
            except Exception:  # pylint: disable=broad-except
                good = False
            if not good:
                found[path.name] = "its grader does not tell broken from good"
                drop(path)
    hidden.summary(f"{agent}: {len(found)} written, "
                   f"{sum(not kind for kind in found.values())} hold.")
    for kind, count in collections.Counter(
            filter(None, found.values())).items():
        hidden.summary(f"- {count} dropped: {kind}")


def digests(agent, new):
    """{each task there: what tells it from another of its name}"""
    found = {}
    for path in sorted((Path(new) / agent).glob("*")):
        files = [path] if path.is_file() else sorted(
            file for file in path.rglob("*") if file.is_file())
        found[path.name if path.is_dir() else path.stem] = hidden.digest(
            *(part for file in files for part in (
                file.relative_to(path).as_posix(),
                file.read_bytes().hex())))
    return found


def answered(agent, new, earlier, run):
    """Puts the answers of an earlier attempt that still hold, and its
    transcripts, which prove them, where this attempt goes on. Returns how
    many answers that are."""
    tasks, count = digests(agent, new), 0
    run.mkdir(parents=True, exist_ok=True)
    (run / DIGESTS).write_text(json.dumps(tasks) + "\n")
    Path(VERDICTS).mkdir(exist_ok=True)
    if not earlier or not earlier.is_dir():
        return 0
    before = hidden.read(earlier / DIGESTS) or {}
    for path in sorted((earlier / VERDICTS).glob("*.json")):
        if path.stem in tasks and before.get(path.stem) == tasks[path.stem]:
            shutil.copy(path, VERDICTS)
            count += 1
    transcripts = sorted(earlier.rglob(eval_transcript.FILE))
    for number, path in enumerate(transcripts if count else (), 1):
        into = run / EARLIER / str(number)
        into.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, into)
    return count


def doubt(arguments):
    agent, count = arguments.agent, 0
    if arguments.run:
        count = answered(agent, arguments.new, arguments.earlier and
                         Path(arguments.earlier), Path(arguments.run))
    hidden.output("text", filled(
        DOUBT, agent, question=QUESTIONS[agent], verdicts=VERDICTS) + (
            ANSWERED.format(folder=VERDICTS, count=count) if count else ""))
    hidden.output("schema", json.dumps(DOUBTED, separators=(",", ":")))
    hidden.output("model", models.live(str(hidden.PUBLIC)))


def believed(folder, names):
    """The tasks that the second agent found right, with a command that it
    ran in this attempt or an earlier one. What it reported at the end goes
    before what it wrote on the way."""
    said, calls = {}, []
    for path in sorted((folder / VERDICTS).glob("*.json")):
        row = hidden.read(path)
        if isinstance(row, dict) and all(
                isinstance(row.get(key), str)
                for key in ("verdict", "command", "output")):
            said[path.stem] = row
    for path in sorted(folder.rglob(eval_transcript.FILE)):
        events = hidden.read(path)
        calls += eval_transcript.commands(events)
        report = eval_transcript.report(events)
        if path.parent == folder and isinstance(report, dict):
            said.update((row["name"], row)
                        for row in report.get("answers") or ())
    return [name for name in names if name in said and
            said[name]["verdict"] == "right" and
            eval_transcript.ran(said[name], calls)]


def keep(arguments):
    kept, few = {}, []
    for agent in hidden.AGENTS:
        root = Path(arguments.written) / agent
        tasks = hidden.tasks_of(agent, root)
        names = believed(Path(arguments.answers) / agent, tasks)
        kept[agent] = root, names
        counts = collections.Counter(
            tasks[name].get("truth", "task") for name in names)
        wanted = LEAST[agent]
        if arguments.least:                    # a trial: of whatever kind
            counts, wanted = {"task": len(names)}, {"task": arguments.least}
        hidden.summary("; ".join([f"{agent}: {len(tasks)} held"] + [
            f"{kind}: {counts.get(kind, 0)} proven, {least} needed"
            for kind, least in wanted.items()]))
        if any(counts.get(kind, 0) < least for kind, least in wanted.items()):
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
            command.add_argument("--new", default="")
        if name == "keep":
            command.add_argument("--least", type=int, default=0)
        if name == "doubt":
            command.add_argument("--earlier", default="")
            command.add_argument("--run", default="")
    arguments = parser.parse_args(argv)
    return {"brief": brief, "check": check, "vet": vet, "doubt": doubt,
            "keep": keep}[arguments.command](arguments) or 0


if __name__ == "__main__":
    sys.exit(main())

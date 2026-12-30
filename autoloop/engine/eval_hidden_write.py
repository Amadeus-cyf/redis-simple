#!/usr/bin/env python3
"""Has an agent write the hidden check's tasks, where no session of the
owner's can see them.

Whoever writes the agents' definitions must not know the hidden tasks, and
that may be a session on the owner's machine. So nobody writes them by hand:
hidden-write.yml runs in the private repository that keeps them, and
replaces the earlier tasks there. For each agent up to MOST_STAY stay: the
ones that caught a bad change (eval_hidden.catches), most catches first.
None stays when the note beside them does not match, or without --results:
after a leak, a rewrite has to replace them all.

  staying how many stay for each agent, by kind. The writer is asked for
          that many fewer of each, and learns nothing else of them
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
  keep    takes the tasks that are left, without one like a task that stays,
          or fails when all are too few or none is new, and notes where they
          were written (eval_hidden.exposed)

What this prints names no task: a log is easier to come by than a file. So
`vet` prints only the kind of each fault, and `keep` reads the second
agent's report from its transcript, since GitHub prints a step's `env:`.

Usage (HIDDEN_HOME and this file as in eval_hidden.py):
  eval_hidden_write.py staying [--results DIR]
  eval_hidden_write.py brief --agent A [--count N] [--kept JSON] [--new DIR]
  eval_hidden_write.py check --agent A --new DIR
  eval_hidden_write.py vet --agent A --new DIR --source DIR
  eval_hidden_write.py doubt --agent A --new DIR [--run DIR [--earlier DIR]]
  eval_hidden_write.py keep --written DIR --answers DIR [--results DIR]
                            [--least N]
"""

import argparse
import collections
import difflib
import json
import os
import re
import shutil
import string
import subprocess
import sys
import tempfile
from pathlib import Path

import eval_hidden as hidden
import eval_designs
import eval_edits
import eval_review
import eval_transcript
import loop_paths
import models
from project import eval_briefs

COUNTS = {"review": {"bug": 16, "clean": 8}, "fix": {"task": 12},
          "research": {"task": 8}}
# How many of each agent's stay in a rewrite, since they caught something.
MOST_STAY = 5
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
PUBLIC_TASKS["design-review"] = ("eval/design-tasks",)
# The design review agent has no hidden tasks, only real ones (eval_cases.py).
NAMES = hidden.AGENTS | {"design-review": "auto-design-review"}
FOLDERS = ("review", "design-review")       # a task of theirs is a folder
FORMATS = eval_briefs.FORMATS
# What the agent that tries to prove each case wrong is told.
CHECKER = Path(loop_paths.PROJECT) / "case-check.md"
BRIEF = """\
Write $count tasks that show how good this repository's `$name` agent is,
into `new-tasks/$agent/`. You are in a private copy of the repository at main,
commit $base, with its history. You have no network. You may build, run and
write whatever you need outside `new-tasks/` too.

The tasks are secret: the agents are improved by an agent and by people who
must not know them, or a change could be fitted to them. Do not name them in
your answer.

$format

What makes a task good:
- **Real.** Take ideas from $ideas, at the level of the public tasks in $public. Do not
  repeat a public task's defect, or one like it in the same function.
- **Fair.** A careful expert who has only what the agent has gets it right,
  and only one answer is right. Run it to be sure.
- **Not easy.** A hasty reader gets it wrong. Nothing gives it away: not the
  names, the comments, the brief, the title or the body.
- **Spread.** Different files and kinds of defect or feature: $kinds. At
  most two on one file.

A task's name is 2 to 4 lower-case words with hyphens. It does not tell the
answer.

Run `$script check --agent $agent
--new new-tasks` until it finds nothing. Later, scripts build and run each
task, and another agent tries to prove it. What fails there is dropped, so
prove each one yourself first. A build in `/tmp` takes about two minutes.
Finish one task before you start the next: a usage limit can stop you at any
time, and only finished tasks count then.
"""
SHARES = """
Some earlier tasks stay, so the shares above do not hold this time. Of the
{count}, write {kinds}.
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


def script():
    """How an agent in a checkout of main calls this script, which may be in
    another one."""
    own = Path(__file__).resolve()
    if hidden.PUBLIC in own.parents:
        return f"python3 {own.relative_to(hidden.PUBLIC)}"
    return f"HIDDEN_MAIN={hidden.PUBLIC} python3 {own}"


def filled(template, agent, **values):
    return string.Template(template).substitute(
        agent=agent, name=NAMES[agent], format=FORMATS[agent],
        public=", ".join(f"`{loop_paths.PROJECT_PATH}{folder}/`"
                         for folder in PUBLIC_TASKS[agent]),
        ideas=eval_briefs.IDEAS, kinds=eval_briefs.KINDS, **values)


def rules(text=None):
    """The case checker's rules, {section: text}: its brief, and what makes
    a case of each agent right."""
    text = CHECKER.read_text() if text is None else text
    return {name: said.strip() + "\n" for name, said in re.findall(
        r"^## ([\w-]+)\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)}


def checking(agent, text=None):
    """The case checker's brief for the cases of one agent, by main's rules
    or the ones given."""
    said = rules(text)
    return filled(said["brief"], agent, question=said[agent].strip(),
                  verdicts=VERDICTS)


def folder_of(root, agent, name):
    """A task's own path in a folder of tasks."""
    return Path(root) / agent / (name if agent in FOLDERS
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
    if agent == "design-review":
        return eval_designs.alike(task, other)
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
        path = hidden.PUBLIC / loop_paths.PROJECT_PATH / folder
        if agent == "review":
            found.update((task["name"], with_lines(task, path / task["name"]))
                         for task in eval_review.load_tasks(str(path)))
        elif agent == "design-review":
            found.update(eval_designs.designs(path))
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
    name = path.name if agent in FOLDERS else path.stem
    if path.name != folder_of(root, agent, name).name or (
            path.is_dir() != (agent in FOLDERS)):
        return "it is no task", ""
    if not hidden.NAME.fullmatch(name):
        return "its name is not lower-case words with hyphens", ""
    alone = Path(root) / ".one"
    shutil.rmtree(alone, ignore_errors=True)
    try:
        into = folder_of(alone, agent, name)
        into.parent.mkdir(parents=True)
        (shutil.copytree if path.is_dir() else shutil.copyfile)(path, into)
        if agent == "design-review":
            task = eval_designs.designs(into.parent)[name]
            said = eval_designs.faults(name, task, into.parent)
        else:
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
    eval_edits.checkout(source, case["base"])
    if case["plant"]:
        return eval_edits.tells(case, source)
    return eval_edits.replies(case, eval_edits.original(case),
                              source) == "passed"


def begun(agent, new):
    """What to tell a writer whose earlier attempt a usage limit stopped."""
    folder = Path(new or "new-tasks") / agent
    # A review task is a folder, any other a file (folder_of).
    count = sum(path.is_dir() == (agent in FOLDERS)
                for path in folder.glob("*"))
    return BEGUN.format(count=count, folder=folder) if count else ""


def brief(arguments):
    agent, kept = arguments.agent, json.loads(arguments.kept)
    kinds = {kind: most - kept.get(kind, 0)
             for kind, most in COUNTS[agent].items()}
    count = arguments.count or sum(kinds.values())
    shares = SHARES.format(count=count, kinds=" and ".join(
        f"{number} with the truth `{kind}`" for kind, number in
        kinds.items())) if (kept and len(kinds) > 1 and
                            not arguments.count) else ""
    hidden.output("text", filled(BRIEF, agent, count=str(count), base=head(),
                                 script=script()) +
                  shares + begun(agent, arguments.new))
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
    if agent not in FOLDERS:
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


def answered(agent, new, earlier, run):
    """Puts the answers of an earlier attempt that still hold, and its
    transcripts, which prove them, where this attempt goes on. Returns how
    many answers that are. One without its proof is asked for again: a job
    that was cancelled or out of time leaves no transcript."""
    tasks, count = hidden.cases_of(agent, new), 0
    run.mkdir(parents=True, exist_ok=True)
    (run / DIGESTS).write_text(json.dumps(tasks) + "\n")
    Path(VERDICTS).mkdir(exist_ok=True)
    if not earlier or not earlier.is_dir():
        return 0
    before = hidden.read(earlier / DIGESTS) or {}
    # The answer that is proven, which its last report may have changed.
    for name, (row, ran) in sorted(verdicts(earlier).items()):
        if ran and name in tasks and before.get(name) == tasks[name]:
            (Path(VERDICTS) / f"{name}.json").write_text(
                json.dumps(row) + "\n")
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
    hidden.output("text", checking(agent) + (
        ANSWERED.format(folder=VERDICTS, count=count) if count else ""))
    hidden.output("schema", json.dumps(DOUBTED, separators=(",", ":")))
    hidden.output("model", models.live(str(hidden.PUBLIC)))


def verdicts(folder):
    """{task: (the second agent's answer, whether it ran the command that it
    cites, in this attempt or an earlier one)}. What it reported at the end
    goes before what it wrote on the way."""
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
    return {name: (row, eval_transcript.ran(row, calls))
            for name, row in said.items()}


def believed(folder, names):
    """The tasks that the second agent found right, with a command that it
    ran."""
    said = verdicts(folder)
    return [name for name in names if name in said and
            said[name][0]["verdict"] == "right" and said[name][1]]


def stays(agent, results):
    """The names of the hidden tasks that stay in a rewrite: at most
    MOST_STAY that caught a bad change and still hold. Those that caught the
    most go first, then those that showed it most clearly. None does when
    they were not written there or have changed since: a rewrite notes that
    its tasks are secret, and nobody knows that of these."""
    if not results or hidden.read(
            hidden.TASKS / "written.json") != hidden.written(
                os.environ["GITHUB_REPOSITORY"]):
        return []
    caught = hidden.catches(results, agent, hidden.cases_of(agent))
    wrong = {Path(name).stem if agent != "review" else name
             for name, said in (faults(agent, hidden.TASKS).items()
                                if caught else ()) if said}
    return sorted(set(caught) - wrong, reverse=True, key=lambda name: (
        len(caught[name]), max(caught[name]), name))[:MOST_STAY]


def set_aside(agent, results, into):
    """Copies the tasks that stay to `into`, and returns them as compared()
    does. The others are not read: a damaged one goes like any other."""
    (into / agent).mkdir(parents=True)
    for name in stays(agent, results):
        path = folder_of(hidden.TASKS, agent, name)
        (shutil.copytree if path.is_dir() else shutil.copyfile)(
            path, folder_of(into, agent, name))
    return compared(agent, into)


def kinds_of(tasks):
    """How many there are of each kind: a review is of a bug or clean."""
    return collections.Counter(task.get("truth", "task") for task in tasks)


def staying(arguments):
    """Outputs how many stay, by agent and kind, and no name."""
    hidden.say_behind()
    with tempfile.TemporaryDirectory() as folder:
        counts = {agent: kinds_of(set_aside(
            agent, arguments.results, Path(folder)).values())
                  for agent in hidden.AGENTS}
    hidden.output("kept", json.dumps(counts))
    hidden.summary("Stay, since they caught a bad change: " + ", ".join(
        f"{sum(kinds.values())} {agent}" for agent, kinds in
        counts.items()) + ".")


def compared(agent, root):
    """{name: task} as alike() needs them."""
    return {name: with_lines(task, folder_of(root, agent, name))
            if agent == "review" else task
            for name, task in hidden.tasks_of(agent, root).items()}


def keep(arguments):
    with tempfile.TemporaryDirectory() as aside:
        replace(arguments, Path(aside))


def replace(arguments, aside):
    kept, few = {}, []
    for agent in hidden.AGENTS:
        root = Path(arguments.written) / agent
        tasks = hidden.tasks_of(agent, root)
        names = believed(Path(arguments.answers) / agent, tasks)
        earlier = set_aside(agent, arguments.results, aside)
        if earlier:
            new = compared(agent, root)
            names = [name for name in names if name not in earlier and
                     not any(alike(agent, new[name], task)
                             for task in earlier.values())]
        kept[agent] = root, names, list(earlier)
        counts = kinds_of([tasks[name] for name in names] +
                          list(earlier.values()))
        wanted = LEAST[agent]
        if arguments.least:                    # a trial: of whatever kind
            counts, wanted = {"task": sum(counts.values())}, {
                "task": arguments.least}
        hidden.summary("; ".join([
            f"{agent}: {len(tasks)} held, {len(names)} of them new and "
            f"proven, {len(earlier)} earlier stay"] + [
                f"{kind}: {counts.get(kind, 0)} in all, {least} needed"
                for kind, least in wanted.items()]))
        if not names or any(counts.get(kind, 0) < least
                            for kind, least in wanted.items()):
            few.append(agent)
    if few:
        raise SystemExit(f"Too few tasks for {', '.join(few)}: "
                         "the earlier ones stay.")
    shutil.rmtree(hidden.TASKS, ignore_errors=True)
    for agent, (root, names, earlier) in kept.items():
        (hidden.TASKS / agent).mkdir(parents=True)
        for source, some in ((root, names), (aside, earlier)):
            for name in some:
                shutil.move(str(folder_of(source, agent, name)),
                            str(folder_of(hidden.TASKS, agent, name)))
    (hidden.TASKS / "written.json").write_text(json.dumps(hidden.written(
        os.environ["GITHUB_REPOSITORY"]), indent=1) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, wanted in (("staying", ()), ("brief", ()),
                         ("check", ("new",)),
                         ("vet", ("new", "source")), ("doubt", ("new",)),
                         ("keep", ("written", "answers"))):
        command = commands.add_parser(name)
        if name not in ("keep", "staying"):
            command.add_argument("--agent", required=True,
                                 choices=tuple(hidden.AGENTS if name == "brief"
                                               else NAMES))
        for option in wanted:
            command.add_argument(f"--{option}", required=True)
        if name == "brief":
            command.add_argument("--count", type=int, default=0)
            command.add_argument("--kept", default="{}")
            command.add_argument("--new", default="")
        if name == "keep":
            command.add_argument("--least", type=int, default=0)
        if name in ("keep", "staying"):
            command.add_argument("--results", default="")
        if name == "doubt":
            command.add_argument("--earlier", default="")
            command.add_argument("--run", default="")
    arguments = parser.parse_args(argv)
    return {"brief": brief, "check": check, "vet": vet, "doubt": doubt,
            "keep": keep, "staying": staying}[arguments.command](
                arguments) or 0


if __name__ == "__main__":
    sys.exit(main())

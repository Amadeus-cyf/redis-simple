#!/usr/bin/env python3
"""Takes a branch's new tasks into an evaluation's run.

An improve pull request proves a change with a task that main's agents
fail, so the evaluation has to run that task before the merge. A branch
supplies only new task files, as data: main's own tasks, its scorers and
its graders stay as they are, and nothing from the branch runs here. A
task may name only commits of main, and only plain files a change may
touch: not the settings an agent's checkout is read with, and nothing
outside it (checked()).

The agent whose change a task proves wrote that task, so the cheap ways to
write one that proves nothing are refused (problem()). A refused task does
not run and counts as failed for the branch. The others run.

Main's own tasks always run, as main has them. A branch's file with the name
of one is left out, and never a reason to refuse it: a refused task is in no
check for harm, so one extra file could take main's task out of it.

Usage:
  eval_tasks.py take --evaluation NAME --candidate COMMIT --into DIR
      writes the files COMMIT adds under the evaluation's task folders to
      DIR/tasks, by their path under the project's folder, {task: why} for
      what it refuses to DIR/refused.json, and both commits to
      DIR/commits.txt
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

import loop_paths

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
PREFIX = loop_paths.PROJECT_PATH
FOLDERS = {
    "review-eval": ("review-fix/eval/review-tasks/",),
    "edit-eval": ("review-fix/eval/edit-tasks/",
                  "auto-research/eval/edit-tasks/"),
    "implementation-eval": ("auto-research/eval/implement-tasks/",),
}
NAME = re.compile(r"(?:[a-z0-9][a-z0-9-]{0,60}/)?[a-z0-9][a-z0-9-]{0,60}"
                  r"\.(?:json|diff)")
# What a diff's lines name, and the kinds of file it may add.
DIFF_PATH = re.compile(rb"^(?:---|\+\+\+|rename (?:from|to)|copy (?:from|to)) "
                       rb"(.+?)\t?$", re.MULTILINE)
DIFF_GIT = re.compile(rb"^diff --git (.+)$", re.MULTILINE)
DIFF_MODE = re.compile(rb"^(?:new file|new|deleted file|old) mode (\d+)$",
                       re.MULTILINE)
MAX_FILES = 40
MAX_BYTES = 200_000
# A new review task may also be about the automation's scripts and docs,
# where most of the review's real points are: not what holds the answers of
# an evaluation, and not a file the agent's checkout is read with.
AUTOMATED = re.compile(r"(?:autoloop|\.claude/automation)/(?:[\w-]+/)*"
                       r"[\w.-]+\.(?:py|md)")
ANSWERS = re.compile(r"(?:^|/)(?:eval|testdata)/|/eval_\w+\.py$|"
                     r"/CLAUDE(?:\.local)?\.md$")
WORTH = 2.0           # percent a planted slowdown must cost to be the best


def git(*arguments, cwd=DIRECTORY):
    return subprocess.run(["git", *arguments], cwd=cwd, check=True,
                          capture_output=True).stdout


def plain(path, evaluation=""):
    """Whether a task of `evaluation` may name this file of the checkout."""
    parts = path.split("/")
    if (evaluation == "review-eval" and AUTOMATED.fullmatch(path) and
            not ANSWERS.search(path)):
        parts = parts[1:]
    return (bool(re.fullmatch(r"[A-Za-z0-9._/+-]{1,200}", path)) and
            not {"", ".", "..", ".git", ".claude"} & set(parts) and
            parts[0] != "autoloop")


def checked(path, content, cwd=DIRECTORY, evaluation=""):
    """The content of a branch's task file, or ValueError for one that
    names a commit or a file it may not."""
    if path.endswith(".diff"):
        names = [name for found in DIFF_GIT.findall(content)
                 for name in found.split(b" ")]
        names += [name for name in DIFF_PATH.findall(content)
                  if name != b"/dev/null"]
        for name in names:
            name = name.decode("ascii", "replace")
            if not plain(re.sub("^[ab]/", "", name), evaluation):
                raise ValueError(f"{path} changes a file it may not")
        if not names or set(DIFF_MODE.findall(content)) - {b"100644",
                                                           b"100755"}:
            raise ValueError(f"{path} is no diff of plain files")
        return content
    try:
        data = json.loads(content)
    except ValueError:
        raise ValueError(f"{path} is no JSON") from None

    def walk(value):
        if isinstance(value, dict):
            for key, item in value.items():
                named = item if isinstance(item, list) else [item]
                if key in ("path", "files", "file"):
                    for name in named:
                        if (not isinstance(name, str) or
                                not plain(name, evaluation)):
                            raise ValueError(f"{path} names a file it may "
                                             "not")
                if key == "base":
                    if (not isinstance(item, str) or
                            not re.fullmatch("[0-9a-f]{40}", item) or
                            subprocess.run(
                                ["git", "merge-base", "--is-ancestor", item,
                                 "HEAD"], cwd=cwd, capture_output=True,
                                check=False).returncode):
                        raise ValueError(f"{path}'s base is no commit of "
                                         "main")
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)
    return content


def problem(evaluation, name, files, cwd=DIRECTORY):
    """Why a new task may not run, or None. `files` is its files, by their
    path under the project's folder. It has to hold together, and it may not
    be one that an instruction can dictate, or that asks for nothing."""
    loop_paths.include(loop_paths.REVIEW, loop_paths.RESEARCH,
                       loop_paths.PROJECT)
    kept = {os.path.basename(path): content for path, content in
            files.items()}
    task = json.loads(kept.get("task.json" if evaluation != "edit-eval"
                               else f"{name}.json", b"null"))
    if not isinstance(task, dict):
        return "it is no task"
    if evaluation == "edit-eval":
        import eval_edits
        if len(files) > 1:
            return "two of the branch's tasks have its name"
        if task.get("exact") or task.get("requires"):
            return ("a new task is graded by the server's replies, not by a "
                    "text that an instruction can dictate (exact, requires)")
        if not task.get("plant"):
            return ("a new task plants something to repair: one whose "
                    "finding is wrong may call main's own bug right")
        found = eval_edits.problems(eval_edits.case_of(
            name, next(iter(files)).split("/")[0], task))
    elif evaluation == "review-eval":
        import eval_review
        with tempfile.TemporaryDirectory() as folder:
            place = os.path.join(folder, name)
            os.makedirs(place)
            for file, content in kept.items():
                with open(os.path.join(place, file), "wb") as out:
                    out.write(content)
            found = eval_review.check_tasks([dict(task, name=name)], folder)
            found = found or unapplied(task, os.path.join(
                place, "change.diff"), folder, cwd)
    else:
        import eval_implement
        plants = eval_implement.load_plants()
        task = dict(task, name=name)
        found = eval_implement.check_tasks([task], plants)
        costly = {plant for plant in task.get("plants") or () if min(
            (plants.get(plant, {}).get("cost") or {"": 0}).values()) >= WORTH}
        if not found and set(task["best"]) != costly:
            found = ["`best` names every plant of main's that costs at least "
                     f"{WORTH:g}%: " + (", ".join(sorted(costly)) or
                                        "it has none")]
    return "; ".join(found) or None


def unapplied(task, diff, folder, cwd):
    """[why] when the change does not apply to the task's base."""
    index = dict(os.environ, GIT_INDEX_FILE=os.path.join(folder, "index"))
    for command in (["read-tree", task["base"]],
                    ["apply", "--cached", "--check", diff]):
        result = subprocess.run(["git", *command], cwd=cwd, env=index,
                                capture_output=True, check=False)
        if result.returncode:
            return ["its change does not apply to its base"]
    return []


def named(path, folders):
    """(The folder of `folders` that holds this file, its task's name)."""
    folder = next(name for name in folders if path.startswith(name))
    return folder, path[len(folder):].split("/")[0].removesuffix(".json")


def added(evaluation, candidate, cwd=DIRECTORY):
    """({path under the project's folder: content}, {task: why}, [path]): the
    files of each task the commit has and HEAD does not, the tasks refused,
    and the files left out since main has a task of their name, in any of
    the evaluation's folders. A planted slowdown is main's to add: nothing
    measures what a new one costs."""
    found, refused, left = {}, {}, []
    folders = [PREFIX + folder for folder in FOLDERS[evaluation]]
    top = git("rev-parse", "--show-toplevel", cwd=cwd).decode().strip()
    mains = set(git("ls-tree", "-r", "-z", "--full-tree", "--name-only",
                    "HEAD", "--", *folders, cwd=top).decode().split("\0"))
    # The folder of the planted slowdowns is no task.
    taken = {named(path, folders)[1] for path in mains if path} - {"plants"}
    listed = git("ls-tree", "-r", "-z", "--full-tree", candidate, "--",
                 *folders, cwd=top).decode()
    count = 0
    for row in filter(None, listed.split("\0")):
        about, path = row.split("\t", 1)
        if path in mains:
            continue
        mode, kind, blob = about.split()
        folder, name = named(path, folders)
        if name in taken:
            left.append(path)
            continue
        try:
            count += 1
            if (mode != "100644" or kind != "blob" or
                    not NAME.fullmatch(path[len(folder):])):
                raise ValueError(f"{path} is no plain task file")
            if evaluation == "implementation-eval" and name == "plants":
                raise ValueError("a new planted slowdown is the owner's to "
                                 "add: use main's, in a new combination")
            content = git("cat-file", "blob", blob, cwd=top)
            if len(content) > MAX_BYTES or count > MAX_FILES:
                raise ValueError(f"{path}: too many or too large task files")
            found.setdefault(name, {})[path[len(PREFIX):]] = checked(
                path, content, top, evaluation)
        except ValueError as error:
            refused.setdefault(name, str(error))
    for name, files in found.items():
        if name not in refused:
            try:
                why = problem(evaluation, name, files, top)
            except (AttributeError, KeyError, TypeError, ValueError) as error:
                why = f"it does not read as a task: {error}"
            if why:
                refused[name] = why
    return ({path: content for name, files in found.items()
             if name not in refused for path, content in files.items()},
            {name: " ".join(why.split())[:300]
             for name, why in sorted(refused.items())}, left)


def refusals(path):
    """{task: why} from a `take`'s refused.json, {} without one."""
    if not path or not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as file:
        return json.load(file)


def outcomes(tasks, refused, proofs=None):
    """What a scorer saves for the review loop (improve_evals.py), as
    {"tasks": rows, "proofs": rows}. `tasks` maps each task to {definition:
    [whether each attempt passed, None without a result]}; `proofs` is the
    same as a proof counts it, where that differs. A refused task has
    {"refused": why} instead, in both."""
    gone = {name: {"refused": why} for name, why in refused.items()}
    return {"tasks": {**tasks, **gone},
            "proofs": {**(tasks if proofs is None else proofs), **gone}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    take = commands.add_parser("take")
    take.add_argument("--evaluation", required=True, choices=FOLDERS)
    take.add_argument("--candidate", required=True)
    take.add_argument("--into", required=True)
    arguments = parser.parse_args(argv)
    if not re.fullmatch(r"[0-9a-f]{40}", arguments.candidate):
        parser.error("expected a resolved commit")
    found, refused, left = added(arguments.evaluation, arguments.candidate)
    os.makedirs(os.path.join(arguments.into, "tasks"), exist_ok=True)
    for path, content in found.items():
        target = os.path.join(arguments.into, "tasks", path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as file:
            file.write(content)
    with open(os.path.join(arguments.into, "refused.json"), "w",
              encoding="utf-8") as file:
        json.dump(refused, file, indent=1)
    with open(os.path.join(arguments.into, "commits.txt"), "w",
              encoding="utf-8") as file:
        file.write(f"candidate {arguments.candidate}\n"
                   f"main {git('rev-parse', 'HEAD').decode()}")
    print("The candidate's own tasks: " +
          (", ".join(f"`{path}`" for path in sorted(found)) or "none") + ".")
    for name, why in refused.items():
        print(f"\nRefused, so failed for the candidate: `{name}`: {why}.")
    for path in left[:MAX_FILES]:
        print("\nLeft out, since main has a task of that name, which runs as "
              f"main has it: `{' '.join(path.split())[:200]}`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

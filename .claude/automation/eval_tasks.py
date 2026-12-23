#!/usr/bin/env python3
"""Takes a branch's new tasks into an evaluation's run.

An improve pull request proves a change with a task that main's agents
fail, so the evaluation has to run that task before the merge. A branch
supplies only new task files, as data: main's own tasks, its scorers and
its graders stay as they are, and nothing from the branch runs here.

Usage:
  eval_tasks.py take --evaluation NAME --candidate COMMIT --into DIR
      writes the files COMMIT adds under the evaluation's task folders to
      DIR/tasks, by their path under .claude/automation, and names both
      commits in DIR/commits.txt
"""

import argparse
import os
import re
import subprocess
import sys

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
PREFIX = ".claude/automation/"
FOLDERS = {
    "review-eval": ("review-fix/eval/review-tasks/",),
    "edit-eval": ("review-fix/eval/edit-tasks/",
                  "auto-research/eval/edit-tasks/"),
    "implementation-eval": ("auto-research/eval/implement-tasks/",),
}
NAME = re.compile(r"(?:[a-z0-9][a-z0-9-]{0,60}/)?[a-z0-9][a-z0-9-]{0,60}"
                  r"\.(?:json|diff)")
MAX_FILES = 40
MAX_BYTES = 200_000


def git(*arguments, cwd=DIRECTORY):
    return subprocess.run(["git", *arguments], cwd=cwd, check=True,
                          capture_output=True).stdout


def added(evaluation, candidate, cwd=DIRECTORY):
    """{path under .claude/automation: content} for each task file the
    commit has and HEAD does not. ValueError for one that is no plain task
    file."""
    found = {}
    folders = [PREFIX + folder for folder in FOLDERS[evaluation]]
    mains = set(git("ls-tree", "-r", "-z", "--full-tree", "--name-only",
                    "HEAD", "--", *folders, cwd=cwd).decode().split("\0"))
    listed = git("ls-tree", "-r", "-z", "--full-tree", candidate, "--",
                 *folders, cwd=cwd).decode()
    for row in filter(None, listed.split("\0")):
        about, path = row.split("\t", 1)
        if path in mains:
            continue
        mode, kind, blob = about.split()
        folder = next(name for name in folders if path.startswith(name))
        if (mode != "100644" or kind != "blob" or
                not NAME.fullmatch(path[len(folder):])):
            raise ValueError(f"{path} is no plain task file")
        content = git("cat-file", "blob", blob, cwd=cwd)
        if len(content) > MAX_BYTES or len(found) == MAX_FILES:
            raise ValueError(f"{path}: too many or too large task files")
        found[path[len(PREFIX):]] = content
    return found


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
    try:
        found = added(arguments.evaluation, arguments.candidate)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    os.makedirs(os.path.join(arguments.into, "tasks"), exist_ok=True)
    for path, content in found.items():
        target = os.path.join(arguments.into, "tasks", path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as file:
            file.write(content)
    with open(os.path.join(arguments.into, "commits.txt"), "w",
              encoding="utf-8") as file:
        file.write(f"candidate {arguments.candidate}\n"
                   f"main {git('rev-parse', 'HEAD').decode()}")
    print("The candidate's own tasks: " +
          (", ".join(f"`{path}`" for path in sorted(found)) or "none") + ".")
    return 0


if __name__ == "__main__":
    sys.exit(main())

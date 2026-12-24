#!/usr/bin/env python3
"""Checks that the scripts an improve pull request changes have a proof.

CI runs this on the improve agent's pull requests. Each commit that
changes a script names the unit test that shows it, one a line:

  Proof: unit <file without .py>.<Class>.<test>

The test must fail on main's scripts with the pull request's tests beside
them, and pass on the pull request. A commit that only changes text, such
as a brief, needs none (same_code()), and a test cannot prove it either: it
would only look for the new words. It gets a notice titled `text only
<commit>`. A regex and an f-string are no text but code (code_strings()).
Each commit without its proof gets one error annotation titled `unproven
<commit>`. The review loop reads both (improve_evals.py).

Once the review loop has the pull request, a commit without a `Proof:`
line answers the review: only the tests that are named have to hold then.

Usage:
  improve_units.py --base origin/main [--every]   (`--every`: before that)
"""

import argparse
import ast
import os
import re
import subprocess
import sys
import tempfile

import improve_evals

TITLE = "unproven"
PROSE = "text only"
PROOF = re.compile(r"^Proof: *unit +(\w+_test\.\w+\.\w+)[ \t]*$",
                   re.MULTILINE)
SECONDS = 600
# The folders that hold scripts (improve_evals.SCRIPT).
ROOTS = (".claude", "autoloop")


def git(*arguments, cwd="."):
    return subprocess.run(["git", *arguments], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def is_script(path):
    return (bool(improve_evals.SCRIPT.fullmatch(path)) and
            not path.endswith("_test.py"))


def code_strings(tree):
    """The ids of the string constants that the source uses as code, though
    they may hold a space: what a call of `re` gets, such as a pattern, the
    parts of an f-string, such as a run's title, and what is compared."""
    return {id(part) for node in ast.walk(tree)
            if isinstance(node, (ast.JoinedStr, ast.Compare)) or
            isinstance(node, ast.Call) and
            isinstance(node.func, ast.Attribute) and
            isinstance(node.func.value, ast.Name) and
            node.func.value.id == "re"
            for part in ast.walk(node) if isinstance(part, ast.Constant)}


def same_code(before, after):
    """Whether two Python sources differ only in comments and in prose:
    strings with a space in them, such as a docstring or a brief's text,
    but those of code_strings()."""
    def code(source):
        tree = ast.parse(source)
        kept = code_strings(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Expr) and isinstance(
                    node.value, ast.Constant):
                node.value.value = ""            # a docstring
            if (isinstance(node, ast.Constant) and
                    isinstance(node.value, str) and " " in node.value and
                    id(node) not in kept):
                node.value = ""
        return ast.dump(tree)
    try:
        return code(before) == code(after)
    except (SyntaxError, ValueError):
        return False


def commits(base, head, cwd="."):
    """The pull request's commits, oldest first, as GitHub's API gives
    them, for improve_evals.effective()."""
    found = []
    for sha in git("rev-list", "--reverse", f"{base}..{head}",
                   cwd=cwd).split():
        names = git("diff-tree", "--no-commit-id", "--name-only", "-r",
                    "--no-renames", sha, cwd=cwd).splitlines()
        found.append({
            "sha": sha,
            "parents": git("log", "-1", "--format=%P", sha, cwd=cwd).split(),
            "commit": {"message": git("log", "-1", "--format=%B", sha,
                                      cwd=cwd)},
            "files": [{"filename": name} for name in names]})
    return found


def shown(sha, path, cwd):
    result = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=cwd,
                            capture_output=True, text=True, check=False)
    return result.stdout if result.returncode == 0 else ""


def needs_test(commit, cwd="."):
    """Whether the commit changes what a script does."""
    sha = commit["sha"]
    return any(not same_code(shown(f"{sha}^", path, cwd),
                             shown(sha, path, cwd))
               for path in (entry["filename"] for entry in commit["files"])
               if is_script(path))


def passes(tree, test):
    """Whether the one test runs and passes in the checkout `tree`."""
    module = test.split(".")[0]
    for folder, files in ((folder, files) for root in ROOTS for folder, _,
                          files in os.walk(os.path.join(tree, root))):
        if f"{module}.py" in files:
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "unittest", test], cwd=folder,
                    capture_output=True, text=True, check=False,
                    timeout=SECONDS)
            except subprocess.TimeoutExpired:
                return False
            return (result.returncode == 0 and "Ran 1 test" in result.stderr
                    and "skipped" not in result.stderr)
    return False


def check(base, head, cwd="."):
    """Two {commit: why} and a list: the commits whose named test does not
    prove them, those that name none and need one, and those that change
    only a script's text."""
    start = git("merge-base", base, head, cwd=cwd).strip()
    wrong, missing, prose = {}, {}, []
    with tempfile.TemporaryDirectory() as folder:
        trees = {}
        for name, commit in (("main", start), ("head", head)):
            trees[name] = os.path.join(folder, name)
            git("worktree", "add", "--quiet", "--detach", trees[name],
                commit, cwd=cwd)
        try:
            # The pull request's tests, on main's scripts.
            changed = git("diff", "--name-only", "--no-renames",
                          "--diff-filter=AM", start, head, "--", *ROOTS,
                          cwd=cwd).splitlines()
            tests = [path for path in changed
                     if path.endswith("_test.py") or "/testdata/" in path]
            if tests:
                git("checkout", git("rev-parse", head, cwd=cwd).strip(), "--",
                    *tests, cwd=trees["main"])
            for commit in improve_evals.effective(commits(start, head, cwd)):
                named = PROOF.findall(commit["commit"]["message"])
                needed = needs_test(commit, cwd)
                if not needed and any(is_script(entry["filename"])
                                      for entry in commit["files"]):
                    prose.append(commit["sha"])
                    continue
                if not named and needed:
                    missing[commit["sha"]] = (
                        "no `Proof: unit` line names a test of its change")
                for test in named:
                    if not passes(trees["head"], test):
                        wrong[commit["sha"]] = f"{test} does not pass here"
                    elif passes(trees["main"], test):
                        wrong[commit["sha"]] = f"{test} passes on main too"
        finally:
            for tree in trees.values():
                git("worktree", "remove", "--force", tree, cwd=cwd)
    return wrong, missing, prose


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--every", action="store_true")
    arguments = parser.parse_args(argv)
    wrong, missing, prose = check(arguments.base, arguments.head)
    if arguments.every:
        wrong, missing = {**missing, **wrong}, {}
    for kind, found in (("error", wrong), ("warning", missing)):
        for sha, why in found.items():
            print(f"::{kind} title={TITLE} {sha}::{why}")
    for sha in prose:
        print(f"::notice title={PROSE} {sha}::it changes only a script's "
              "text, which no unit test proves")
    if wrong:
        print("Revert each of these commits, or prove it in a new one.")
    elif not missing:
        print("Every change to a script that needs a proof has one.")
    return int(bool(wrong))


if __name__ == "__main__":
    sys.exit(main())

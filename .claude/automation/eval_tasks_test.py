#!/usr/bin/env python3
"""Tests of eval_tasks.py and improve_units.py, on repositories made here.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import eval_tasks  # noqa: E402
import improve_units  # noqa: E402

EDIT = ".claude/automation/review-fix/eval/edit-tasks/"
SCRIPT = ".claude/automation/thing.py"
TEST = ".claude/automation/thing_test.py"
DIFF = """diff --git a/server/a.cpp b/server/a.cpp
new file mode 100644
--- /dev/null
+++ b/server/a.cpp
@@ -0,0 +1 @@
+x
"""


class Repository(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = os.path.join(temp.name, "repository")
        os.makedirs(self.root)
        identity = {f"GIT_{role}_{key}": value for role in
                    ("AUTHOR", "COMMITTER") for key, value in
                    (("NAME", "T"), ("EMAIL", "t@example.invalid"))}
        environment = patch.dict(os.environ, identity)
        environment.start()
        self.addCleanup(environment.stop)
        self.git("init", "-q", "-b", "main")

    def git(self, *arguments):
        return subprocess.run(["git", *arguments], cwd=self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, message, files):
        for path, text in files.items():
            full = os.path.join(self.root, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as file:
                file.write(text)
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")


class TakeTest(Repository):
    def setUp(self):
        super().setUp()
        self.commit("main", {EDIT + "old.json": "{}", "scorer.py": "main"})
        self.git("checkout", "-qb", "branch")

    def added(self, files, evaluation="edit-eval"):
        head = self.commit("branch", files)
        self.git("checkout", "-q", "main")
        return eval_tasks.added(evaluation, head, cwd=self.root)

    def test_only_new_task_files_come_along(self):
        self.assertEqual(self.added({
            EDIT + "new.json": "[1]", EDIT + "old.json": "{changed}",
            "scorer.py": "branch", ".claude/automation/eval_edits.py": "x",
            EDIT.replace("edit", "review") + "a/task.json": "{}"}),
            {"review-fix/eval/edit-tasks/new.json": b"[1]"})

    def test_a_task_in_a_folder(self):
        folder = EDIT.replace("edit-", "review-") + "seen/"
        self.assertEqual(set(self.added(
            {folder + "task.json": "{}", folder + "change.diff": DIFF},
            "review-eval")), {"review-fix/eval/review-tasks/seen/" + name
                              for name in ("task.json", "change.diff")})

    def test_nothing_but_plain_task_files(self):
        for path in ("run.py", "new.json.sh", "a/b/c.json", "UPPER.json"):
            with self.subTest(path), self.assertRaises(ValueError):
                self.git("checkout", "-q", "branch")
                self.added({EDIT + path: "x"})

    def test_a_task_names_only_mains_commits_and_plain_files(self):
        path = EDIT + "new.json"
        main = self.git("rev-parse", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "branch")
        branch = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")

        def check(**task):
            return eval_tasks.checked(path, json.dumps(task), cwd=self.root)
        check(base=main, files=["server/a.cpp"],
              plant=[{"path": "scripts/install.sh"}])
        for task in ({"base": branch}, {"base": "main"}, {"base": None},
                     *({"plant": [{"path": name}]} for name in (
                         "../../k/schema.json", "/etc/passwd", ".git/config",
                         ".claude/settings.json", "a/.claude/x", "a//b", 5)),
                     {"files": ["../x"]}):
            with self.subTest(task), self.assertRaises(ValueError):
                check(**task)

    def test_a_diff_adds_no_settings_and_no_link(self):
        def check(text):
            return eval_tasks.checked("change.diff", text.encode())
        check(DIFF)
        for old, new in (("server/a.cpp", ".claude/settings.json"),
                         ("server/a.cpp", "../a.cpp"),
                         ("100644", "120000"), ("100644", "160000"),
                         ("+++ b/server/a.cpp", "+++ b/.claude/settings.json"),
                         (DIFF, "x")):
            with self.subTest(new), self.assertRaises(ValueError):
                check(DIFF.replace(old, new))

    def test_mains_own_tasks_would_pass(self):
        # The rules fit what a task needs. A full clone can also tell
        # whether each base is a commit of main; CI's shallow one cannot.
        root = os.path.dirname(os.path.dirname(DIRECTORY))
        shallow = subprocess.run(
            ["git", "rev-parse", "--is-shallow-repository"], cwd=root,
            capture_output=True, text=True, check=True).stdout != "false\n"
        real = subprocess.run
        for folders in eval_tasks.FOLDERS.values():
            for folder in folders:
                for place, _, files in os.walk(os.path.join(DIRECTORY,
                                                            folder)):
                    for name in files:
                        full = os.path.join(place, name)
                        with open(full, "rb") as file, \
                                patch.object(eval_tasks.subprocess, "run") \
                                as run:
                            if shallow:
                                run.return_value.returncode = 0
                            else:
                                run.side_effect = real
                            eval_tasks.checked(os.path.relpath(full, root),
                                               file.read(), cwd=root)

    def test_no_link_out_of_the_folder(self):
        os.symlink("/etc/passwd", os.path.join(self.root, EDIT, "new.json"))
        with self.assertRaises(ValueError):
            self.added({})


class UnitsTest(Repository):
    BEFORE = '"""Doc."""\ndef double(n):\n    return n + 2\n'
    AFTER = BEFORE.replace("n + 2", "n * 2")
    TESTS = ("import unittest\nimport thing\n\n\n"
             "class T(unittest.TestCase):\n"
             "    def test_three(self):\n"
             "        self.assertEqual(thing.double(3), 6)\n\n"
             "    def test_two(self):\n"
             "        self.assertEqual(thing.double(2), 4)\n")

    def setUp(self):
        super().setUp()
        self.commit("main", {SCRIPT: self.BEFORE})
        self.git("checkout", "-qb", "improve/x")

    def check(self):
        """Every commit without its proof, and those that name none."""
        wrong, missing = improve_units.check("main", "HEAD", cwd=self.root)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)
        self.missing = set(missing)
        return {**wrong, **missing}

    def said(self, *arguments):
        """The script's exit status and what it printed."""
        out = io.StringIO()
        real = improve_units.check
        with contextlib.redirect_stdout(out), patch.object(
                improve_units, "check",
                lambda base, head: real(base, head, cwd=self.root)):
            status = improve_units.main(["--base", "main", *arguments])
        return status, out.getvalue()

    def test_a_test_that_fails_on_main_proves_the_change(self):
        self.commit("Fix\n\nProof: unit thing_test.T.test_three",
                    {SCRIPT: self.AFTER, TEST: self.TESTS})
        self.assertEqual(self.check(), {})

    def test_a_test_main_passes_or_the_branch_fails_proves_nothing(self):
        for name, why in (("test_two", "passes on main too"),
                          ("test_nine", "does not pass here")):
            sha = self.commit(f"Fix\n\nProof: unit thing_test.T.{name}",
                              {SCRIPT: self.AFTER + f"# {name}\n",
                               TEST: self.TESTS})
            self.assertIn(why, self.check()[sha])

    def test_a_change_without_a_proof_counts_until_the_review(self):
        sha = self.commit("Fix", {SCRIPT: self.AFTER, TEST: self.TESTS})
        self.assertEqual(set(self.check()), {sha})
        self.assertEqual(self.missing, {sha})
        status, text = self.said("--every")
        self.assertEqual(status, 1)
        self.assertIn(f"::error title=unproven {sha}::", text)
        # In the review it only warns, for improve_evals.read_units.
        status, text = self.said()
        self.assertEqual(status, 0)
        self.assertIn(f"::warning title=unproven {sha}::", text)
        self.git("revert", "--no-edit", "HEAD")
        self.assertEqual(self.check(), {})

    def test_text_and_tests_need_none(self):
        self.commit("A brief", {
            SCRIPT: self.BEFORE.replace("Doc.", "Another text.") + "# x\n",
            TEST: self.TESTS, "CLAUDE.md": "x"})
        self.assertEqual(self.check(), {})

    def test_prose_is_no_code_but_a_value_is(self):
        same = improve_units.same_code
        self.assertTrue(same('x = "Read the log."', 'x = "Read it all."'))
        self.assertFalse(same('x = "main"', 'x = "other"'))
        self.assertFalse(same("x = 1", "x = 2"))
        self.assertFalse(same("x = 1", "x = ("))


if __name__ == "__main__":
    unittest.main()

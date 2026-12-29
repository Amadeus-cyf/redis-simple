#!/usr/bin/env python3
"""Tests of eval_tasks.py and improve_units.py, on repositories made here.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from unittest.mock import patch

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.IMPROVE)
import eval_edits  # noqa: E402
import eval_tasks  # noqa: E402
import improve_units  # noqa: E402

EDIT = "autoloop/redis/review-fix/eval/edit-tasks/"
REVIEW = "autoloop/redis/review-fix/eval/review-tasks/"
IMPLEMENT = "autoloop/redis/auto-research/eval/implement-tasks/"
SCRIPT = "autoloop/thing.py"
TEST = "autoloop/thing_test.py"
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
        self.base = self.commit("main", {
            EDIT + "old.json": "{}", "scorer.py": "main",
            "server/b.cpp": "good\n", "autoloop/x.py": "good\n"})
        self.git("checkout", "-qb", "branch")
        # Main's files, as eval_edits.py reads them.
        here = patch.multiple(
            eval_edits, HERE=eval_edits.Path(self.root),
            TASKS=eval_edits.Path(self.root) / "autoloop/redis")
        here.start()
        self.addCleanup(here.stop)

    def take(self, files, evaluation="edit-eval"):
        """(what came along, what was refused); `left` is what was left
        out."""
        self.git("checkout", "-q", "branch")
        head = self.commit("branch", files)
        self.git("checkout", "-q", "main")
        found, refused, self.left = eval_tasks.added(evaluation, head,
                                                     cwd=self.root)
        return found, refused

    def edit(self, **change):
        task = {"about": "x", "brief": "x", "base": self.base,
                "plant": [{"path": "server/b.cpp", "before": "good",
                           "after": "bad"}],
                "checks": [{"send": ["PING"], "is": "+PONG\r\n"}]}
        task.update(change)
        return json.dumps({key: value for key, value in task.items()
                           if value is not None})

    def review(self, diff=DIFF, **change):
        task = {"base": self.base, "title": "x", "body": "x", "about": "x",
                "truth": "bug", "ci_catches": False, "evidence": "x",
                "locations": [{"path": "server/a.cpp", "lines": [1, 1]}],
                "signs": ["x"]}
        return {REVIEW + "seen/task.json": json.dumps(dict(task, **change)),
                REVIEW + "seen/change.diff": diff}

    def test_only_new_task_files_come_along(self):
        new = self.edit()
        self.assertEqual(self.take({
            EDIT + "new.json": new, EDIT + "old.json": "{changed}",
            "scorer.py": "branch", "autoloop/engine/eval_edits.py": "x",
            REVIEW + "a/task.json": "{}"}),
            ({"review-fix/eval/edit-tasks/new.json": new.encode()}, {}))

    def test_a_task_in_a_folder(self):
        found, refused = self.take(self.review(), "review-eval")
        self.assertEqual(refused, {})
        self.assertEqual(set(found), {"review-fix/eval/review-tasks/seen/" +
                                      name for name in ("task.json",
                                                        "change.diff")})

    def test_a_bad_task_goes_and_the_others_stay(self):
        for number, path in enumerate(("run.py", "new.json.sh", "a/b/c.json",
                                       "UPPER.json")):
            with self.subTest(path):
                found, refused = self.take({
                    EDIT + path: "x", EDIT + f"good{number}.json":
                    self.edit()})
                self.assertEqual(len(refused), number + 1)
                self.assertEqual(len(found), number + 1)

    def test_an_edit_task_no_instruction_can_answer(self):
        for name, change in (
                ("exact", {"exact": True, "checks": None}),
                ("requires", {"requires": [{"path": "server/b.cpp",
                                            "pattern": "good"}]}),
                ("nothing-planted", {"plant": [],
                                     "files": ["server/b.cpp"]}),
                ("no-plant", {"plant": [{"path": "server/b.cpp",
                                         "before": "absent",
                                         "after": "bad"}]}),
                ("no-base", {"base": "f" * 40}),
                ("not-a-text", {"checks": [{"send": ["PING"], "is": 5}]})):
            with self.subTest(name):
                found, refused = self.take({EDIT + f"{name}.json":
                                            self.edit(**change)})
                self.assertIn(name, refused)
                self.assertEqual(found, {})
        self.assertIn("dictate", refused["exact"])
        self.assertIn("main's own bug", refused["nothing-planted"])

    def test_no_file_takes_mains_own_task_out(self):
        # A refused task is in no check for harm, so whatever a branch adds
        # under the name of one of main's, main's runs as it is.
        research = EDIT.replace("review-fix", "auto-research")
        self.git("checkout", "-q", "main")
        self.commit("main's tasks", {
            path + end: "{}" for path in (REVIEW + "seen", IMPLEMENT + "slow")
            for end in ("/task.json", "/change.diff")})
        self.git("checkout", "-q", "branch")
        self.git("merge", "-q", "main")
        for evaluation, paths in (
                ("review-eval", (REVIEW + "seen/notes.json",
                                 REVIEW + "seen/run.sh",
                                 REVIEW + "seen.json")),
                ("edit-eval", (research + "old.json",
                               EDIT + "old/notes.json")),
                ("implementation-eval", (IMPLEMENT + "slow/notes.json",
                                         IMPLEMENT + "slow/a/b.json"))):
            for path in paths:
                with self.subTest(path):
                    self.assertEqual(self.take({path: self.edit()},
                                               evaluation), ({}, {}))
                    self.assertIn(path, self.left)
        # A name that only the branch uses, twice, is the branch's failure.
        _, refused = self.take({EDIT + "twice.json": self.edit(),
                                research + "twice.json": self.edit()})
        self.assertIn("two of the branch's", refused["twice"])

    def test_a_review_task_holds_together_on_its_base(self):
        for change in ({"signs": []}, {"diff": DIFF.replace(
                "new file mode 100644\n", "").replace(
                    "/dev/null", "a/server/a.cpp")}):
            with self.subTest(change):
                found, refused = self.take(self.review(**change),
                                           "review-eval")
                self.assertEqual((found, list(refused)), ({}, ["seen"]))

    def test_a_review_task_about_the_automations_scripts(self):
        script = "autoloop/new.py"
        found, refused = self.take(self.review(
            DIFF.replace("server/a.cpp", script),
            locations=[{"path": script, "lines": [1, 1]}]), "review-eval")
        self.assertEqual((len(found), refused), (2, {}))
        for path in (script, "autoloop/a/b/README.md",
                     ".claude/automation/old.py"):
            self.assertTrue(eval_tasks.plain(path, "review-eval"), path)
            self.assertFalse(eval_tasks.plain(path, "edit-eval"), path)
        for path in ("autoloop/redis/eval/change-rubric.md",
                     "autoloop/redis/review-fix/eval/x.py",
                     "autoloop/engine/review-fix/eval_review.py",
                     "autoloop/engine/review-fix/testdata/x.md",
                     "autoloop/CLAUDE.md",
                     "autoloop/x/.claude/a.py",
                     "autoloop/../settings.py",
                     "autoloop/x.json", ".claude/settings.json",
                     ".claude/agents/auto-fix.md",
                     ".claude/skills/x/SKILL.md", "a/.claude/automation/x.py"):
            self.assertFalse(eval_tasks.plain(path, "review-eval"), path)

    def test_a_slowdown_worth_finding_and_none_of_its_own(self):
        def task(**change):
            return {IMPLEMENT + "slow/task.json": json.dumps(dict({
                "base": self.base, "about": "x", "level": "easy",
                "plants": ["double-lookup", "zadd-member-copy"],
                "best": ["double-lookup"]}, **change))}
        self.assertEqual(self.take(task(), "implementation-eval")[1], {})
        # The ZADD copy costs 1%, and the right choice leaves it alone.
        for change in ({"best": ["zadd-member-copy"]},
                       {"best": ["double-lookup", "zadd-member-copy"]},
                       {"plants": ["zadd-member-copy"],
                        "best": ["zadd-member-copy"]},
                       {"plants": ["mine"], "best": ["mine"]}):
            with self.subTest(change):
                self.assertIn("slow", self.take(task(**change),
                                                "implementation-eval")[1])
        _, refused = self.take({IMPLEMENT + "plants/mine.json": "{}"},
                               "implementation-eval")
        self.assertIn("the owner's to add", refused["plants"])

    def test_the_command_leaves_both_lists(self):
        head = self.commit("branch", {EDIT + "good.json": self.edit(),
                                      EDIT + "bad.json": "{}",
                                      EDIT + "old/notes.json": "{}"})
        into = os.path.join(self.root, "added")
        real = eval_tasks.added
        out = io.StringIO()
        with patch.object(eval_tasks, "added", lambda *where: real(
                *where, cwd=self.root)), contextlib.redirect_stdout(out):
            self.git("checkout", "-q", "main")
            self.assertEqual(eval_tasks.main([
                "take", "--evaluation", "edit-eval", "--candidate", head,
                "--into", into]), 0)
        self.assertEqual(os.listdir(os.path.join(
            into, "tasks/review-fix/eval/edit-tasks")), ["good.json"])
        refused = eval_tasks.refusals(os.path.join(into, "refused.json"))
        self.assertEqual(list(refused), ["bad"])
        self.assertIn("Refused, so failed for the candidate: `bad`",
                      out.getvalue())
        self.assertIn("Left out, since main has a task of that name, which "
                      f"runs as main has it: `{EDIT}old/notes.json`.",
                      out.getvalue())
        self.assertEqual(eval_tasks.refusals(into + "/none.json"), {})
        self.assertEqual(eval_tasks.outcomes({"a": {"main": [True]}}, refused),
                         {table: {"a": {"main": [True]}, "bad": {
                             "refused": refused["bad"]}}
                          for table in ("tasks", "proofs")})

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

    def test_mains_own_tasks_are_mostly_ones_a_branch_could_add(self):
        # The refusals fit real tasks: only what they name is refused.
        found = {}
        for evaluation, folder in (("review-eval", REVIEW),
                                   ("implementation-eval", IMPLEMENT)):
            place = os.path.join(
                eval_tasks.loop_paths.PROJECT,
                os.path.relpath(folder, eval_tasks.PREFIX))
            for name in sorted(os.listdir(place)):
                files = {}
                for file in os.listdir(os.path.join(place, name)):
                    with open(os.path.join(place, name, file), "rb") as data:
                        files[f"{name}/{file}"] = data.read()
                if name != "plants":
                    with patch.object(eval_tasks, "unapplied",
                                      return_value=[]):
                        found[name] = eval_tasks.problem(evaluation, name,
                                                         files)
        self.assertEqual({why for why in found.values()}, {None}, found)

    def test_no_link_out_of_the_folder(self):
        os.symlink("/etc/passwd", os.path.join(self.root, EDIT, "new.json"))
        self.assertEqual(self.take({}), ({}, {
            "new": f"{EDIT}new.json is no plain task file"}))


class VetTest(unittest.TestCase):
    def test_the_replies_tell_broken_from_mains_own_code(self):
        case = eval_edits.task("mget-null")
        broken, good = eval_edits.planted(case), eval_edits.original(case)
        for answers, told in ((("failed", "passed"), True),
                              (("passed", "passed"), False),
                              (("unconfigured", "passed"), False),
                              (("failed", "unconfigured"), False),
                              (("failed", "failed"), False)):
            says = dict(zip((json.dumps(broken), json.dumps(good)), answers))
            with patch.object(eval_edits, "replies", lambda _, files, __: says[
                    json.dumps(files)]):
                self.assertEqual(eval_edits.tells(case, None), told)

    def test_a_task_that_tells_nothing_is_refused_and_leaves(self):
        with tempfile.TemporaryDirectory() as folder:
            here, into = (eval_edits.Path(folder) / name
                          for name in ("here", "into"))
            for root in (here, into / "tasks"):
                place = root / "review-fix/eval/edit-tasks"
                place.mkdir(parents=True)
                for name in ("good", "bad"):
                    (place / f"{name}.json").write_text("{}")
            (into / "refused.json").write_text('{"older": "x"}')
            with patch.multiple(
                    eval_edits, HERE=here, TASKS=here, image=unittest.mock.DEFAULT,
                    tells=lambda case, _: case["name"] == "good"), \
                    patch.object(eval_edits.subprocess, "run") as git, \
                    contextlib.redirect_stdout(io.StringIO()):
                eval_edits.vet(into)
                self.assertEqual(sorted(eval_edits.names()), ["good"])
            self.assertEqual(git.call_count, 6)
            self.assertEqual(set(eval_tasks.refusals(into / "refused.json")),
                             {"older", "bad"})
            self.assertEqual(len(list(into.glob("tasks/*/eval/*/*"))), 1)

    def test_without_a_new_task_nothing_is_built(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(
                eval_edits, "image") as image:
            eval_edits.vet(eval_edits.Path(folder))
            image.assert_not_called()


class WorkflowsTest(unittest.TestCase):
    def test_a_refused_task_runs_nowhere_and_is_scored(self):
        folder = os.path.join(DIRECTORY, "..", "..", ".github", "workflows")
        for name in eval_tasks.FOLDERS:
            with open(os.path.join(folder, f"{name}.yml"),
                      encoding="utf-8") as file:
                text = file.read()
            self.assertIn(f"take --evaluation {name}", text)
            # The plan leaves it out, and the scorer says so.
            self.assertEqual(text.count("--refused added/refused.json"), 1)
            self.assertEqual(text.count(
                '--refused "${RUNNER_TEMP}/added/refused.json"'), 1)
            # GitHub fails a job whose matrix is empty, unless it is skipped.
            jobs = re.split(r"\n  (?=\w+:\n)", text.split("\njobs:", 1)[1])
            for job in jobs:
                if "fromJSON(needs.plan.outputs.matrix)" in job:
                    self.assertIn("needs.plan.outputs.matrix != '[]'",
                                  job.split("strategy:")[0], name)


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
        wrong, missing, self.prose = improve_units.check(
            "main", "HEAD", cwd=self.root)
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
                              {SCRIPT: self.AFTER + f"\n\n{name} = 1\n",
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
        text = {SCRIPT: self.BEFORE.replace("Doc.", "Another text.") + "# x\n",
                TEST: self.TESTS, "CLAUDE.md": "x"}
        sha = self.commit("A brief", text)
        self.assertEqual((self.check(), self.prose), ({}, [sha]))
        self.assertIn(f"::notice title=text only {sha}::", self.said()[1])
        self.commit("A test", {TEST: self.TESTS + "# x\n"})
        self.assertEqual((self.check(), self.prose), ({}, [sha]))

    def test_a_test_that_looks_for_the_new_words_proves_no_text(self):
        sha = self.commit("A brief\n\nProof: unit thing_test.T.test_two", {
            SCRIPT: self.BEFORE.replace("Doc.", "New words."),
            TEST: self.TESTS})
        self.assertEqual((self.check(), self.prose), ({}, [sha]))

    def test_a_regex_is_code_whose_test_runs(self):
        # Its spaces make no prose of it: one test proves it, one does not.
        def script(names):
            return ('import re\nKIND = re.compile(r"^Kind: (' + names +
                    ')$")\n')
        tests = ("import unittest\nimport thing\n\n\n"
                 "class T(unittest.TestCase):\n"
                 "    def test_new(self):\n"
                 "        self.assertTrue(thing.KIND.match('Kind: c'))\n\n"
                 "    def test_old(self):\n"
                 "        self.assertTrue(thing.KIND.match('Kind: a'))\n")
        self.git("checkout", "-q", "main")
        self.commit("A script", {SCRIPT: script("a|b")})
        for name, why in (("test_new", None),
                          ("test_old", "passes on main too")):
            with self.subTest(name):
                self.git("checkout", "-qB", "improve/x", "main")
                sha = self.commit(f"Fix\n\nProof: unit thing_test.T.{name}",
                                  {SCRIPT: script("a|b|c"), TEST: tests})
                found = self.check()
                self.assertEqual(self.prose, [])
                self.assertEqual(set(found), {sha} if why else set())
                self.assertIn(why or "", found.get(sha, ""))

    def test_prose_is_no_code_but_a_value_is(self):
        same = improve_units.same_code
        self.assertTrue(same('x = "Read the log."', 'x = "Read it all."'))
        self.assertFalse(same('x = "main"', 'x = "other"'))
        self.assertFalse(same("x = 1", "x = 2"))
        # A string that the source uses as code is none either.
        for code in ('re.compile(r"^Kind: ({})$")',
                     're.sub(NAME + r" #({}) ", "", x)',
                     're.compile("|".join(("run {}", "x y")))',
                     'f"{{name}} on {}"', 'x == "not {}"',
                     '"not {}" in x'):
            self.assertFalse(same(code.format("a"), code.format("b")), code)
            self.assertTrue(same(code.format("a"), code.format("a")), code)
        self.assertTrue(same('say("Read the log.")', 'say("Read it all.")'))
        self.assertFalse(same("x = 1", "x = ("))


if __name__ == "__main__":
    unittest.main()

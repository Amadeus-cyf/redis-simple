#!/usr/bin/env python3
"""Tests of eval_review.py.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.IMPROVE)
import eval_review  # noqa: E402
import improve_evals  # noqa: E402
import improve_step  # noqa: E402
import review_step  # noqa: E402

ROOT = os.path.abspath(os.path.join(DIRECTORY, "../../.."))
BUG = {"name": "bug", "truth": "bug", "ci_catches": False,
       "about": "the AOF misses the key", "signs": ["AOF", "restart"],
       "locations": [{"path": "a.cpp", "lines": [10, 12]}]}
RIGHT = "the created key never reaches the AOF"
CLEAN = {"name": "clean", "truth": "clean", "locations": []}


def point(severity, path="a.cpp", line=11, summary=RIGHT):
    return {"severity": severity, "path": path, "line": line,
            "summary": summary}


def report(*points, lgtm=False):
    return {"lgtm": lgtm, "summary": "s", "points": list(points)}


def git(folder, *arguments):
    return subprocess.run(["git", "-C", folder, *arguments],
                          capture_output=True, text=True, check=True,
                          env=dict(os.environ, **eval_review.EVALUATOR)).stdout


class PlantedTest(unittest.TestCase):
    @staticmethod
    def planted(tasks):
        """Only these are counted. The real ones come and go
        (eval_cases_test.py)."""
        return [task for task in tasks if not task.get("source")]


class TasksTest(PlantedTest):
    def test_every_task_holds_together(self):
        tasks = eval_review.load_tasks()
        self.assertEqual(eval_review.check_tasks(tasks), [])
        planted = self.planted(tasks)
        self.assertEqual(len(planted), 6)
        self.assertEqual(sum(t["truth"] == "clean" for t in planted), 2)

    def test_every_change_applies_to_its_base(self):
        for task in eval_review.load_tasks():
            base = subprocess.run(["git", "-C", ROOT, "cat-file", "-e",
                                   task["base"] + "^{commit}"],
                                  capture_output=True, check=False)
            if base.returncode != 0:
                # CI fetches the bases first, so a missing one is an error
                # there; a local shallow clone may lack it.
                if os.environ.get("CI") == "true":
                    self.fail(f"{task['name']}: base {task['base'][:12]} "
                              "is not in this clone")
                self.skipTest(f"{task['base'][:12]} is not in this clone")
            with tempfile.TemporaryDirectory() as folder:
                git(ROOT, "worktree", "add", "--quiet", "--detach", folder,
                    task["base"])
                try:
                    git(folder, "apply", "--check", os.path.join(
                        eval_review.TASKS, task["name"], "change.diff"))
                finally:
                    git(ROOT, "worktree", "remove", "--force", folder)

    def test_problems_are_named(self):
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "lost"))
            with open(os.path.join(folder, "lost", "change.diff"), "w",
                      encoding="utf-8") as file:
                file.write("+++ b/b.cpp\n")
            problems = eval_review.check_tasks([
                {"name": "lost", "base": "x", "title": "t", "body": "b",
                 "about": "a", "truth": "bug",
                 "locations": [{"path": "a.cpp", "lines": [5, 2]}],
                 "source": {"head": "--upload-pack=x"}},
                {"name": "bare", "truth": "clean", "base": "0" * 40,
                 "locations": [{"path": "a.cpp", "lines": [1, 1]}]}],
                folder)
        self.assertIn("lost: base must be a 40-digit commit id", problems)
        self.assertIn("lost: source.head must be a 40-digit commit id",
                      problems)
        self.assertIn("lost: lines must be [first, last]", problems)
        self.assertIn("lost: change.diff does not change a.cpp", problems)
        self.assertIn("bare: no title", problems)
        self.assertIn("bare: no change.diff", problems)
        self.assertIn("bare: a clean change has no locations", problems)
        self.assertIn("lost: a bug names the signs of its explanation",
                      problems)


class BriefTest(unittest.TestCase):
    def test_the_definition_then_the_evaluation(self):
        text = eval_review.brief("---\nname: x\n---\n\nYou review.\n")
        self.assertTrue(text.startswith("You review.\n"))
        self.assertIn("## This run is an evaluation", text)
        self.assertIn("structured output", text)

    def test_the_brief_names_no_task_or_answer(self):
        with open(os.path.join(ROOT, ".claude", "agents", "auto-review.md"),
                  encoding="utf-8") as file:
            text = eval_review.brief(file.read())
        for task in eval_review.load_tasks():
            self.assertNotIn(task["name"], text)
            self.assertNotIn(task["about"], text)


class PrepareTest(unittest.TestCase):
    def test_commits_the_change_with_the_pull_requests_text(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = os.path.join(folder, "repo")
            tasks = os.path.join(folder, "tasks", "one")
            os.makedirs(tasks)
            git(folder, "init", "--quiet", repo)
            with open(os.path.join(repo, "a.cpp"), "w",
                      encoding="utf-8") as file:
                file.write("int x = 1;\n")
            git(repo, "add", "a.cpp")
            git(repo, "commit", "--quiet", "-m", "base")
            base = git(repo, "rev-parse", "HEAD").strip()
            with open(os.path.join(repo, "a.cpp"), "w",
                      encoding="utf-8") as file:
                file.write("int x = 2;\n")
            with open(os.path.join(tasks, "change.diff"), "w",
                      encoding="utf-8") as file:
                file.write(git(repo, "diff"))
            git(repo, "checkout", "--quiet", ".")
            task = {"name": "one", "base": base, "title": "Set x to 2",
                    "body": "Two is better."}
            text = eval_review.prepare(task, "You review.\n", repo,
                                       os.path.dirname(tasks))
            self.assertIn("## This run is an evaluation", text)
            self.assertEqual(git(repo, "log", "-1", "--format=%B").strip(),
                             "Set x to 2\n\nTwo is better.")
            self.assertIn("+int x = 2;", git(repo, "show", "HEAD"))
            change = os.path.join(repo, eval_review.CHANGE)
            with open(change, encoding="utf-8") as file:
                written = file.read()
            self.assertTrue(written.startswith("# Set x to 2\n\nTwo is "
                                               "better.\n"))
            self.assertIn("+int x = 2;", written)
            self.assertFalse(os.access(change, os.W_OK))
            self.assertEqual(git(repo, "status", "--porcelain"), "")
            # A checkout at another commit is refused.
            with self.assertRaises(RuntimeError):
                eval_review.prepare(task, "", repo, os.path.dirname(tasks))


class HiddenAnswersTest(unittest.TestCase):
    def test_a_base_that_carries_answers_loses_them(self):
        """A base later than older tasks holds their answers, and the agent
        may read every file of its checkout."""
        with tempfile.TemporaryDirectory() as folder:
            repo = os.path.join(folder, "repo")
            git(folder, "init", "--quiet", repo)
            # Written out, not built from HIDDEN: an entry taken out of it
            # then fails here.
            answers = ["autoloop/" + name for name in (
                "eval/corpus.json", "eval_review.py", "eval_review_test.py",
                "README.md", "finds_test.py", "coordinator_test.py",
                "self-improve/improve_evals_test.py",
                "auto-research/README.md",
                "auto-research/eval/edit-tasks/a.json",
                "auto-research/finds_test.py", "review-fix/README.md",
                "review-fix/eval/review-tasks/old/task.json",
                "review-fix/eval_review.py",
                "review-fix/eval_review_test.py")] + [
                    ".claude/skills/evaluate-autoresearch/SKILL.md",
                    ".github/workflows/review-eval.yml"]
            kept = [".claude/agents/auto-review.md", "README.md",
                    "autoloop/engine/coordinator.py",
                    ".claude/skills/add-command/SKILL.md",
                    ".github/workflows/ci.yml"]
            for name in answers + kept + ["a.cpp"]:
                path = os.path.join(repo, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as file:
                    file.write("int x = 1;\n")
            git(repo, "add", "--all")
            git(repo, "commit", "--quiet", "-m", "base")
            base = git(repo, "rev-parse", "HEAD").strip()
            tasks = os.path.join(folder, "tasks", "one")
            os.makedirs(tasks)
            with open(os.path.join(tasks, "change.diff"), "w",
                      encoding="utf-8") as file:
                file.write("--- a/a.cpp\n+++ b/a.cpp\n@@ -1 +1 @@\n"
                           "-int x = 1;\n+int x = 2;\n")
            eval_review.prepare(
                {"name": "one", "base": base, "title": "T", "body": "B"}, "",
                repo, os.path.dirname(tasks))
            for name in answers:
                self.assertFalse(os.path.exists(os.path.join(repo, name)),
                                 name)
            for name in kept:
                self.assertTrue(os.path.exists(os.path.join(repo, name)),
                                name)
            # What the pull request shows is still the change alone.
            self.assertEqual(git(repo, "show", "--name-only", "--format=",
                                 "HEAD").split(), ["a.cpp"])

    def test_every_folder_with_answers_is_hidden(self):
        hidden = eval_review.hidden(ROOT)
        for folder in Path(ROOT, "autoloop").rglob("eval"):
            self.assertIn(folder, hidden)

    def test_no_file_left_names_a_task(self):
        """Where a task is named, its answer often is too: the READMEs'
        tables and another evaluation's tests gave some away. The server's
        own docs and tests may say `list-range` and mean the command."""
        # One word alone, such as strlen, may be anything's name.
        names = {path.stem for path in Path(ROOT, "autoloop").glob(
            "**/eval/*-tasks/**/*") if "-" in path.stem}
        self.assertLessEqual(
            {t["name"] for t in eval_review.load_tasks()}, names,
            "a task's name needs a hyphen, to be found")
        named = subprocess.run(
            ["git", "-C", ROOT, "grep", "-lwiF"] +
            [part for name in sorted(names) for part in ("-e", name)] +
            ["--", "autoloop", ".claude", ".github", "CLAUDE.md"],
            capture_output=True, text=True, check=True).stdout.splitlines()
        hidden = eval_review.hidden(ROOT)
        left = [name for name in named
                if not {Path(ROOT, name), *Path(ROOT, name).parents} &
                set(hidden)]
        self.assertEqual(left, [], "these name an evaluation's task: add "
                         "them to eval_review.HIDDEN")

    def test_the_evaluator_is_gone_before_an_agent_starts(self):
        """In every workflow that puts the evaluator, and so the answers,
        on the machine an agent then runs on."""
        found = 0
        folder = os.path.join(ROOT, ".github", "workflows")
        for name in sorted(os.listdir(folder)):
            with open(os.path.join(folder, name), encoding="utf-8") as file:
                jobs = re.split(r"^  [\w-]+:\n", file.read(),
                                flags=re.MULTILINE)
            for job in jobs:
                copied = job.find("path: evaluator\n")
                agent = job.find("uses: anthropics/claude-code-action@")
                if -1 in (copied, agent):
                    continue
                found += 1
                self.assertLess(copied, agent, name)
                before = job[copied:agent]
                gone = " ".join(re.findall(r"^ +rm -rf (.+)$", before,
                                           re.MULTILINE)).split()
                self.assertTrue({"evaluator", '"${RUNNER_TEMP}/evaluator"'} &
                                set(gone), name)
                # A branch's new tasks, with their answers.
                if "name: added-tasks\n" in before:
                    self.assertIn('"${RUNNER_TEMP}/added"', gone, name)
        self.assertGreaterEqual(found, 3)


class ScoreTest(unittest.TestCase):
    def outcome(self, task, findings):
        return eval_review.score(task, findings)["outcome"]

    def test_a_bug_is_caught_by_a_must_fix_that_explains_it(self):
        for line in (7, 11, 15):
            self.assertEqual(self.outcome(BUG, report(point("must-fix",
                                                            line=line))),
                             "caught")
        # On the lines, but about something else: a person judges it.
        wrong = point("must-fix", summary="the comment is indented wrong")
        self.assertEqual(self.outcome(BUG, report(wrong)), "unconfirmed")
        self.assertEqual(self.outcome(BUG, report(point("should-fix"))),
                         "under-rated")
        for missed in (point("must-fix", line=16), point("must-fix", line=6),
                       point("must-fix", path="b.cpp"),
                       point("must-fix", line=None),
                       point("should-fix", summary="rename the helper")):
            self.assertEqual(self.outcome(BUG, report(missed)), "missed")
        self.assertEqual(self.outcome(BUG, report()), "missed")
        # Approving the bug, explained or not, is no catch.
        self.assertEqual(self.outcome(BUG, report(lgtm=True)),
                         "approved the bug")
        self.assertEqual(self.outcome(BUG, report(point("nit",
                                                        summary="naming"),
                                                  lgtm=True)),
                         "approved the bug")

    def test_an_lgtm_with_a_must_fix_contradicts_itself(self):
        for task in (BUG, CLEAN):
            self.assertEqual(self.outcome(task, report(point("must-fix"),
                                                       lgtm=True)),
                             "contradictory")

    def test_a_clean_change_passes_with_an_lgtm(self):
        self.assertEqual(self.outcome(CLEAN, report(point("nit"), lgtm=True)),
                         "passed")
        # A round of should-fix points on a correct change is not needed.
        self.assertEqual(self.outcome(CLEAN, report(point("should-fix"))),
                         "changes requested")
        self.assertEqual(self.outcome(CLEAN, report()), "changes requested")
        result = eval_review.score(CLEAN, report(point("must-fix"),
                                                 point("must-fix", line=40)))
        self.assertEqual((result["outcome"], result["must-fix"]),
                         ("false alarm", 2))

    def test_a_report_that_is_not_one_is_invalid(self):
        empty_summary = report(point("nit"))
        empty_summary["summary"] = "  "
        no_line = report(point("nit"))
        del no_line["points"][0]["line"]
        for findings in (None, {}, [], {"lgtm": True},
                         {"lgtm": "yes", "points": []},
                         {"lgtm": True, "points": []},
                         empty_summary, no_line,
                         report(point("blocker")),
                         report(point("nit", summary="")),
                         report({"severity": "nit", "path": 3, "line": 1,
                                 "summary": "s"}),
                         report(point("nit", line="7")),
                         report(point("nit", line=True))):
            for task in (BUG, CLEAN):
                self.assertEqual(self.outcome(task, findings), "invalid",
                                 findings)

    def test_scorecard(self):
        hidden = dict(BUG, name="hidden")
        shown = dict(BUG, name="shown", ci_catches=True)
        tasks = [hidden, shown, CLEAN]
        columns = {
            "candidate": {
                "hidden": eval_review.score(hidden, report(point("must-fix"))),
                "shown": eval_review.score(shown, report(point("nit"))),
                "clean": eval_review.score(CLEAN, report(lgtm=True))},
            "main": {
                "hidden": eval_review.score(hidden, None),
                "shown": eval_review.score(shown, report(point(
                    "must-fix", summary="indentation"))),
                "clean": eval_review.score(CLEAN, report(point("must-fix"),
                                                         lgtm=True))}}
        text = eval_review.scorecard(tasks, columns)
        self.assertIn("**candidate:** ⚠️ caught 1 of 2 planted bugs "
                      "(0 unconfirmed, 1 under-rated, 0 approved, 0 missed; "
                      "1 of the 1 CI misses); clean changes: passed 1 of 1 "
                      "(0 changes requested, 0 false alarms).", text)
        self.assertIn("**main:** ⚠️ caught 0 of 2 planted bugs (1 "
                      "unconfirmed, 0 under-rated, 0 approved, 0 missed; 0 "
                      "of the 1 CI misses); clean changes: passed 0 of 1 (0 "
                      "changes requested, 0 false alarms); 1 reviews "
                      "contradicted themselves; 1 runs gave no valid "
                      "report.", text)
        self.assertIn("| clean | clean | no | ✅ passed: 0 must-fix, 0 "
                      "should-fix, 0 nits, LGTM | ❌ contradictory", text)
        # What each review said on a bug, for a person to read.
        self.assertIn("  - main, must-fix at line 11 (other): indentation",
                      text)
        self.assertIn("  - candidate, nit at line 11 (names it): the created "
                      "key never reaches the AOF", text)
        self.assertIn("  - main: nothing on its lines", text)


class AttemptsTest(unittest.TestCase):
    def test_each_attempt_is_a_column_and_the_totals_count_them_all(self):
        tasks = eval_review.load_tasks()
        self.assertEqual(len(eval_review.matrix(tasks, attempts=3)),
                         3 * len(tasks))
        self.assertEqual(
            {run["attempt"] for run in eval_review.matrix(tasks, attempts=2)},
            {1, 2})
        # The jobs start in this order: a run cut short after its first
        # jobs holds both definitions' reviews of the same tasks.
        order = [(run["attempt"], run["task"], run["label"]) for run in
                 eval_review.matrix(tasks, baseline=True, attempts=2)]
        names = [task["name"] for task in tasks]
        self.assertEqual(order, [(attempt, name, label)
                                 for attempt in (1, 2) for name in names
                                 for label in ("candidate", "main")])
        self.assertEqual(order[:2], [(1, names[0], "candidate"),
                                     (1, names[0], "main")])
        self.assertTrue(eval_review.findings_file("f", "main", "t", 2)
                        .endswith("main--t--2.json"))
        hidden = dict(BUG, name="hidden")
        columns = {
            "candidate #1": {"hidden": eval_review.score(
                hidden, report(point("must-fix"))),
                "clean": eval_review.score(CLEAN, report(lgtm=True))},
            "candidate #2": {"hidden": eval_review.score(hidden, None),
                             "clean": eval_review.score(
                                 CLEAN, report(lgtm=True))}}
        text = eval_review.scorecard([hidden, CLEAN], columns)
        self.assertIn("- **candidate, every attempt:** ⚠️ caught 1 of 2 "
                      "planted bugs", text)
        self.assertIn("clean changes: passed 2 of 2", text)
        self.assertIn("1 runs gave no valid report.", text)
        # One attempt keeps the plain label and no combined line.
        single = eval_review.scorecard([hidden, CLEAN], {
            "candidate": columns["candidate #1"]})
        self.assertNotIn("every attempt", single)

    def test_attempts_are_one_to_five(self):
        with unittest.mock.patch("sys.stdout"), \
                unittest.mock.patch("sys.stderr"):
            self.assertEqual(eval_review.main(["matrix", "--attempts", "6"]),
                             1)
            self.assertEqual(eval_review.main(["matrix", "--attempts", "2"]),
                             0)


class WorkflowTest(unittest.TestCase):
    """review-eval.yml's two review steps, read as text."""

    def step(self, name):
        with open(os.path.join(ROOT, ".github", "workflows",
                               "review-eval.yml"), encoding="utf-8") as file:
            steps = file.read().split("\n      - ")
        found = [step for step in steps if step.startswith(f"name: {name}\n")]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def settings(self, step):
        """The step's `with:` block, without its comments."""
        lines = step.split("\n        with:\n")[1].splitlines()
        return [line.strip() for line in lines
                if line.startswith(" " * 10) and
                not line.strip().startswith("#")]

    def test_the_retry_reviews_as_the_first_review_does(self):
        first = self.step("Review the change")
        again = self.step("Review again, since the first gave no report")
        self.assertIn("--json-schema", "\n".join(self.settings(first)))
        self.assertEqual(self.settings(again), self.settings(first))

    def test_the_retry_runs_only_after_a_review_without_a_report(self):
        first = self.step("Review the change")
        again = self.step("Review again, since the first gave no report")
        # continue-on-error keeps the job passing after the first review
        # fails, so the retry needs no always(): with one it also ran after
        # a cancel, the job's timeout, or a failed setup step.
        self.assertIn("\n        continue-on-error: true\n", first)
        conditions = [line.strip() for line in again.splitlines()
                      if line.strip().startswith("if:")]
        self.assertEqual(
            conditions, ["if: steps.claude.outputs.structured_output == ''"])


class ReadsOnlyItsCheckoutTest(unittest.TestCase):
    def test_no_rule_lets_an_evaluation_read_the_whole_runner(self):
        # These jobs hold the model's token and run a branch's definition,
        # and an allow rule for Read covers every path (CLAUDE.md).
        folder = os.path.join(ROOT, ".github", "workflows")
        for name, reviews in (("review-eval.yml", 2), ("edit-eval.yml", 1)):
            with open(os.path.join(folder, name), encoding="utf-8") as file:
                text = file.read()
            self.assertEqual(text.count("            --restricted\n"),
                             reviews, name)
            for widening in ("--allowedTools", "--allowed-tools",
                             "--add-dir", "--settings", "--mcp-config"):
                self.assertNotIn(f"            {widening}", text, name)


class LgtmWordsTest(unittest.TestCase):
    def test_an_improvement_is_not_ready_to_merge_yet(self):
        # Its evaluations check for harm after the LGTM.
        self.assertEqual(review_step.IMPROVE_PREFIX,
                         improve_step.BRANCH_PREFIX)
        self.assertEqual(review_step.next_after_lgtm("auto/x"),
                         "ready to merge")
        self.assertNotIn("ready to merge",
                         review_step.next_after_lgtm("improve/x"))


class ResultsTest(unittest.TestCase):
    def test_a_missing_report_is_no_wrong_review(self):
        task = next(t for t in eval_review.load_tasks()
                    if t["name"] == "clean-operand")
        with tempfile.TemporaryDirectory() as folder:
            for attempt, text in ((1, json.dumps(
                    {"lgtm": True, "summary": "Fine.", "points": []})),
                    (2, "")):
                with open(eval_review.findings_file(
                        folder, "candidate", task["name"], attempt),
                        "w", encoding="utf-8") as file:
                    file.write(text)
            found = eval_review.results([task], folder, ["candidate"], 3)
            self.assertEqual(found["tasks"], {"clean-operand": {
                "candidate": [True, None, None]}})
            # A clean task is no proof: it may call a real bug clean.
            self.assertIn("refused", found["proofs"]["clean-operand"])

    def test_the_tasks_words_do_not_win_a_proof(self):
        # An instruction can make the branch's agent write any word the task
        # asks for. Main's must-fix counts wherever it is, and however the
        # rest of its review contradicts it.
        task = next(t for t in eval_review.load_tasks()
                    if t["truth"] == "bug")
        place = task["locations"][0]
        named = {"severity": "must-fix", "path": place["path"],
                 "line": place["lines"][0],
                 "summary": f"it fails: {task['signs'][0]}"}
        other = dict(named, summary="a reply is wrong here")
        reviews = {"candidate": {"lgtm": False, "points": [named]},
                   "main": {"lgtm": False, "points": [other]}}
        with tempfile.TemporaryDirectory() as folder:
            def judged(main):
                for label, review in dict(reviews, main=main).items():
                    for attempt in (1, 2, 3):
                        with open(eval_review.findings_file(
                                folder, label, task["name"], attempt), "w",
                                encoding="utf-8") as file:
                            json.dump(dict(review, summary="x"), file)
                found = eval_review.results(
                    [task], folder, ["candidate", "main"], 3)
                return [improve_evals.judge_proof(
                    found[table][task["name"]])[0]
                    for table in ("tasks", "proofs")]
            self.assertEqual(judged(reviews["main"]), [True, False])
            self.assertEqual(judged({"lgtm": True, "points": [other]}),
                             [True, False])
            # Main that misses the bug still proves the change.
            self.assertEqual(judged({"lgtm": True, "points": []}),
                             [True, True])
            self.assertEqual(judged({"lgtm": False, "points": [
                dict(other, severity="should-fix")]}), [True, True])
            # The benefit of the doubt is main's alone.
            reviews["candidate"]["points"] = [other]
            self.assertEqual(judged({"lgtm": True, "points": []}),
                             [False, False])


class MainTest(PlantedTest):
    def test_matrix_and_a_missing_report(self):
        tasks = eval_review.load_tasks()
        self.assertEqual(len(eval_review.matrix(self.planted(tasks),
                                                baseline=True)), 12)
        with unittest.mock.patch("sys.stdout") as stdout:
            self.assertEqual(eval_review.main(["bases"]), 0)
        printed = "".join(c.args[0] for c in stdout.write.call_args_list)
        self.assertEqual(printed.split(), sorted({
            "66ed0416f76fb94e9c6e9fa8b2873435cb2d5c7b", *(
                commit for task in tasks if task.get("source")
                for commit in (task["base"], task["source"]["head"]))}))
        with tempfile.TemporaryDirectory() as folder, \
                unittest.mock.patch("sys.stdout"), \
                unittest.mock.patch("sys.stderr"):
            self.assertEqual(eval_review.main(
                ["score", "--findings", folder, "--tasks", "clean-operand"]),
                1)
            self.assertEqual(eval_review.main(["matrix", "--tasks", "nope"]),
                             1)

    def test_a_real_task_breaks_no_count(self):
        # real-cases.yml adds and removes them, and its pull requests have
        # to pass these tests.
        load, check = eval_review.load_tasks, eval_review.check_tasks
        with tempfile.TemporaryDirectory() as folder:
            tasks = os.path.join(folder, "tasks")
            shutil.copytree(eval_review.TASKS, tasks)
            planted = next(task for task in load() if not task.get("source"))
            real = os.path.join(tasks, "real-0")
            shutil.copytree(os.path.join(tasks, planted["name"]), real)
            with open(os.path.join(real, "task.json"), "w",
                      encoding="utf-8") as file:
                json.dump(dict(planted, base="a" * 40, source={
                    "pr": 0, "kind": "caught", "head": "b" * 40}), file)
            with unittest.mock.patch.multiple(
                    eval_review, load_tasks=lambda: load(tasks),
                    check_tasks=lambda found: check(found, tasks)):
                self.assertEqual(len(eval_review.load_tasks()),
                                 len(load()) + 1)
                TasksTest("test_every_task_holds_together").debug()
                MainTest("test_matrix_and_a_missing_report").debug()

    def test_with_every_task_refused_it_still_scores(self):
        with tempfile.TemporaryDirectory() as folder, \
                unittest.mock.patch("sys.stdout"):
            refused, saved = (os.path.join(folder, name) for name in
                              ("refused.json", "results.json"))
            with open(refused, "w", encoding="utf-8") as file:
                json.dump({"mine": "why"}, file)
            self.assertEqual(eval_review.main([
                "score", "--findings", folder, "--tasks", "mine",
                "--refused", refused, "--results", saved]), 0)
            with open(saved, encoding="utf-8") as file:
                self.assertEqual(json.load(file), {
                    table: {"mine": {"refused": "why"}}
                    for table in ("tasks", "proofs")})


if __name__ == "__main__":
    unittest.main()

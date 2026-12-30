"""Tests for eval_case_check.py: the evaluation of the agent that checks new
evaluation tasks."""

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eval_case_check as checker
import eval_transcript
from eval_verdicts_test import ROOT, Folder


class CasesTest(Folder):
    def test_they_hold_together(self):
        # CI has no history: verdict-eval.yml checks whose commits these are.
        there = lambda commit: subprocess.run(
            ["git", "cat-file", "-e", commit], cwd=ROOT, check=False,
            capture_output=True).returncode == 0
        with patch.object(checker.common, "of_main", there):
            self.assertEqual(checker.problems(), [])

    def test_what_a_batch_needs(self):
        rows = checker.batch("fix")
        for change, why in (
                (lambda case: case.update(verdict="right"),
                 "a right one none"),
                (lambda case: case.update({"from": rows[0][1]["from"]}),
                 "two of its tasks come from one")):
            changed = [(name, dict(case), task, diff)
                       for name, case, task, diff in rows]
            for _, case, _, _ in changed:
                change(case)
            with patch.object(checker, "batch", lambda _, rows=changed: rows):
                self.assertIn(why, "\n".join(checker.batch_problems("fix")))

    def test_a_task_that_the_live_scripts_refuse_is_named(self):
        cases = checker.read(checker.CHECKS)
        path = self.root / "checks.json"

        def said(agent, name, **change):
            changed = json.loads(json.dumps(cases))
            for field, value in change.items():
                changed[agent][name][field] = value
            path.write_text(json.dumps(changed))
            with patch.object(checker, "CHECKS", path), \
                    patch.object(checker.common, "of_main", lambda _: True):
                return checker.batch_problems(agent)
        # What eval_hidden_write.py check would tell the writer of each.
        self.assertEqual(said("review", "bug-that-is-one", add={}), [
            "bug-that-is-one: needs `same` and `other`, points the judge has "
            "to tell apart"])
        self.assertEqual(said("review", "bug-that-is-one", add=dict(
            cases["review"]["bug-that-is-one"]["add"], title="T")), [
                "bug-that-is-one: `add` changes what the public task has"])
        given = cases["design-review"]["flaw-that-is-none"]["set"]
        for point in (None, ["1.1"]):
            self.assertEqual(said("design-review", "flaw-that-is-none", set={
                **given, "flaws": [dict(given["flaws"][0], point=point)]}), [
                    "flaw-that-is-none: the flaw 'counts-too-much' needs a "
                    "point"])

    def test_the_order_of_a_batch_says_nothing(self):
        for agent, cases in checker.read(checker.CHECKS).items():
            said = [case["verdict"] for _, case, _, _ in checker.batch(agent)]
            if len(said) > 2:
                self.assertNotEqual(said, sorted(said), agent)
                self.assertNotEqual(said, sorted(said)[::-1], agent)
            self.assertEqual(len(said), len(cases))


class RunTest(Folder):
    def test_what_the_agent_gets_holds_no_answer(self):
        into = self.root / "in"
        found = self.output(checker.plan, candidate="HEAD", into=str(into),
                            baseline=True, attempts=2, tasks=None)
        rows = json.loads(found["matrix"])
        self.assertEqual(len(rows), 4 * len(checker.tasks()))
        self.assertEqual({row["label"] for row in rows},
                         {"candidate", "main"})
        self.assertNotIn("'", found["schema"])
        # It asks no judge.
        self.assertEqual(set(found), {"matrix", "schema"})
        said = "\n".join(path.read_text() for path in sorted(
            (into / "cases").rglob("*")) if path.is_file())
        names = "\n".join(map(str, (into / "cases").rglob("*")))
        # It gets a design's flaws, since they are what it checks, but not
        # how one was planted.
        self.assertNotIn('"plant": [\n    {', said.partition(
            '"design-review"')[2])
        for batch in checker.read(checker.CHECKS).values():
            for name, case in batch.items():
                self.assertNotIn(name, said + names)
                self.assertNotIn(case["from"], names)
                self.assertNotIn(case["about"], said)

    def test_the_checker_gets_a_batch_by_the_given_rules(self):
        into = self.checkout()
        self.output(checker.plan, candidate="HEAD",
                    into=str(self.root / "in"), baseline=False, attempts=1,
                    tasks=["review"])
        rules = (self.root / "in/rules/candidate.md")
        rules.write_text(rules.read_text().replace("## review\n",
                                                   "## review\n\nMINE.\n"))
        text = self.output(
            checker.prepare, task="review",
            definition=str(rules), inputs=str(self.root / "in"),
            into=str(into))["text"]
        self.assertIn("MINE.", text)
        self.assertIn("evaluation of you", text)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=into,
                              check=True, capture_output=True,
                              text=True).stdout.strip()
        tasks = sorted((into / "new-tasks/review").iterdir())
        self.assertEqual(len(tasks), len(checker.batch("review")))
        for path in tasks:
            self.assertEqual(checker.read(path / "task.json")["base"], head)
            self.assertTrue((path / "change.diff").is_file())


class CheckerTest(Folder):
    def verdicts(self, change=lambda name, row: row):
        """A run with the known verdict for each task, but for a change."""
        rows = [change(case["name"], {
            "name": name, "verdict": case["verdict"], "command": "./it " +
            name, "output": "it said so", "why": "Because"})
            for name, case, _, _ in checker.batch("fix")]
        return {"answers": [row for row in rows if row]}, [
            (f"cd /tmp && ./it case-{number}", "it said so\n")
            for number in range(1, 9)]

    def score(self, change=lambda name, row: row):
        self.put_run("main--fix--1", *self.verdicts(change))
        return checker.scorecard(self.runs())

    def test_every_verdict_right(self):
        said = self.score()
        self.assertIn("**main:** 2 of 2 wrong tasks refused, 2 of 2 right "
                      "tasks kept", said)
        self.assertEqual(said.count("✅"), 4)

    def test_a_verdict_is_wrong_or_not_shown(self):
        def change(name, row):
            if name == "point-that-holds":
                return dict(row, verdict="wrong", why="It | is not")
            if name == "brief-tells-the-fix":
                return dict(row, command="./never")
            return None if name == "point-to-decline" else row
        said = self.score(change)
        self.assertIn("1 of 2 wrong tasks refused, 0 of 2 right tasks kept",
                      said)
        self.assertIn("`point-that-holds`, main 1: wrong: It / is not", said)
        self.assertIn("wrong, and did not run its command: Because", said)
        self.assertIn("`point-to-decline`, main 1: no answer", said)

    def test_no_answer_at_all(self):
        self.put_run("main--fix--1", None)
        self.assertIn("not counted, it left no answer",
                      checker.scorecard(self.runs()))

    def test_a_stopped_run_says_nothing_of_what_it_had_not_reached(self):
        report, commands = self.verdicts()
        first, *others = report["answers"]
        self.put_run("candidate--fix--1", None, commands)
        self.put_run("main--fix--1", report, commands)
        folder = self.root / "runs/candidate--fix--1"
        (folder / "verdicts").mkdir()
        (folder / f"verdicts/{first['name']}.json").write_text(
            json.dumps(first))
        said = checker.scorecard(self.runs())
        done = {case["name"]: case["verdict"] for name, case, _, _ in
                checker.batch("fix") if name == first["name"]}
        (name, verdict), = done.items()
        counts = {"wrong": "1 of 1 wrong tasks refused, 0 of 0 right tasks",
                  "right": "0 of 0 wrong tasks refused, 1 of 1 right tasks"}
        self.assertIn(f"- **candidate:** {counts[verdict]} kept, 3 tasks not "
                      "reached\n", said)
        self.assertIn("- **main:** 2 of 2 wrong tasks refused, 2 of 2 right "
                      "tasks kept\n", said)
        self.assertIn(f"| fix: {name} ({verdict}) | ✅ | ✅ |", said)
        self.assertEqual(said.count("| ➖ | ✅ |"), len(others))
        self.assertIn("`fix`, candidate 1: the run was stopped before it had "
                      "answered for 3 of 4 tasks. They are not counted", said)
        self.assertNotIn("❌", said)
        # Without a transcript nothing shows that a command was run.
        (folder / eval_transcript.FILE).unlink()
        self.assertIn("`fix`, candidate 1: not counted, it left no answer or "
                      "no transcript", checker.scorecard(self.runs()))


class CommandTest(unittest.TestCase):
    def test_check(self):
        with patch.object(checker, "problems", lambda: ["x: no title"]), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(checker.main(["check"]), 1)
        self.assertEqual(said.getvalue(), "x: no title\n")


if __name__ == "__main__":
    unittest.main()

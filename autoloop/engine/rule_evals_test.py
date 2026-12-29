"""Tests for rule_evals.py: the small evaluation of an ordinary pull request
that changes an agent's rules."""

import datetime
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.IMPROVE)
import eval_critics  # noqa: E402
import improve_evals  # noqa: E402
import rule_evals  # noqa: E402
from gh_rest import RestError  # noqa: E402

NOW = datetime.datetime(2026, 12, 28, 6, tzinfo=datetime.timezone.utc)
REVIEW, FIX = (f".claude/agents/auto-{name}.md" for name in ("review", "fix"))
RESEARCH = ".claude/agents/auto-research.md"
DESIGN, CHECKER = (eval_critics.RULES[agent] for agent in (
    "design-review", "case-check"))


def file(name, sha="1", status="modified"):
    return {"filename": name, "sha": sha * 40, "status": status}


def pull(number, branch="feature", draft=False):
    return {"number": number, "draft": draft, "head": {
        "ref": branch, "sha": f"{number:040d}",
        "repo": {"full_name": rule_evals.REPOSITORY}},
            "labels": [{"name": "auto-loop"}]}


def run(number, *of, status="completed", days=0, name="review-eval"):
    return {"display_title": f"{name} #{number} {rule_evals.version(*of)} on "
            "the live model", "event": "workflow_dispatch",
            "head_branch": "main", "status": status, "created_at":
            (NOW - datetime.timedelta(days=days)).isoformat().replace(
                "+00:00", "Z")}


class ChooseTest(unittest.TestCase):
    def choose(self, files, pulls=(pull(7),), **runs):
        return rule_evals.choose(
            pulls, lambda number: files, lambda workflow: runs.get(
                workflow.split("-")[0], []), NOW)

    def test_a_version_of_the_rules_runs_once(self):
        rules = file(REVIEW)
        choice, why = self.choose([file("server/db.cpp"), rules])
        self.assertEqual(choice["pr"], 7)
        self.assertIn(REVIEW, why)
        started, = choice["start"]
        self.assertEqual(started["workflow"], "review-eval.yml")
        self.assertEqual(started["key"], rule_evals.version(rules))
        self.assertEqual(started["inputs"], {
            "definition_ref": f"{7:040d}", "baseline": "true",
            "attempts": "1",
            "tasks": rule_evals.SETS[REVIEW]["tasks"]})
        self.assertIsNone(self.choose([rules], review=[run(7, rules)])[0])
        self.assertIsNotNone(self.choose([rules], review=[run(8, rules)])[0])
        self.assertIsNotNone(self.choose(
            [file(REVIEW, "2")], review=[run(7, rules)])[0])

    def test_what_starts_nothing(self):
        rules = file(REVIEW)
        for pulls, files in (([pull(7, draft=True)], [rules]),
                             ([pull(7, "improve/2026-12-27-1")], [rules]),
                             ([pull(7)], [file(REVIEW, status="removed")]),
                             ([pull(7)], [file("CLAUDE.md")])):
            self.assertEqual(self.choose(files, pulls), (
                None, "no rules that no small set has run on"))

    def test_the_caps(self):
        rules = file(REVIEW, "9")
        of = [run(7, file(REVIEW, sha), days=1) for sha in "12"]
        self.assertIsNotNone(self.choose([rules], review=of[:1])[0])
        choice, why = self.choose([rules], review=of)
        self.assertIsNone(choice)
        self.assertIn("#7 had 2 runs", why)
        today = [run(number, rules) for number in (1, 2, 3)]
        self.assertIsNotNone(self.choose([rules], review=today[:2])[0])
        self.assertIn("the most a day",
                      self.choose([rules], review=today)[1])
        # Any evaluation's runs count for the day.
        self.assertIn("the most a day", self.choose(
            [rules], review=today[:2], edit=today[2:])[1])

    def test_a_busy_evaluation_waits_and_another_does_not(self):
        busy = [run(1, file(FIX), status="in_progress", days=1,
                    name="edit-eval")]
        files = [file(FIX), file(REVIEW)]
        self.assertEqual(self.choose(files, edit=busy)[0]["start"][0][
            "workflow"], "review-eval.yml")
        self.assertIn("edit-eval.yml is busy",
                      self.choose(files[:1], edit=busy)[1])

    def test_two_files_of_one_evaluation_share_a_run(self):
        # It keeps one comment: a second run would replace the first's.
        files = [file(RESEARCH), file(FIX)]
        choice, why = self.choose(files)
        started, = choice["start"]
        self.assertEqual(started["key"],
                         rule_evals.version(file(FIX), file(RESEARCH)))
        self.assertEqual(started["inputs"]["tasks"], " ".join(
            rule_evals.SETS[path]["tasks"] for path in (FIX, RESEARCH)))
        self.assertIn(f"{FIX} and {RESEARCH}", why)
        done = run(7, file(FIX), file(RESEARCH), days=1, name="edit-eval")
        self.assertIsNone(self.choose(files, edit=[done])[0])
        # A new version of either is one of both.
        for changed in ([file(FIX, "2"), file(RESEARCH)],
                        [file(FIX), file(RESEARCH, "2")]):
            choice, _ = self.choose(changed, edit=[done])
            self.assertEqual(choice["start"][0]["key"],
                             rule_evals.version(*changed))

    def test_two_agents_of_one_workflow_run_in_turn(self):
        # critic-eval.yml scores one agent a run, each in its own comment.
        files = [file(DESIGN), file(CHECKER)]
        choice, _ = self.choose(files)
        self.assertEqual(choice["start"][0]["inputs"]["agent"],
                         "design-review")
        done = run(7, files[0], days=1, name="critic-eval")
        choice, _ = self.choose(files, critic=[done])
        self.assertEqual(choice["start"][0]["key"],
                         rule_evals.version(files[1]))
        self.assertEqual(choice["start"][0]["inputs"]["agent"], "case-check")

    def test_a_run_by_hand_is_none_of_the_loops(self):
        rules = file(REVIEW)
        for change in ({"event": "push"}, {"head_branch": "x"},
                       {"display_title": "review-eval #7 on the live model"},
                       {"display_title": "review-eval #7 proof-0123456789ab "
                                         "on the live model"}):
            self.assertIsNotNone(self.choose(
                [rules], review=[dict(run(7, rules), **change)])[0], change)


class PendingTest(unittest.TestCase):
    class GitHub:
        def __init__(self, fails=False):
            self.fails = fails

        def get_all(self, path):
            if self.fails:
                raise RestError("HTTP 502")
            return [file(REVIEW)] if path.endswith("/files") else [pull(7)]

        def get(self, path):
            assert "/workflows/" in path
            return {"workflow_runs": []}

    def test_it_waits_while_claude_does(self):
        rest = self.GitHub()
        self.assertEqual(rule_evals.pending(rest, NOW)[0]["pr"], 7)
        self.assertEqual(rule_evals.pending(rest, NOW, limit="a limit"),
                         (None, "Claude waits: a limit"))
        self.assertEqual(
            rule_evals.pending(rest, NOW, pace=lambda: "too fast"),
            (None, "#7 is due, but Claude waits: too fast"))
        self.assertIn("HTTP 502",
                      rule_evals.pending(self.GitHub(True), NOW)[1])


class SetsTest(unittest.TestCase):
    def test_each_names_what_there_is(self):
        """The rules are of an agent, the inputs of its workflow, and the
        tasks are main's and fewer than an improve pull request runs."""
        flows = eval_critics.ROOT / ".github/workflows"
        for path, inputs in rule_evals.SETS.items():
            inputs = dict(inputs)
            workflow = inputs.pop("workflow")
            self.assertTrue((flows.parents[1] / path).is_file(), path)
            flow = (flows / workflow).read_text()
            for name in (*inputs, "definition_ref", "baseline", "attempts",
                         "pr", "key"):
                self.assertRegex(flow, rf"\n      {name}:\n", workflow)
            tasks = set(inputs["tasks"].split())
            if "agent" in inputs:
                self.assertEqual(eval_critics.RULES[inputs["agent"]], path)
                known = eval_critics.tasks_of(inputs["agent"])
            else:
                known = improve_evals.tasks_of(
                    workflow.removesuffix(".yml"), {path}, [])
            self.assertLessEqual(tasks, set(known), path)
        self.assertEqual({path for path in rule_evals.SETS
                          if path in improve_evals.DEFINITIONS},
                         improve_evals.DEFINITIONS)

    def test_the_runs_are_known_by_their_names(self):
        for one in rule_evals.SETS.values():
            flow = (eval_critics.ROOT / ".github/workflows" /
                    one["workflow"]).read_text()
            self.assertRegex(flow, re.escape(
                "${{ inputs.pr != '' && format(' #{0}', inputs.pr) || '' }}"
                "${{ inputs.key != '' && format(' {0}', inputs.key) || '' }}"
            ))


if __name__ == "__main__":
    unittest.main()

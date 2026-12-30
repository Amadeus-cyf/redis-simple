"""Tests for rule_evals.py: the small evaluation of an ordinary pull request
that changes an agent's rules."""

import datetime
import os
import pathlib
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.IMPROVE)
import eval_case_check  # noqa: E402
import eval_change  # noqa: E402
import eval_design_review  # noqa: E402
import improve_evals  # noqa: E402
import rule_evals  # noqa: E402
from gh_rest import RestError  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
NOW = datetime.datetime(2026, 12, 28, 6, tzinfo=datetime.timezone.utc)
REVIEW, FIX = (f".claude/agents/auto-{name}.md" for name in ("review", "fix"))
RESEARCH = ".claude/agents/auto-research.md"
RUBRIC = "autoloop/redis/eval/change-rubric.md"
JUDGED = {eval_design_review.RULES: eval_design_review,
          eval_case_check.RULES: eval_case_check}
DESIGN, CHECKER = JUDGED


def file(name, sha="1", status="modified"):
    return {"filename": name, "sha": sha * 40, "status": status}


def pull(number, branch="feature", draft=False):
    return {"number": number, "draft": draft, "head": {
        "ref": branch, "sha": f"{number:040d}",
        "repo": {"full_name": rule_evals.REPOSITORY}},
            "labels": [{"name": "auto-loop"}]}


def at(**ago):
    return (NOW - datetime.timedelta(**ago)).isoformat().replace(
        "+00:00", "Z")


def run(number, *of, status="completed", days=0, name="review-eval"):
    return {"display_title": f"{name} #{number} {rule_evals.version(*of)} on "
            "the live model", "event": "workflow_dispatch",
            "head_branch": "main", "status": status, "created_at":
            at(days=days), "updated_at": at(days=days, hours=5)}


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

    def test_a_run_that_failed_goes_on(self):
        rules = file(REVIEW)
        for more, again in (({"conclusion": "failure"}, 5),
                            ({"conclusion": "failure", "run_attempt": 2}, 5),
                            ({"conclusion": "failure", "run_attempt": 3},
                             None),
                            # The owner stopped it, or it is at work again.
                            ({"conclusion": "cancelled"}, None),
                            ({"conclusion": None, "status": "in_progress"},
                             None), ({"conclusion": "success"}, None)):
            choice, why = self.choose([rules], review=[
                dict(run(8, rules), id=9, conclusion="failure"),
                dict(run(7, rules), id=5, **more),
                dict(run(7, rules, days=1), id=4, conclusion="failure")])
            self.assertEqual(choice and choice["again"], again, more)
            if again:
                self.assertEqual((choice["pr"], choice["start"]), (7, []))
                self.assertIn("run 5 for #7 run again", why)

    def test_a_failed_run_waits_for_its_turn(self):
        rules = file(REVIEW)
        mine = dict(run(7, rules), id=5, conclusion="failure")
        for found, said in (
                # A newer run would cancel the one that waits.
                ([mine, run(8, rules, status="queued")],
                 "review-eval.yml is busy"),
                ([run(9, rules, status="in_progress", days=1), mine],
                 "review-eval.yml is busy"),
                # The limit that stopped it may last that long.
                ([dict(mine, updated_at=at(hours=4, minutes=59))],
                 "review-eval.yml's run 5 for #7 failed less than 5 hours "
                 "ago"),
                # GitHub refuses it from then on.
                ([dict(mine, created_at=at(days=30))],
                 "no rules that no small set has run on")):
            self.assertEqual(self.choose([rules], review=found), (None, said))
        self.assertEqual(self.choose([rules], review=[dict(
            mine, created_at=at(days=29))])[0]["again"], 5)
        # Another evaluation's run does not hold it, and it holds none.
        files = [file(FIX), rules]
        busy = [run(8, file(FIX), status="queued", name="edit-eval")]
        self.assertEqual(self.choose(files, edit=busy, review=[mine])[0][
            "again"], 5)
        choice, _ = self.choose(files, review=[dict(
            mine, updated_at=at(hours=1))])
        self.assertEqual(choice["start"][0]["workflow"], "edit-eval.yml")
        choice, _ = self.choose([rules, file(DESIGN)], review=[dict(
            mine, updated_at=at(hours=1))])
        self.assertEqual(choice["start"][0]["workflow"],
                         "design-review-eval.yml")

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

    def test_two_agents_with_their_own_evaluations_do_not_wait(self):
        files = [file(DESIGN), file(CHECKER)]
        choice, _ = self.choose(files)
        self.assertEqual(choice["start"][0]["workflow"],
                         "design-review-eval.yml")
        busy = run(7, files[0], status="in_progress",
                   name="design-review-eval")
        choice, _ = self.choose(files, design=[busy])
        started, = choice["start"]
        self.assertEqual(started["workflow"], "case-check-eval.yml")
        self.assertEqual(started["key"], rule_evals.version(files[1]))
        self.assertNotIn("agent", started["inputs"])

    def test_a_changed_rubric_is_compared_with_mains(self):
        choice, _ = self.choose([file(RUBRIC), file(REVIEW)], review=[
            run(7, file(REVIEW))])
        started, = choice["start"]
        self.assertEqual(started, {
            "workflow": "rubric-eval.yml",
            "key": rule_evals.version(file(RUBRIC)), "inputs": {
                "definition_ref": f"{7:040d}", "baseline": "true",
                "attempts": "1", "tasks": rule_evals.SETS[RUBRIC]["tasks"]}})
        done = {"display_title": f"rubric-eval #7 {started['key']}",
                "event": "workflow_dispatch", "head_branch": "main",
                "status": "completed", "created_at": "2026-12-28T01:00:00Z"}
        self.assertIsNone(self.choose([file(RUBRIC)], rubric=[done])[0])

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


    def test_a_rubric_run_a_limit_stopped_starts_again_after_the_reset(self):
        # It has no failed job to run again, and posted nothing.
        rules, reset = file(RUBRIC), int(NOW.timestamp())
        name = f"rubric-eval #7 {rule_evals.version(rules)}"
        mine = dict(run(7, rules), id=5, updated_at="2026-12-28T05:00:00Z",
                    display_title=name)

        class GitHub(self.GitHub):
            asked, artifacts = [], []

            def get_all(self, path):
                return [rules] if path.endswith("/files") else [pull(7)]

            def get(self, path):
                self.asked.append(path)
                if path.endswith("/artifacts?per_page=100"):
                    return {"artifacts": [
                        {"name": name} for name in self.artifacts]}
                return {"workflow_runs": [mine, dict(mine, id=6, **{
                    "display_title": "rubric-eval #7 0123456789ab"})]
                        if "/rubric-eval.yml/" in path else []}

        for artifacts, starts in (
                (["scorecard"], False),
                ([f"usage-limit-{reset + 60}-0"], False),
                ([f"usage-limit-{reset}-0"], True)):
            rest = GitHub()
            rest.asked, rest.artifacts = [], artifacts
            self.assertEqual(bool(rule_evals.pending(rest, NOW)[0]), starts,
                             artifacts)
            # A grading (6) is not looked up.
            self.assertEqual([path for path in rest.asked if "/runs/" in path],
                             [f"repos/{rule_evals.REPOSITORY}/actions/runs/5"
                              "/artifacts?per_page=100"])


class SetsTest(unittest.TestCase):
    def test_each_names_what_there_is(self):
        """The rules are of an agent or a judge, the inputs of its workflow,
        and the tasks are main's."""
        flows = ROOT / ".github/workflows"
        for path, inputs in rule_evals.SETS.items():
            inputs = dict(inputs)
            workflow = inputs.pop("workflow")
            self.assertTrue((flows.parents[1] / path).is_file(), path)
            flow = (flows / workflow).read_text()
            for name in (*inputs, "definition_ref", "baseline", "attempts",
                         "pr", "key"):
                self.assertRegex(flow, rf"\n      {name}:\n", workflow)
            tasks = set(inputs["tasks"].split())
            if path in JUDGED:
                known = JUDGED[path].tasks()
            elif path == RUBRIC:
                known = {task["name"]: task
                         for task in eval_change.load_tasks()}
                # Every dimension that has a planted change, and a clean one.
                self.assertEqual(
                    {name for task in tasks for name in known[task]["expect"]},
                    {name for task in known.values()
                     for name in task["expect"]})
                self.assertTrue(any(not known[task]["expect"]
                                    for task in tasks))
            else:
                known = improve_evals.tasks_of(
                    workflow.removesuffix(".yml"), {path}, [])
            self.assertLessEqual(tasks, set(known), path)
        self.assertEqual({path for path in rule_evals.SETS
                          if path in improve_evals.DEFINITIONS},
                         improve_evals.DEFINITIONS)

    def test_the_runs_are_known_by_their_names(self):
        for path, one in rule_evals.SETS.items():
            flow = (ROOT / ".github/workflows" /
                    one["workflow"]).read_text()
            self.assertRegex(flow, re.escape(
                "${{ inputs.pr != '' && format(' #{0}', inputs.pr) || '' }}"
                "${{ inputs.key != '' && format(' {0}', inputs.key) || '' }}"
            ))


if __name__ == "__main__":
    unittest.main()

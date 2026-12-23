#!/usr/bin/env python3
"""Tests of improve_evals.py: which evaluations the review loop starts for
the week's improvement, and when it starts none.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import os
import sys
import unittest

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import eval_change  # noqa: E402
import improve_evals  # noqa: E402
import review_step  # noqa: E402
from gh_rest import RestError  # noqa: E402

REPOSITORY = improve_evals.REPOSITORY
BASE = f"repos/{REPOSITORY}"
REVIEW = {"filename": ".claude/agents/auto-review.md", "status": "modified",
          "sha": "1" * 40}
RESEARCH = {"filename": ".claude/agents/auto-research.md",
            "status": "modified", "sha": "2" * 40}
FIX = {"filename": ".claude/agents/auto-fix.md", "status": "modified",
       "sha": "3" * 40}
SCRIPT = {"filename": ".claude/automation/coordinator.py",
          "status": "modified", "sha": "4" * 40}


def pull(number, branch="improve/2026-12-20-41", draft=False):
    return {"number": number, "draft": draft,
            "head": {"ref": branch, "sha": f"{number:040x}",
                     "repo": {"full_name": REPOSITORY}}}


def review(head, tag="LGTM", time="2026-12-21T01:00:00Z",
           login="claude[bot]"):
    first = (f"🔍 **Review agent** · LGTM · head {head[:7]}" if tag == "LGTM"
             else f"🔍 **Review agent** · round 1 of 3 · head {head[:7]}")
    return {"body": f"{first}\n\nPoints.", "submitted_at": time,
            "user": {"login": login}, "commit_id": head}


def lgtm_comment(head):
    return {"body": f"{review_step.LGTM_COMMENT} — ready to merge\n\n{head}",
            "user": {"login": "claude[bot]"}}


def run(workflow, number, key, status="completed", branch="main",
        model="claude-opus-5-5"):
    name = workflow.removesuffix(".yml")
    return {"display_title": f"{name} #{number} {key} on {model}",
            "event": "workflow_dispatch", "head_branch": branch,
            "status": status}


def no_runs():
    return {workflow: [] for workflow in improve_evals.WORKFLOWS}


class WorkflowsTest(unittest.TestCase):
    def test_every_evaluation_of_a_definition_but_the_model_judges(self):
        # A new evaluation in eval_change.EVALUATIONS is started too, or
        # this fails: the model judge has its own start (change_judge.py).
        named = {name for _, name, _ in eval_change.EVALUATIONS}
        self.assertEqual(named - set(improve_evals.WORKFLOWS),
                         {"change-eval.yml"})
        self.assertEqual(improve_evals.definitions("edit-eval.yml"),
                         {".claude/agents/auto-fix.md",
                          ".claude/agents/auto-research.md"})

    def test_the_loop_starts_them_as_the_owner_would(self):
        # eval_change.EVALUATIONS says how the owner starts each for a
        # head; the worker's evals job passes those inputs and the
        # baseline, which a before and after needs.
        for _, workflow, inputs in eval_change.EVALUATIONS:
            if workflow in improve_evals.WORKFLOWS:
                self.assertIn("-f definition_ref={head}", inputs, workflow)


class KeyTest(unittest.TestCase):
    PATHS = improve_evals.definitions("review-eval.yml")

    def test_only_the_definitions_an_evaluation_scores_make_its_version(
            self):
        version = improve_evals.key([REVIEW], self.PATHS)
        self.assertRegex(version, r"^[0-9a-f]{12}$")
        # A push that changes only other files, or reorders them, leaves
        # the version as it was.
        self.assertEqual(improve_evals.key([SCRIPT, FIX, REVIEW],
                                           self.PATHS), version)
        self.assertIsNone(improve_evals.key([SCRIPT, FIX], self.PATHS))
        self.assertNotEqual(
            improve_evals.key([dict(REVIEW, sha="5" * 40)], self.PATHS),
            version)

    def test_a_definition_moved_away_counts(self):
        moved = {"filename": ".claude/agents/old-review.md",
                 "previous_filename": ".claude/agents/auto-review.md",
                 "status": "renamed", "sha": "6" * 40}
        self.assertIsNotNone(improve_evals.key([moved], self.PATHS))


class StartedTest(unittest.TestCase):
    def test_only_the_loops_dispatches_from_main_count(self):
        runs = [run("review-eval.yml", 240, "a" * 12),
                run("review-eval.yml", 240, "b" * 12, branch="feature"),
                dict(run("review-eval.yml", 241, "c" * 12), event="push"),
                # The owner's run names no key, and another evaluation's
                # runs are its own.
                {"display_title": "review-eval on claude-opus-5-5",
                 "event": "workflow_dispatch", "head_branch": "main"},
                run("edit-eval.yml", 240, "d" * 12)]
        self.assertEqual(improve_evals.started(runs, "review-eval.yml"),
                         [(240, "a" * 12)])


class LgtmTest(unittest.TestCase):
    HEAD = pull(240)["head"]["sha"]

    def lgtm(self, reviews, comments):
        return improve_evals.lgtm(pull(240), reviews, [], comments)

    def test_the_review_agents_lgtm_on_the_head_with_its_comment(self):
        self.assertTrue(self.lgtm([review(self.HEAD)],
                                  [lgtm_comment(self.HEAD)]))

    def test_no_lgtm_yet_or_an_older_heads_or_an_unfinished_one(self):
        older = "f" * 40
        self.assertFalse(self.lgtm([], []))
        self.assertFalse(self.lgtm([review(self.HEAD, tag="round")],
                                   [lgtm_comment(self.HEAD)]))
        self.assertFalse(self.lgtm([review(older)], [lgtm_comment(older)]))
        # The LGTM review is there, its comment is not yet: the loop's
        # final check finishes it first.
        self.assertFalse(self.lgtm([review(self.HEAD)], []))
        # A round after the LGTM takes it back.
        self.assertFalse(self.lgtm(
            [review(self.HEAD), review(self.HEAD, tag="round",
                                       time="2026-12-21T02:00:00Z")],
            [lgtm_comment(self.HEAD)]))

    def test_a_strangers_lgtm_is_none(self):
        stranger = dict(review(self.HEAD), user={"login": "someone"},
                        author_association="NONE")
        self.assertFalse(self.lgtm([stranger], [lgtm_comment(self.HEAD)]))


class ChooseTest(unittest.TestCase):
    def test_each_evaluation_of_a_changed_definition_once(self):
        start, held = improve_evals.choose(240, [RESEARCH, SCRIPT],
                                           no_runs())
        self.assertEqual([item["workflow"] for item in start],
                         ["edit-eval.yml", "implementation-eval.yml"])
        self.assertEqual(held, [])
        runs = no_runs()
        runs["edit-eval.yml"] = [run("edit-eval.yml", 240,
                                     start[0]["key"])]
        again, held = improve_evals.choose(240, [RESEARCH, SCRIPT], runs)
        self.assertEqual([item["workflow"] for item in again],
                         ["implementation-eval.yml"])
        self.assertEqual(held, ["edit-eval scored this version"])

    def test_a_new_version_runs_again_up_to_the_pull_requests_share(self):
        runs = no_runs()
        runs["review-eval.yml"] = [run("review-eval.yml", 240, "a" * 12)]
        start, _ = improve_evals.choose(240, [REVIEW], runs)
        self.assertEqual(len(start), 1)
        # Another pull request's runs count toward its own share.
        runs["review-eval.yml"] += [run("review-eval.yml", 239, "b" * 12),
                                    run("review-eval.yml", 239, "c" * 12)]
        start, _ = improve_evals.choose(240, [REVIEW], runs)
        self.assertEqual(len(start), 1)
        runs["review-eval.yml"].append(run("review-eval.yml", 240,
                                           "d" * 12))
        start, held = improve_evals.choose(240, [REVIEW], runs)
        self.assertEqual(start, [])
        self.assertIn("ran 2 times for it", held[0])

    def test_it_never_waits_behind_or_cancels_another_run(self):
        # A queued run is the one a new dispatch would cancel, and a
        # running one leaves only that one waiting place.
        for status in ("queued", "in_progress", "pending"):
            runs = no_runs()
            runs["review-eval.yml"] = [{"display_title": "review-eval on x",
                                        "event": "workflow_dispatch",
                                        "head_branch": "main",
                                        "status": status}]
            start, held = improve_evals.choose(240, [REVIEW, FIX], runs)
            self.assertEqual([item["workflow"] for item in start],
                             ["edit-eval.yml"], status)
            self.assertIn("review-eval waits until its queued or running "
                          "run ends", held[0])

    def test_a_change_no_evaluation_scores_starts_nothing(self):
        self.assertEqual(improve_evals.choose(240, [SCRIPT], no_runs()),
                         ([], ["it changes no definition an evaluation "
                               "scores"]))


class FakeRest:
    def __init__(self, responses=None, error=None):
        self.responses = responses or {}
        self.error = error
        self.paths = []

    def get(self, path):
        self.paths.append(path)
        if self.error:
            raise self.error
        return self.responses[path.split("?")[0]]

    def get_all(self, path):
        return self.get(path)


class PendingTest(unittest.TestCase):
    def responses(self, pulls, lgtm=(), files=(REVIEW,), runs=None):
        answer = {f"{BASE}/pulls": pulls}
        for item in pulls:
            number, head = item["number"], item["head"]["sha"]
            done = number in lgtm
            answer.update({
                f"{BASE}/pulls/{number}/reviews":
                [review(head)] if done else [],
                f"{BASE}/pulls/{number}/comments": [],
                f"{BASE}/issues/{number}/comments":
                [lgtm_comment(head)] if done else [],
                f"{BASE}/pulls/{number}/files": list(files)})
        for workflow, found in (runs or no_runs()).items():
            answer[f"{BASE}/actions/workflows/{workflow}/runs"] = {
                "workflow_runs": found}
        return answer

    def test_an_improve_pull_request_at_its_lgtm_head(self):
        pulls = [pull(7, "feature"), pull(240)]
        rest = FakeRest(self.responses(pulls, lgtm=(7, 240)))
        choice, why = improve_evals.pending(rest)
        self.assertEqual(choice["pr"], 240)
        self.assertEqual(choice["head"], pulls[1]["head"]["sha"])
        self.assertEqual(choice["attempts"], 1)
        self.assertEqual([item["workflow"] for item in choice["runs"]],
                         ["review-eval.yml"])
        self.assertEqual(why, "#240's definitions at the head the review "
                         "loop gave an LGTM")
        self.assertIn(f"{BASE}/actions/workflows/review-eval.yml/runs"
                      "?event=workflow_dispatch&branch=main&per_page=100",
                      rest.paths)
        # A feature branch's pull request is never read.
        self.assertNotIn(f"{BASE}/pulls/7/reviews", rest.paths)

    def test_none_before_the_lgtm_or_for_a_draft_or_a_fork(self):
        fork = pull(241)
        fork["head"]["repo"]["full_name"] = "someone/redis-simple"
        pulls = [pull(240), fork, pull(242, draft=True)]
        rest = FakeRest(self.responses(pulls, lgtm=(241, 242)))
        self.assertEqual(improve_evals.pending(rest),
                         (None, "#240 waits for the review loop's LGTM on "
                          "its head"))
        self.assertEqual(improve_evals.pending(FakeRest(self.responses([]))),
                         (None, "no improve pull request is open"))

    def test_what_holds_each_evaluation_is_said(self):
        runs = no_runs()
        runs["review-eval.yml"] = [run("review-eval.yml", 240,
                                       improve_evals.key(
                                           [REVIEW], improve_evals.
                                           definitions("review-eval.yml")))]
        rest = FakeRest(self.responses([pull(240)], lgtm=(240,), runs=runs))
        self.assertEqual(improve_evals.pending(rest),
                         (None, "#240: review-eval scored this version"))

    def test_it_asks_github_nothing_while_claude_waits(self):
        rest = FakeRest(error=AssertionError("asked GitHub"))
        self.assertEqual(improve_evals.pending(rest, waits="a usage limit"),
                         (None, "Claude waits: a usage limit"))
        self.assertEqual(rest.paths, [])

    def test_an_answer_github_cannot_give_starts_nothing(self):
        rest = FakeRest(error=RestError("gh api: HTTP 502"))
        choice, why = improve_evals.pending(rest)
        self.assertIsNone(choice)
        self.assertIn("GitHub could not say", why)


if __name__ == "__main__":
    unittest.main()

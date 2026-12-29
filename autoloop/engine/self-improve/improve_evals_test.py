#!/usr/bin/env python3
"""Tests of improve_evals.py: which evaluations the self-improve loop starts
for the week's improvement, and what is dropped for their results.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import base64
import datetime
import io
import json
import os
import re
import sys
import unittest
import unittest.mock
import zipfile

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import eval_change  # noqa: E402
import eval_edits  # noqa: E402
import eval_tasks  # noqa: E402
import improve_evals as evals  # noqa: E402
import models  # noqa: E402
import review_step  # noqa: E402
from gh_rest import RestError  # noqa: E402

BASE = f"repos/{evals.REPOSITORY}"
TASKS = "autoloop/redis/review-fix/eval/"
NEWER = "claude-opus-9-1"
UTC = datetime.timezone.utc


def pending(*arguments, **options):
    """What the one open improve pull request needs, and why."""
    found, why = evals.pending(*arguments, **options)
    choice, = found or [None]
    return choice, why


def sha(digit):
    return digit * 40


def commit(name, message, *files, parents=1):
    return {"sha": sha(name), "commit": {"message": message},
            "parents": [{}] * parents,
            "files": [{"filename": file} for file in files]}


def changed(path, version="1", status="modified"):
    return {"filename": path, "status": status, "sha": sha(version)}


def pull(number, branch="improve/2026-12-20-41", draft=False, head=None):
    return {"number": number, "draft": draft, "state": "open",
            "title": "[self-improve: run issue] Automation",
            "html_url": f"url/{number}",
            "head": {"ref": branch, "sha": head or f"{number:040x}",
                     "repo": {"full_name": evals.REPOSITORY}}}


def review(head, tag="LGTM", time="2026-12-21T01:00:00Z",
           login="claude[bot]"):
    first = (f"🔍 **Review agent** · LGTM · head {head[:7]}" if tag == "LGTM"
             else f"🔍 **Review agent** · round 1 of 3 · head {head[:7]}")
    return {"body": f"{first}\n\nPoints.", "submitted_at": time,
            "user": {"login": login}, "commit_id": head}


def lgtm_comment(head):
    return {"body": f"{review_step.LGTM_COMMENT} — ready to merge\n\n{head}",
            "user": {"login": "claude[bot]"}, "id": 1}


def rows(ours, mains):
    return {"candidate": ours, "main": mains}


def saved(tasks, refused=None, proofs=None):
    """What a scorer leaves for the loop."""
    return tasks and eval_tasks.outcomes(tasks, refused or {}, proofs)


def run(start, number=240, status="completed", results=None, **fields):
    """The run GitHub lists for one of the loop's starts."""
    name = start["workflow"][:-4]
    return dict({"display_title": f"{name} #{number} {start['key']} on "
                 f"{start['inputs']['model'] or 'the live model'}",
                 "event": "workflow_dispatch", "head_branch": "main",
                 "status": status, "results": saved(results),
                 "created_at": "2026-12-20T01:00:00Z",
                 "updated_at": "2026-12-20T02:00:00Z"}, **fields)


class PartsTest(unittest.TestCase):
    def test_only_changes_to_the_agents_need_a_proof(self):
        found = evals.parts([
            commit("a", "Review: a rule\n\nWhy.\n\nProof: review-eval "
                   "append-empty\nCo-Authored-By: X", evals.REVIEW),
            commit("b", "A newer model", models.FILE),
            commit("c", "A brief and a skill", "CLAUDE.md",
                   ".claude/skills/add-command/SKILL.md",
                   ".claude/agents/auto-improve.md"),
            commit("d", "A script", "autoloop/engine/next_step.py"),
            commit("e", "Its test", "autoloop/engine/next_step_test.py"),
            commit("f", "Merge main", evals.FIX, parents=2)])
        self.assertEqual([(part["sha"][0], part["unmeasured"])
                          for part in found], [
            ("a", False), ("b", False), ("c", True), ("d", False)])
        self.assertEqual(found[0]["proofs"],
                         [("review-eval", "append-empty")])
        self.assertEqual([(part["model"], part["script"]) for part in found
                          if not part["unmeasured"]],
                         [(False, False), (True, False), (False, True)])

    def test_a_revert_takes_both_commits_out_and_its_own_revert_back(self):
        first = commit("a", "Fix: a rule", evals.FIX)
        revert = commit("b", f'Revert "Fix"\n\nThis reverts commit '
                        f"{sha('a')}.", evals.FIX)
        again = commit("c", f'Reapply "Fix"\n\nThis reverts commit '
                       f"{sha('b')}.", evals.FIX)
        mains = commit("d", f"Undo\n\nThis reverts commit {sha('9')}.",
                       evals.FIX)
        self.assertEqual(evals.parts([first, revert]), [])
        self.assertEqual([part["sha"] for part in
                          evals.parts([first, revert, again, mains])],
                         [sha("a"), sha("d")])

    def test_a_proof_is_one_whole_line_that_names_an_evaluation(self):
        for text, count in (("Proof: edit-eval rename-ttl", 1),
                            ("Proof:  edit-eval  rename-ttl  ", 1),
                            ("See Proof: edit-eval rename-ttl", 0),
                            ("Proof: change-eval rename-ttl", 0),
                            ("Proof: edit-eval ../secrets", 0)):
            part, = evals.parts([commit("a", f"X\n\n{text}", evals.FIX)])
            self.assertEqual(len(part["proofs"]), count, text)


class KindsTest(unittest.TestCase):
    def test_the_commits_left_say_why_the_agents_change(self):
        issue = commit("a", "Fix\n\nProof: unit x_test.A.b\nKind: run issue\n")
        post = commit("b", "Practice\n\nKind: Agent knowledge  \n")
        model = commit("c", "Opus next", models.FILE)
        answer = commit("d", "Answer the review")
        self.assertEqual(evals.kinds([model, post, issue, answer]),
                         ["run issue", "agent knowledge", "model"])
        self.assertEqual(evals.kinds([post]), ["agent knowledge"])
        self.assertEqual(evals.kinds([model]), ["model"])
        # A reverted change's kind goes with it.
        gone = commit("e", f"Revert\n\nThis reverts commit {sha('b')}.")
        self.assertEqual(evals.kinds([issue, post, gone]), ["run issue"])
        # The tag always names one.
        self.assertEqual(evals.kinds([answer]), ["run issue"])
        self.assertEqual(evals.kinds([commit("f", "A\n\nKind: other")]),
                         ["run issue"])

    def test_the_title_names_them(self):
        for title in ("Automation: x", "[improve] Automation: x",
                      "[self-improve] Automation: x",
                      "[self-improve: run issue] Automation: x"):
            self.assertEqual(
                evals.tagged(title, ["run issue", "model"]),
                "[self-improve: run issue, model] Automation: x")
        self.assertEqual(evals.tagged("Agents: [improve] x", ["model"]),
                         "[self-improve: model] Agents: [improve] x")


class TasksTest(unittest.TestCase):
    def test_every_evaluation_of_a_definition_but_the_model_judges(self):
        named = {name[:-4]: path for path, name, _ in eval_change.EVALUATIONS}
        self.assertEqual(set(named) - set(evals.EVALUATIONS),
                         {"change-eval"})

    def test_a_definition_runs_its_own_tasks_and_the_new_ones(self):
        fix = evals.tasks_of("edit-eval", {evals.FIX}, ())
        research = evals.tasks_of("edit-eval", {evals.RESEARCH}, ())
        self.assertEqual(set(fix) | set(research), set(eval_edits.names()))
        self.assertFalse(set(fix) & set(research))
        files = [changed(TASKS + "edit-tasks/new-case.json", status="added"),
                 changed(TASKS + "edit-tasks/other.json"),
                 changed(TASKS + "review-tasks/seen/task.json",
                         status="added")]
        self.assertEqual(set(evals.tasks_of("edit-eval", {evals.FIX}, files)),
                         {*fix, "new-case"})
        self.assertIn("seen", evals.tasks_of("review-eval", {evals.REVIEW},
                                             files))
        self.assertNotIn("plants", evals.tasks_of(
            "implementation-eval", {evals.RESEARCH}, ()))
        # The scorer runs main's task of that name, which scores the other
        # agent, and not the branch's (eval_tasks.added).
        taken = changed("autoloop/redis/auto-research/eval/edit-tasks/"
                        "mget-null.json", status="added")
        self.assertIn("mget-null", fix)
        self.assertEqual(evals.tasks_of("edit-eval", {evals.RESEARCH},
                                        [taken]), research)

    def test_a_version_is_what_the_run_scores(self):
        task = changed(TASKS + "edit-tasks/new-case.json", status="added")
        fix = changed(evals.FIX)
        key = evals.version("edit-eval", [fix, task], evals.FIX,
                            ("new-case",))
        self.assertRegex(key, "^[0-9a-f]{12}$")
        # A push that changes something else keeps the results.
        self.assertEqual(evals.version("edit-eval", [
            task, changed("CLAUDE.md"), changed(evals.RESEARCH), fix],
            evals.FIX, ("new-case",)), key)
        for files in ([changed(evals.FIX, "2"), task],
                      [fix, dict(task, sha=sha("2"))]):
            self.assertNotEqual(
                evals.version("edit-eval", files, evals.FIX,
                              ("new-case",)), key)
        # A run from before a change to how results count does not count.
        with unittest.mock.patch.object(evals, "RULES", evals.RULES + 1):
            self.assertNotEqual(evals.version("edit-eval", [fix, task],
                                              evals.FIX, ("new-case",)), key)

    def test_a_corrected_slowdown_is_another_version(self):
        # A plant's file is named for the slowdown, not for its task.
        folder = "autoloop/redis/auto-research/eval/implement-tasks/"
        research = changed(evals.RESEARCH)
        files = [research] + [changed(folder + name, status="added") for name
                              in ("new-case/task.json", "plants/slow.json",
                                  "plants/slow.diff")]
        def key(files, tasks=("new-case",)):
            return evals.version("implementation-eval", files, evals.RESEARCH,
                                 tasks)
        for index in (1, 2, 3):
            corrected = list(files)
            corrected[index] = dict(files[index], sha=sha("2"))
            self.assertNotEqual(key(corrected), key(files), index)
        # Without a task of its own, only the definition is scored.
        self.assertEqual(key(files, ()), key([research], ()))


class RunsTest(unittest.TestCase):
    START = {"workflow": "edit-eval.yml", "key": "proof-0123456789ab",
             "inputs": {"model": ""}}

    def state(self, *runs, tasks=("x", "y"), attempts=1, **options):
        """`runs` newest first, as GitHub lists them."""
        listed = {name: [] for name in evals.EVALUATIONS}
        listed["edit-eval"] = list(runs)
        found = evals.Runs(240, listed, lambda one: one["results"], **options)
        return found.state("edit-eval", self.START["key"], tasks, attempts)

    def test_an_attempt_without_a_result_runs_again_and_no_other(self):
        half = {"x": rows([True], [False]), "y": rows([None], [True])}
        first = run(self.START, results=half)
        self.assertEqual(self.state(first), ("start", ["y"]))
        self.assertEqual(self.state(run(self.START)), ("start", ["x", "y"]))
        second = run(self.START, results={"y": rows([True], [False])})
        # Main's lost nothing: its first result stands.
        self.assertEqual(self.state(second, first), ("done", {
            "x": rows([True], [False]), "y": rows([True], [True])}))

    def test_a_lost_attempt_makes_a_proof_no_harder(self):
        first = run(self.START, results={
            "x": rows([True] * 3, [False, True, None])})
        second = run(self.START, results={
            "x": rows([False] * 3, [False, True, True])})
        state, found = self.state(second, first, tasks=("x",), attempts=3)
        self.assertEqual((state, found["x"]), (
            "done", rows([True] * 3, [False, True, False])))
        self.assertTrue(evals.judge_proof(found["x"])[0])

    def test_the_next_try_waits_for_a_usage_limit_to_pass(self):
        # Hourly tries would all meet the same limit.
        ended = datetime.datetime(2026, 12, 20, 2, tzinfo=UTC)
        for hours, state in ((1, "waits"), (4.9, "waits"), (5, "start")):
            self.assertEqual(self.state(
                run(self.START), now=ended + datetime.timedelta(
                    hours=hours))[0], state)

    def test_a_run_that_keeps_failing_gives_no_result_until_a_release(self):
        failed = run(self.START, conclusion="failure")
        self.assertEqual(self.state(failed, failed)[0], "start")
        state, why = self.state(failed, failed, failed)
        self.assertEqual(state, "missing")
        self.assertIn("left no full result in 3 runs", why)
        other = dict(self.START, key="harm-0123456789ab")
        many = [run(other)] * evals.PER_PULL
        self.assertEqual(self.state(*many)[0], "missing")
        # The retry label counts from zero, and keeps the results.
        released = datetime.datetime(2026, 12, 20, 3, tzinfo=UTC)
        for runs in ([failed] * 3, many):
            self.assertEqual(self.state(*runs, released=released)[0], "start")
        half = run(self.START, results={"x": rows([True], [False])})
        self.assertEqual(self.state(failed, failed, half, released=released),
                         ("start", ["y"]))

    def test_only_the_loops_own_runs_from_main_count(self):
        full = {"x": rows([True], [False]), "y": rows([True], [False])}
        self.assertEqual(self.state(run(self.START, results=full))[0], "done")
        for other in (run(self.START, 241, results=full),
                      run(self.START, results=full, head_branch="feature"),
                      run(self.START, results=full, event="push"),
                      run(self.START, results=full, display_title="edit-eval "
                          "on the live model")):
            self.assertEqual(self.state(other)[0], "start")
        self.assertEqual(self.state(run(self.START, status="in_progress"))[0],
                         "running")


class JudgeTest(unittest.TestCase):
    def test_a_proof_needs_a_real_difference(self):
        for ours, mains, good in (([True] * 3, [False] * 3, True),
                                  ([True] * 3, [True, False, False], True),
                                  ([True] * 3, [True, True, False], False),
                                  ([True, True, False], [False] * 3, False)):
            self.assertEqual(evals.judge_proof(rows(ours, mains))[0], good)

    def test_worse_needs_two_passes_fewer_of_three(self):
        found = {"a": rows([False], [True]), "b": rows([True], [True]),
                 "d": rows([False], [False]), "e": rows([True], [False])}
        self.assertEqual(evals.worse(found), ("a",))
        again = {"luck": rows([True, True, False], [True] * 3),
                 "harm": rows([True, False, False], [True] * 3)}
        self.assertEqual(evals.worse(again, evals.WORSE_BY), ("harm",))


class LgtmTest(unittest.TestCase):
    HEAD = pull(240)["head"]["sha"]

    def lgtm(self, reviews, comments):
        return review_step.lgtm(pull(240), reviews, [], comments)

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


class FakeRest:
    """GitHub, with one improve pull request whose state the tests move."""

    def __init__(self, item, commits, files, model=None):
        self.item, self.commits, self.files = item, commits, files
        self.model = model or models.live()
        self.reviews, self.comments, self.paths = [], [], []
        self.runs = {name: [] for name in evals.EVALUATIONS}
        self.checks, self.annotations, self.last = [], [], 100
        self.statuses = []

    def get_all(self, path):
        return self.get(path)

    def get(self, path):
        self.paths.append(path)
        path = path.split("?")[0]
        assert path.startswith(BASE), path
        path = path[len(BASE) + 1:]
        if path == "pulls":
            return [pull(7, "feature"), self.item]
        if path.endswith("/check-runs"):
            return {"check_runs": self.checks}
        if path.endswith("/annotations"):
            return self.annotations
        if path == f"commits/{self.item['head']['sha']}/statuses":
            return self.statuses
        if path.startswith("commits/"):
            return next(entry for entry in self.commits
                        if path == f"commits/{entry['sha']}")
        if match := re.fullmatch("actions/workflows/(.+).yml/runs", path):
            return {"workflow_runs": self.runs[match[1]]}
        if match := re.fullmatch(r"actions/runs/(\d+)/artifacts", path):
            return {"artifacts": [{"name": "scorecard", "id": 1},
                                  {"name": "results", "id": int(match[1])}]}
        if path == f"contents/{models.FILE}":
            return {"content": base64.b64encode(json.dumps(
                {"claude": self.model}).encode()).decode()}
        return {"pulls/240": self.item, "pulls/240/files": self.files,
                "pulls/240/commits": [{"sha": entry["sha"]}
                                      for entry in self.commits],
                "pulls/240/reviews": self.reviews, "pulls/240/comments": [],
                "issues/240/comments": self.comments}[path]

    def download(self, path):
        number = int(path.split("/")[-2])
        found = next(entry for runs in self.runs.values() for entry in runs
                     if entry["id"] == number)
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("results.json",
                             json.dumps(found["results"]))
        return data.getvalue()

    def next_id(self):
        self.last += 1
        return self.last

    def finish(self, start, outcome):
        """Runs what the loop started: `outcome(task, label, attempt)`."""
        attempts = int(start["inputs"]["attempts"])
        name = start["workflow"][:-4]
        self.runs[name].insert(0, run(start, id=self.next_id(), results={
            task: {label: [outcome(task, label, attempt)
                           for attempt in range(attempts)]
                   for label in evals.LABELS}
            for task in start["inputs"]["tasks"].split()}))

    def approve(self):
        head = self.item["head"]["sha"]
        self.item["draft"] = False
        self.reviews = [review(head)]
        self.comments.append(lgtm_comment(head))


class LifeTest(unittest.TestCase):
    """An improve pull request from its draft to the owner's merge."""

    def fake(self, *commits, files=(), model=None):
        return FakeRest(pull(240, draft=True), list(commits), list(files),
                        model)

    # What the comment calls each state, and the state.
    STATES = {"passes its own test": "proven", "no clear harm": "proven",
              "reviewed": "proven", "not shown": "unproven",
              "no result": "missing"}

    def states(self, choice):
        return [(self.STATES.get(state, state), commit) for state, commit in
                re.findall(r"^\| \S+ ([a-z ]+) \| (\w)",
                           self.table(choice)["body"], re.MULTILINE)]

    def table(self, choice):
        """The comment with every verdict: posted now, or as it stands."""
        return choice["comments"][0]

    def test_a_proven_change_stays_and_an_unproven_one_goes(self):
        rest = self.fake(
            commit("a", "Good\n\nProof: edit-eval new-case", evals.FIX,
                   TASKS + "edit-tasks/new-case.json"),
            commit("b", "Useless\n\nProof: edit-eval rename-ttl", evals.FIX),
            commit("c", "Nothing named", evals.REVIEW),
            files=[changed(evals.FIX), changed(evals.REVIEW),
                   changed(TASKS + "edit-tasks/new-case.json",
                           status="added")])
        choice, why = pending(rest)
        start, = choice["start"]
        self.assertEqual(start["inputs"], {
            "definition_ref": rest.item["head"]["sha"], "baseline": "true",
            "tasks": "new-case rename-ttl", "attempts": "3", "model": ""})
        self.assertRegex(start["key"], "^proof-[0-9a-f]{12}$")
        self.assertIsNone(choice["step"])
        self.assertIn("aaaaaaa running", why)
        # Main fails only the new case; the second change does nothing.
        rest.finish(start, lambda task, label, _: (
            task == "rename-ttl" or label == "candidate"))
        choice, _ = pending(rest)
        self.assertEqual(choice["start"], [])
        self.assertEqual(self.states(choice), [
            ("proven", "a"), ("unproven", "b"), ("unproven", "c")])
        step = choice["step"]
        self.assertEqual([drop["sha"] for drop in step["drop"]],
                         [sha("c"), sha("b")])
        self.assertEqual(step["drop"][1]["why"], "edit-eval rename-ttl: the "
                         "branch passed 3 of 3, main 3 of 3")
        self.assertTrue(step["mark_ready"])
        self.assertEqual((step["action"], step["pr"], step["head"]),
                         ("settle", 240, rest.item["head"]["sha"]))

    def test_after_the_review_nothing_may_have_got_worse(self):
        rest = self.fake(
            commit("a", "Good\n\nProof: edit-eval mget-null", evals.FIX),
            files=[changed(evals.FIX)])
        choice, _ = pending(rest)
        rest.finish(choice["start"][0], lambda _, label, __:
                    label == "candidate")
        choice, _ = pending(rest)
        self.assertEqual(choice["step"]["drop"], [])
        self.assertIn("then mark it ready", choice["step"]["reason"])
        self.assertTrue(choice["holds"])
        # In review the loop leaves it alone.
        rest.item["draft"] = False
        rest.reviews = [review(rest.item["head"]["sha"], tag="round")]
        rest.item["draft"] = True
        self.assertEqual(pending(rest), (None, "#240 is in review"))
        # A fix from the review names no proof of its own.
        rest.commits.append(commit("b", "Address round 1", evals.FIX))
        rest.approve()
        choice, _ = pending(rest)
        start, = choice["start"]
        self.assertRegex(start["key"], "^harm-")
        self.assertEqual(start["inputs"]["attempts"], "1")
        self.assertEqual(start["inputs"]["tasks"].split(), list(
            evals.tasks_of("edit-eval", {evals.FIX}, ())))
        # One task only main passes runs again, and stays worse.
        rest.finish(start, lambda task, label, _: (
            label == "main" or task != "set-get"))
        choice, _ = pending(rest)
        start, = choice["start"]
        self.assertRegex(start["key"], "^harmagain-")
        self.assertEqual((start["inputs"]["tasks"],
                          start["inputs"]["attempts"]), ("set-get", "3"))
        self.assertIsNone(choice["step"])
        rest.finish(start, lambda _, label, attempt: (
            label == "main" or attempt == 0))
        choice, _ = pending(rest)
        self.assertEqual(self.states(choice), [("worse", "a"),
                                               ("worse", "b")])
        self.assertEqual([drop["sha"][0] for drop in choice["step"]["drop"]],
                         ["b", "a"])
        self.assertFalse(choice["step"]["mark_ready"])

    def test_no_harm_leaves_it_to_the_owner(self):
        rest = self.fake(
            commit("a", "Good\n\nProof: review-eval mget-null",
                   evals.REVIEW), files=[changed(evals.REVIEW)])
        rest.finish(pending(rest)[0]["start"][0],
                    lambda _, label, __: label == "candidate")
        rest.approve()
        rest.finish(pending(rest)[0]["start"][0], lambda *_: True)
        choice, _ = pending(rest)
        self.assertIsNone(choice["step"])
        self.assertEqual(choice["start"], [])
        self.assertFalse(choice["holds"])
        table, done = choice["comments"]
        self.assertIn("Ready to merge: no task did clearly worse.",
                      table["body"])
        # An edit tells nobody, so the end is a comment of its own.
        self.assertIsNone(done["id"])
        self.assertIn("**Evaluations: ready to merge.**", done["body"])
        # Once posted, neither is posted again.
        for number, post in ((9, table), (10, done)):
            rest.comments.append({"id": number, "user": {"login": evals.BOT},
                                  "body": post["body"].strip()})
        self.assertEqual(pending(rest)[0]["comments"], [])
        rest.comments[-2]["body"] = evals.MARKER + " old"
        self.assertEqual([post["id"] for post in
                          pending(rest)[0]["comments"]], [9])

    def test_marked_ready_too_early_it_still_needs_its_proofs(self):
        rest = self.fake(commit("a", "No proof named", evals.FIX),
                         commit("b", "X\n\nProof: edit-eval mget-null",
                                evals.FIX), files=[changed(evals.FIX)])
        rest.item["draft"] = False
        choice, _ = pending(rest)
        self.assertTrue(choice["holds"])
        rest.finish(choice["start"][0], lambda _, label, __:
                    label == "candidate")
        choice, _ = pending(rest)
        self.assertEqual([drop["sha"][0] for drop in choice["step"]["drop"]],
                         ["a"])
        # With everything proven there is nothing to settle: its review.
        del rest.commits[0]
        rest.files = [changed(evals.FIX)]
        choice, _ = pending(rest)
        self.assertEqual((choice["step"], choice["holds"]), (None, False))

    def test_before_the_review_a_change_without_a_result_goes(self):
        rest = self.fake(
            commit("a", "Good\n\nProof: edit-eval mget-null", evals.FIX),
            files=[changed(evals.FIX)])
        start, = pending(rest)[0]["start"]
        for _ in range(evals.TRIES):
            rest.finish(start, lambda *_: None)
        choice, _ = pending(rest)
        drop, = choice["step"]["drop"]
        # A later turn may take its cause again: nothing judged it.
        self.assertEqual(drop["why"], "no result, not judged: edit-eval left "
                         "no full result in 3 runs")
        self.assertEqual(choice["step"]["missing"], drop["why"])
        self.assertTrue(choice["holds"])
        self.assertIn("reverted next", self.table(choice)["body"])
        released = {240: datetime.datetime(2026, 12, 21, tzinfo=UTC)}
        choice, _ = pending(rest, released=released)
        self.assertEqual(choice["start"], [start])
        self.assertIsNone(choice["step"])

    def test_after_the_lgtm_a_check_without_a_result_is_the_owners(self):
        rest = self.fake(
            commit("a", "Good\n\nProof: edit-eval mget-null", evals.FIX),
            files=[changed(evals.FIX)])
        rest.approve()
        proof, = pending(rest)[0]["start"]
        self.assertRegex(proof["key"], "^proof-")
        rest.finish(proof, lambda _, label, __: label == "candidate")
        harm, = pending(rest)[0]["start"]
        self.assertRegex(harm["key"], "^harm-")
        for _ in range(evals.TRIES):
            rest.finish(harm, lambda *_: None)
        choice, _ = pending(rest)
        # The review passed it, so nothing takes it out.
        self.assertIsNone(choice["step"])
        self.assertEqual(self.states(choice), [("missing", "a")])
        table, told = choice["comments"]
        self.assertIn("Ready for the owner", table["body"])
        self.assertIn("the check for harm did not run", told["body"])
        self.assertIn("edit-eval left no full result", told["body"])
        rest.comments.append({"id": 9, "user": {"login": evals.BOT},
                              "body": told["body"]})
        self.assertEqual(len(pending(rest)[0]["comments"]), 1)
        # A result after a release says so in a comment of its own.
        rest.finish(harm, lambda *_: True)
        told = pending(rest)[0]["comments"][-1]
        self.assertIn("**Evaluations: ready to merge.**", told["body"])

    def harmless(self, *commits):
        """An improvement with its LGTM whose public evaluations passed."""
        rest = self.fake(*commits, files=[
            changed(name["filename"]) for entry in commits
            for name in entry["files"]])
        rest.approve()
        while start := pending(rest)[0]["start"]:
            for one in start:
                rest.finish(one, lambda _, label, attempt: (
                    label == "candidate" or one["key"][:4] != "proo"))
        return rest

    def hidden(self, rest, text=None, state="success", login=None):
        """What the loop does once the hidden check said `text`."""
        rest.statuses = [{"context": "ci", "state": "failure",
                          "description": "fix: fail",
                          "creator": {"login": "Amadeus-cyf"}}] + [
            {"context": evals.HIDDEN, "state": state, "description": text,
             "creator": {"login": login or "Amadeus-cyf"}}] * bool(text)
        return pending(rest, hidden=True)[0]

    def asked(self, rest, hours, login=evals.BOT, head=None):
        """The loop's comment that asks for it, `hours` ago."""
        when = datetime.datetime.now(UTC) - datetime.timedelta(hours=hours)
        rest.comments.append({
            "id": 9, "user": {"login": login},
            "created_at": f"{when:%Y-%m-%dT%H:%M:%SZ}",
            "body": evals.ASKED.format(
                (head or rest.item["head"]["sha"])[:12])})

    TWO = (commit("a", "Fix\n\nProof: edit-eval mget-null", evals.FIX),
           commit("b", "Review\n\nProof: review-eval mget-null",
                  evals.REVIEW),
           commit("c", "A brief", ".claude/agents/auto-improve.md"))

    def test_the_hidden_check_comes_before_the_owner(self):
        rest = self.harmless(*self.TWO)
        self.assertIn("ready to merge.**",
                      pending(rest)[0]["comments"][-1]["body"])
        choice = self.hidden(rest)
        self.assertEqual(self.states(choice), [
            ("running", "a"), ("running", "b"), ("not measured", "c")])
        table, ask = choice["comments"]
        self.assertIn("Not ready to merge", table["body"])
        self.assertTrue(ask["body"].startswith(evals.ASKED.format(
            rest.item["head"]["sha"][:12])))
        self.assertIn("Do not merge yet", ask["body"])
        self.assertIsNone(choice["step"])
        # Asked once, and a round that is running is no answer.
        self.asked(rest, 1)
        self.assertEqual(len(self.hidden(rest)["comments"]), 1)
        for state in ("pending", "error"):
            choice = self.hidden(rest, "fix: running; review: fail", state)
            self.assertEqual(self.states(choice)[0], ("running", "a"))
        choice = self.hidden(rest, "fix: better; review: no clear harm found")
        self.assertEqual(self.states(choice)[:2],
                         [("proven", "a"), ("proven", "b")])
        self.assertIn("hidden check: better", self.table(choice)["body"])
        self.assertIn("ready to merge.**", choice["comments"][-1]["body"])

    def test_a_hidden_fail_reverts_that_agents_changes_alone(self):
        rest = self.harmless(*self.TWO)
        self.asked(rest, 1)
        said = "fix: no clear harm found; review: fail"
        choice = self.hidden(rest, said, "failure")
        self.assertEqual([drop["sha"] for drop in choice["step"]["drop"]],
                         [sha("b")])
        self.assertEqual(choice["step"]["drop"][0]["why"].split("; ")[-1],
                         "hidden check: worse")
        # A status anyone else posted says nothing.
        for login in ("claude[bot]", "github-actions[bot]", "someone"):
            choice = self.hidden(rest, said, "failure", login)
            self.assertIsNone(choice["step"])
            self.assertEqual(self.states(choice)[1], ("running", "b"))

    def test_the_newest_hidden_status_counts(self):
        rest = self.harmless(*self.TWO)
        self.asked(rest, 1)
        # GitHub lists the newest first.
        for older, newest, state in (("better", "fail", "worse"),
                                     ("fail", "better", "proven")):
            with self.subTest(newest):
                self.hidden(rest, f"fix: better; review: {older}")
                before = rest.statuses
                self.hidden(rest, f"fix: better; review: {newest}")
                rest.statuses += before
                choice = pending(rest, hidden=True)[0]
                self.assertEqual(self.states(choice)[1], (state, "b"))

    def test_a_public_worse_stays_worse_whatever_the_hidden_check_says(self):
        rest = self.harmless(*self.TWO)
        # The fix agent's check for harm: every task fails on the branch.
        kept = [entry for entry in rest.runs["edit-eval"]
                if " proof-" in entry["display_title"]]
        self.assertEqual(len(kept), 1)
        rest.runs["edit-eval"] = kept
        while start := pending(rest)[0]["start"]:
            rest.finish(start[0], lambda _, label, __: label == "main")
        rest.paths.clear()
        choice = self.hidden(rest, "fix: no clear harm found; review: better")
        self.assertEqual(self.states(choice)[:2],
                         [("worse", "a"), ("proven", "b")])
        self.assertEqual([drop["sha"] for drop in choice["step"]["drop"]],
                         [sha("a")])
        self.assertEqual(len(choice["comments"]), 1)
        # It is not asked for, and would not hide the public result.
        self.assertFalse(any("/statuses" in path for path in rest.paths))
        part = {"definitions": [evals.FIX], "state": "worse", "why": "0 of 3"}
        for said in ("proven", "running", "missing"):
            self.assertEqual(evals.add_hidden(
                [part], lambda path, said=said: (said, "x")), [part])

    def test_the_hidden_check_waits_for_the_review(self):
        rest = self.fake(self.TWO[0], files=[changed(evals.FIX)])
        rest.finish(pending(rest, hidden=True)[0]["start"][0],
                    lambda _, label, __: label == "candidate")
        choice = self.hidden(rest)
        self.assertEqual(self.states(choice), [("proven", "a")])
        self.assertEqual(choice["step"]["drop"], [])
        self.assertTrue(choice["step"]["mark_ready"])
        self.assertEqual(len(choice["comments"]), 1)
        self.assertFalse(any("/statuses" in path for path in rest.paths))

    def test_an_end_told_before_the_hidden_check_is_told_again(self):
        # The variable was turned on after "ready to merge", or a released
        # check for harm ran after "ready for the owner".
        for marker, hours, text, told in (
                (evals.DONE, 1, "fix: better; review: better",
                 "ready to merge.**"),
                (evals.UNCHECKED, 73, None, "ready for the owner.**")):
            with self.subTest(marker):
                rest = self.harmless(*self.TWO)
                earlier = {"id": 8, "user": {"login": evals.BOT},
                           "body": marker.format(
                               rest.item["head"]["sha"][:12])}
                rest.comments.append(earlier)
                self.asked(rest, hours)
                last = self.hidden(rest, text)["comments"][-1]
                self.assertIn(told, last["body"])
                # And only once.
                rest.comments.append(dict(earlier, body=last["body"]))
                self.assertEqual(len(self.hidden(rest, text)["comments"]), 1)

    def test_no_hidden_result_is_told_to_the_owner(self):
        rest = self.harmless(*self.TWO)
        # Only the loop's own comment for this head starts the clock.
        self.asked(rest, 73, login="claude[bot]")
        self.asked(rest, 73, head="f" * 40)
        self.asked(rest, 71)
        self.assertEqual(self.states(self.hidden(rest))[0], ("running", "a"))
        rest.comments.pop()
        self.asked(rest, 73)
        choice = self.hidden(rest)
        self.assertIsNone(choice["step"])
        told = choice["comments"][-1]["body"]
        self.assertIn("no public task did clearly worse than on main, but the "
                      "hidden check gave no result in 72 hours. A later "
                      "result gets a comment.", told)
        self.assertNotIn("auto-research-retry", told)
        # What the public tasks said still stands, and is still told.
        table = self.table(choice)["body"]
        self.assertIn("no public task did clearly worse, but the hidden "
                      "check gave no result.", table)
        self.assertIn("edit-eval: no task worse than main's; the hidden check "
                      "gave no result in 72 hours", table)
        for text in (told, table):
            self.assertNotIn("the check for harm", text)
        # One agent it says nothing of is no pass for that one.
        choice = self.hidden(rest, "fix: better")
        self.assertEqual(self.states(choice)[:2],
                         [("proven", "a"), ("missing", "b")])
        self.assertIn("the hidden check gave no result for auto-review.md. ",
                      choice["comments"][-1]["body"])

    def test_no_hidden_check_without_a_changed_definition(self):
        rest = self.harmless(self.TWO[2])
        choice = self.hidden(rest)
        self.assertIn("ready to merge.**", choice["comments"][-1]["body"])
        self.assertFalse(any("statuses" in path for path in rest.paths))

    def test_a_task_the_scorer_refused_proves_nothing_and_harms_nothing(self):
        rest = self.fake(
            commit("a", "Rigged\n\nProof: edit-eval new-case", evals.FIX,
                   TASKS + "edit-tasks/new-case.json"),
            files=[changed(evals.FIX), changed(
                TASKS + "edit-tasks/new-case.json", status="added")])
        start, = pending(rest)[0]["start"]
        rest.runs["edit-eval"] = [run(start, id=5)]
        rest.runs["edit-eval"][0]["results"] = saved(
            {"mget-null": rows([True], [True])}, {"new-case": "a text"})
        drop, = pending(rest)[0]["step"]["drop"]
        self.assertEqual(drop["why"], "edit-eval new-case: refused: a text")
        self.assertEqual(evals.worse({"x": {
            "refused": "a text", "candidate": [], "main": [True]}}), ())

    def test_the_check_for_harm_says_which_new_task_it_left_out(self):
        rest = self.fake(
            commit("a", "Good\n\nProof: edit-eval mget-null", evals.FIX),
            files=[changed(evals.FIX), changed(
                TASKS + "edit-tasks/new-case.json", status="added")])
        rest.approve()
        rest.finish(pending(rest)[0]["start"][0],
                    lambda _, label, __: label == "candidate")
        for worse in ((), ("set-get",)):
            with self.subTest(worse):
                del rest.runs["edit-eval"][:-1]          # but the proof's
                start, = pending(rest)[0]["start"]
                self.assertIn("new-case", start["inputs"]["tasks"].split())
                while start:
                    rest.finish(start, lambda task, label, _: (
                        label == "main" or task not in worse))
                    tasks = rest.runs["edit-eval"][0]["results"]
                    if "new-case" in tasks["tasks"]:
                        rest.runs["edit-eval"][0]["results"] = saved(
                            {name: rows for name, rows in
                             tasks["tasks"].items() if name != "new-case"},
                            {"new-case": "a text"})
                    choice, _ = pending(rest)
                    start = next(iter(choice["start"]), None)
                self.assertEqual(self.states(choice), [
                    ("worse" if worse else "proven", "a")])
                self.assertIn("edit-eval new-case is not compared, refused: "
                              "a text", self.table(choice)["body"])

    def test_a_proof_reads_its_own_table(self):
        # Main named the bug without the task's word for it: that counts for
        # main in a proof, and not in the check for harm.
        rest = self.fake(
            commit("a", "A word\n\nProof: review-eval mget-null",
                   evals.REVIEW), files=[changed(evals.REVIEW)])
        start, = pending(rest)[0]["start"]
        rest.runs["review-eval"] = [run(start, id=5)]
        rest.runs["review-eval"][0]["results"] = saved(
            {"mget-null": rows([True] * 3, [False] * 3)},
            proofs={"mget-null": rows([True] * 3, [True] * 3)})
        drop, = pending(rest)[0]["step"]["drop"]
        self.assertIn("main 3 of 3", drop["why"])
        # A scorer that leaves no such table left no result.
        del rest.runs["review-eval"][0]["results"]["proofs"]
        self.assertIsNone(pending(rest)[0]["step"])

    def test_one_definitions_push_keeps_the_others_results(self):
        rest = self.fake(
            commit("a", "Fix\n\nProof: edit-eval mget-null", evals.FIX),
            commit("b", "Research\n\nProof: edit-eval strlen",
                   evals.RESEARCH),
            files=[changed(evals.FIX), changed(evals.RESEARCH)])
        keys = set()
        for _ in range(2):       # one run of an evaluation at a time
            start, = pending(rest)[0]["start"]
            keys.add(start["key"])
            rest.finish(start, lambda task, label, _: (
                label == "candidate" or task == "strlen"))
        self.assertEqual(len(keys), 2)
        self.assertEqual(self.states(pending(rest)[0]),
                         [("proven", "a"), ("unproven", "b")])
        # The fix's proof stands once the research change is gone.
        del rest.commits[1]
        rest.files = [changed(evals.FIX)]
        choice, _ = pending(rest)
        self.assertEqual(choice["start"], [])
        self.assertEqual(self.states(choice), [("proven", "a")])

    def test_a_download_github_refuses_starts_nothing_again(self):
        rest = self.fake(
            commit("a", "Good\n\nProof: edit-eval mget-null", evals.FIX),
            files=[changed(evals.FIX)])
        rest.finish(pending(rest)[0]["start"][0], lambda *_: True)
        rest.download = unittest.mock.Mock(side_effect=RestError("HTTP 502"))
        choice, why = pending(rest)
        self.assertEqual((choice["pr"], choice["start"], choice["comments"]),
                         (None, [], []))
        # Its review does not come first because a page went unread.
        self.assertTrue(choice["holds"])
        self.assertIn("HTTP 502", why)

    def test_a_newer_model_runs_every_evaluation_against_mains(self):
        rest = self.fake(commit("a", "Opus 9.1", models.FILE),
                         files=[changed(models.FILE)], model=NEWER)
        choice, _ = pending(rest)
        self.assertEqual({start["workflow"] for start in choice["start"]},
                         {f"{name}.yml" for name in evals.EVALUATIONS})
        for start in choice["start"]:
            self.assertEqual(start["inputs"]["model"], NEWER)
            self.assertEqual(start["inputs"]["definition_ref"], "main")
            self.assertEqual(start["inputs"]["attempts"], "1")
        for start in choice["start"]:
            rest.finish(start, lambda *_: True)
        choice, _ = pending(rest)
        self.assertEqual(self.states(choice), [("proven", "a")])
        self.assertEqual(choice["step"]["drop"], [])
        # A model that does worse goes, whatever its number.
        rest.runs["review-eval"] = []
        start, = pending(rest)[0]["start"]
        rest.finish(start, lambda _, label, __: label == "main")
        start, = pending(rest)[0]["start"]
        rest.finish(start, lambda _, label, __: label == "main")
        choice, _ = pending(rest)
        self.assertEqual(self.states(choice), [("worse", "a")])
        self.assertEqual(len(choice["step"]["drop"]), 1)
        rest.model = "gpt; rm -rf /"
        self.assertEqual(self.states(pending(rest)[0]),
                         [("unproven", "a")])

    def test_a_model_main_moved_to_since_is_not_its_change(self):
        # Its models.json still names the model main had at its start.
        rest = self.fake(commit("a", "Reword", evals.FIX),
                         files=[changed(evals.FIX)], model=NEWER)
        rest.approve()
        choice, _ = pending(rest)
        self.assertEqual([start["inputs"]["model"]
                          for start in choice["start"]], [""])

    def test_ci_proves_the_scripts(self):
        script = "autoloop/engine/next_step.py"
        rest = self.fake(commit("a", "Fix", script),
                         commit("b", "Fix", script), files=[changed(script)])
        self.assertEqual(self.states(pending(rest)[0]),
                         [("running", "a"), ("running", "b")])
        rest.checks = [{"id": 5, "status": "completed",
                        "conclusion": "failure"}]
        self.assertEqual(self.states(pending(rest)[0])[0],
                         ("running", "a"))
        rest.annotations = [{"title": f"unproven {sha('b')}",
                             "message": "it passes on main too"},
                            {"title": None, "message": "exit code 1"}]
        choice, _ = pending(rest)
        self.assertEqual(self.states(choice), [("proven", "a"),
                                               ("unproven", "b")])
        self.assertEqual(choice["step"]["drop"][0]["why"],
                         "it passes on main too")
        self.assertEqual(choice["start"], [])
        # Under the loop's label CI only warns, and they count as well.
        rest.checks[0]["conclusion"] = "success"
        self.assertEqual(len(pending(rest)[0]["step"]["drop"]), 1)
        rest.annotations = []
        self.assertEqual(pending(rest)[0]["step"]["drop"], [])

    def test_briefs_skills_and_docs_are_not_measured_and_go_on(self):
        rest = self.fake(commit("a", "Docs\n\nKind: run issue", "CLAUDE.md"),
                         commit("b", "A task alone",
                                TASKS + "edit-tasks/new-case.json"))
        choice, why = pending(rest)
        self.assertEqual(choice["start"], [])
        self.assertEqual(self.states(choice), [("not measured", "a")])
        self.assertEqual(choice["step"]["drop"], [])
        self.assertTrue(choice["step"]["mark_ready"])
        self.assertEqual(why, "#240: aaaaaaa not measured")
        rest.approve()
        choice, _ = pending(rest)
        self.assertIsNone(choice["step"])
        # The LGTM said this comment comes.
        _, done = choice["comments"]
        self.assertIn("**Evaluations: ready to merge.**", done["body"])
        self.assertIn("Some changes are not measured", done["body"])

    def test_guidance_that_nothing_proves_goes(self):
        script = "autoloop/engine/coordinator.py"
        guidance = "X\n\nKind: agent knowledge\n"
        rest = self.fake(commit("a", guidance, ".claude/skills/a/SKILL.md"),
                         commit("b", guidance, script),
                         commit("c", "Reword\n\nKind: run issue", script),
                         files=[changed(script)])
        rest.checks = [{"id": 5, "status": "completed",
                        "conclusion": "success"}]
        # CI found that both change only the script's text.
        rest.annotations = [{"title": f"text only {sha(name)}",
                             "message": "x"} for name in "bc"]
        choice, _ = pending(rest)
        self.assertEqual(self.states(choice), [
            ("unproven", "a"), ("unproven", "b"), ("not measured", "c")])
        self.assertEqual([drop["sha"][0] for drop in choice["step"]["drop"]],
                         ["b", "a"])
        self.assertIn("guidance without a proof",
                      choice["step"]["drop"][0]["why"])
        # The review's answers are not judged by it.
        rest.approve()
        self.assertEqual({state for state, _ in self.states(
            pending(rest)[0])}, {"not measured", "proven"})

    def test_what_is_not_measured_takes_none_of_the_three_changes(self):
        rest = self.fake(
            commit("a", "Docs", "CLAUDE.md"),
            *[commit(name, "X\n\nProof: edit-eval mget-null", evals.FIX)
              for name in "bcd"], files=[changed(evals.FIX)])
        rest.finish(pending(rest)[0]["start"][0],
                    lambda _, label, __: label == "candidate")
        self.assertEqual(pending(rest)[0]["step"]["drop"], [])

    def test_with_every_unproven_change_gone_the_table_says_so(self):
        rest = self.fake(commit("a", "A test", "autoloop/x_test.py"),
                         commit("b", "No proof named", evals.FIX),
                         files=[changed(evals.FIX)])
        table = self.table(pending(rest)[0])
        self.assertIn("reverted next", table["body"])
        rest.comments.append({"id": 9, "user": {"login": evals.BOT},
                              "body": table["body"]})
        del rest.commits[1]
        rest.files = []
        table, = pending(rest)[0]["comments"]
        self.assertEqual(table["id"], 9)
        self.assertIn("No change left needs a proof. The review comes next.",
                      table["body"])
        rest.approve()
        table, done = pending(rest)[0]["comments"]
        self.assertIn("Ready to merge: no change left needs a proof.",
                      table["body"])
        self.assertIsNone(done["id"])

    def test_a_script_ci_never_checks_goes_as_not_judged(self):
        # GitHub runs no CI on a pull request that conflicts with main.
        script = "autoloop/engine/next_step.py"
        made = commit("a", "Fix", script)
        rest = self.fake(made, files=[changed(script)])
        now = datetime.datetime.now(UTC)
        for hours, state in ((11, "running"), (13, "unproven")):
            made["commit"]["committer"] = {
                "date": (now - datetime.timedelta(hours=hours)).isoformat()}
            for checks in ([], [{"id": 5, "status": "queued"}],
                           [{"id": 5, "status": "completed",
                             "conclusion": "failure"}]):
                rest.checks = checks
                choice, _ = pending(rest)
                self.assertEqual(self.states(choice), [(state, "a")])
                self.assertTrue(choice["holds"])
        # The merge that would bring CI back comes first (coordinator.py).
        self.assertIn("not judged", choice["step"]["missing"])

    def test_a_fourth_change_waits_for_another_week(self):
        rest = self.fake(*[commit(name, "X\n\nProof: edit-eval mget-null",
                                  evals.FIX) for name in "abcd"],
                         files=[changed(evals.FIX)])
        rest.finish(pending(rest)[0]["start"][0],
                    lambda _, label, __: label == "candidate")
        choice, _ = pending(rest)
        self.assertEqual([drop["sha"][0] for drop in choice["step"]["drop"]],
                         ["d"])

    def test_ideas_come_two_at_a_time(self):
        rest = self.fake(*[commit(name, "X\n\nProof: edit-eval mget-null",
                                  evals.FIX) for name in "abc"],
                         files=[changed(evals.FIX)])
        rest.item["head"]["ref"] = "improve/ideas-2026-12-20-41"
        rest.finish(pending(rest)[0]["start"][0],
                    lambda _, label, __: label == "candidate")
        choice, _ = pending(rest)
        self.assertEqual([(drop["sha"][0], drop["why"]) for drop in
                          choice["step"]["drop"]],
                         [("c", "more than 2 changes at once")])

    def test_two_open_ones_do_not_start_one_evaluation_twice(self):
        pulls = [pull(241, "improve/ideas-2026-12-20-41"), pull(240)]
        rest = unittest.mock.Mock()
        rest.get_all.return_value = pulls
        asked = []

        def needs(_, one, busy, waits, *rest):
            asked.append((one["number"], sorted(busy)))
            waits()
            return {"pr": one["number"], "start": [
                {"workflow": "edit-eval.yml"}]}, f"#{one['number']}: x"
        waits = unittest.mock.Mock(return_value=None)
        with unittest.mock.patch.object(evals, "needs", needs):
            found, why = evals.pending(rest, waits=waits)
        self.assertEqual(asked, [(240, []), (241, ["edit-eval"])])
        self.assertEqual([one["pr"] for one in found], [240, 241])
        self.assertEqual(why, "#240: x; #241: x")
        waits.assert_called_once()
        # The one that is busy starts nothing.
        fake = self.fake(
            commit("a", "Good\n\nProof: edit-eval mget-null", evals.FIX),
            files=[changed(evals.FIX)])
        for busy, count in ((set(), 1), ({"edit-eval"}, 0)):
            choice, _ = evals.needs(fake, fake.item, busy, lambda: None, {},
                                    evals.REPOSITORY, evals.models.ROOT,
                                    False)
            self.assertEqual(len(choice["start"]), count)

    def test_it_starts_nothing_while_claude_waits_or_an_evaluation_is_busy(
            self):
        rest = self.fake(
            commit("a", "Good\n\nProof: edit-eval mget-null", evals.FIX),
            files=[changed(evals.FIX)])
        waits = unittest.mock.Mock(return_value="a usage limit")
        choice, why = pending(rest, waits=waits)
        self.assertEqual((choice["start"], choice["step"]), ([], None))
        self.assertIn("Claude waits: a usage limit", why)
        # Another run of it queued: a dispatch would cancel that one.
        rest.runs["edit-eval"] = [{"display_title": "edit-eval on x",
                                   "status": "queued"}]
        # With no run to start, nobody asks: it may download a transcript.
        waits.reset_mock()
        self.assertEqual(pending(rest, waits=waits)[0]["start"], [])
        waits.assert_not_called()

    def test_nothing_but_the_improve_agents_pull_request(self):
        for item in (pull(240, "feature", draft=True), pull(240, "auto/x"),
                     dict(pull(240), head=dict(pull(240)["head"], repo={
                         "full_name": "someone/erukv"}))):
            rest = FakeRest(item, [], [])
            self.assertEqual(pending(rest),
                             (None, "no improve pull request is open"))
            self.assertEqual(len(rest.paths), 1)

    def test_an_answer_github_cannot_give_starts_nothing(self):
        rest = self.fake()
        rest.get = unittest.mock.Mock(side_effect=RestError("HTTP 502"))
        choice, why = pending(rest)
        self.assertEqual((choice["pr"], choice["start"]), (None, []))
        self.assertIn("GitHub could not say", why)


class SettledTest(unittest.TestCase):
    def test_a_push_a_close_or_the_ready_mark_settles_it(self):
        item = pull(240, draft=True)
        rest = FakeRest(item, [], [])
        plan = {"pr": 240, "head": item["head"]["sha"], "draft": True}
        self.assertFalse(evals.settled(rest, plan))
        for change in ({"draft": False}, {"state": "closed"},
                       {"head": dict(item["head"], sha=sha("b"))}):
            rest.item = dict(item, **change)
            self.assertTrue(evals.settled(rest, plan), change)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests of merge_phase.py: what the automation may merge without the owner,
and main's CI after it."""

import contextlib
import datetime
import io
import os
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import designs
import merge_phase
from designs_test import document

NOW = datetime.datetime(2027, 1, 2, 6, tzinfo=datetime.timezone.utc)
HOME = merge_phase.REPOSITORY
BASE = f"repos/{HOME}"
HEAD, MAIN = "a" * 40, "c" * 40
BRANCH = "auto/phase-pub-sub-2-42"
WAITS = merge_phase.review_step.WAITS_FOR_MERGE
WORKFLOWS = Path(designs.ROOT, ".github/workflows")


def pull(branch=BRANCH, number=301, repository=HOME):
    return {"number": number, "head": {
        "ref": branch, "sha": HEAD, "repo": {"full_name": repository}}}


def check(conclusion, name="Quality / Ubuntu"):
    return {"name": name, "conclusion": conclusion}


class Rest:
    def __init__(self, **answers):
        self.pulls = answers.get("pulls", [pull()])
        self.files = answers.get("files", ["server/a.cpp",
                                           "docs/designs/pub-sub.md"])
        self.checks = answers.get("checks", [
            check("success"), check("skipped", "Improve proofs")])
        self.runs = answers.get("runs", [])
        self.pushed = answers.get("pushed", "2027-01-02T05:30:00Z")

    def get_all(self, path, key=None):
        if path == f"{BASE}/pulls?state=open&base=main":
            return self.pulls
        if path == f"{BASE}/pulls/301/files":
            return [{"filename": name} for name in self.files]
        assert (path, key) == (f"{BASE}/commits/{HEAD}/check-runs",
                               "check_runs"), path
        return self.checks

    def get(self, path):
        if path == f"{BASE}/commits/main":
            return {"sha": MAIN, "commit": {"committer": {
                "date": self.pushed}}}
        assert path.startswith(f"{BASE}/actions/workflows/ci.yml/runs?"
                               f"head_sha={MAIN}"), path
        return {"workflow_runs": self.runs}


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.state = {"draft": False, "head": HEAD,
                      "mergeable_state": "clean"}
        self.reason, self.protected = WAITS, []
        self.approved = {"pub-sub": designs.parse(document(
            "built", "planned", "planned"))}
        for module, name, answer in (
                (merge_phase.review_step, "pr_state",
                 lambda *_: self.state),
                (merge_phase.review_step, "decide_pr",
                 lambda *_: ("none", self.reason, {})),
                (merge_phase.coordinator, "pull_facts",
                 lambda *_: (HEAD, BRANCH, self.protected)),
                (merge_phase.designs, "load", lambda: self.approved)):
            change = unittest.mock.patch.object(module, name,
                                                side_effect=answer)
            change.start()
            self.addCleanup(change.stop)

    def why(self, branch=BRANCH, **answers):
        return merge_phase.left_to_the_owner(
            Rest(**answers), pull(branch), self.approved, NOW)

    def test_a_phase_that_only_waits_for_its_merge(self):
        self.assertIsNone(self.why())

    def test_what_stays_the_owners(self):
        no_phase = "it is no phase of an approved design"
        for branch in ("feature", "auto/2027-01-02-implement-7",
                       "auto/design-2027-01-02-7", "auto/phase-other-1-7",
                       "auto/phase-pub-sub-9-7"):
            self.assertEqual(self.why(branch), no_phase)
        self.assertEqual(self.why(files=["docs/designs/pub-sub.md"]),
                         "a correction of the design is the owner's to "
                         "approve")
        self.protected = ["autoloop/", "scripts/measure/"]
        self.assertEqual(self.why(),
                         "it changes autoloop/, scripts/measure/")
        self.protected = []
        self.approved["pub-sub"]["problems"] = ["odd"]
        self.assertEqual(self.why(), no_phase)

    def test_what_is_not_done_yet(self):
        for change, said in (({"draft": True}, "it is a draft"),
                             ({"head": "b" * 40}, "it has a new commit"),
                             ({"mergeable_state": "behind"},
                              "GitHub calls it behind")):
            before = dict(self.state)
            self.state.update(change)
            self.assertEqual(self.why(), said)
            self.state = before
        for conclusion in ("failure", "cancelled", None):
            self.assertEqual(self.why(checks=[
                check("success"), check(conclusion, "Fuzz")]),
                "not passed: Fuzz")
        self.assertEqual(self.why(checks=[]), "not passed: no check ran")
        # Any other word of the review loop, such as the owner's comment that
        # nobody answered.
        self.reason = "the owner commented after the last answer"
        self.assertEqual(self.why(), self.reason)

    def run_it(self, off="", **answers):
        calls = []
        rest = Rest(**answers)
        with unittest.mock.patch.object(merge_phase, "Rest",
                                        return_value=rest), \
                unittest.mock.patch.object(
                    merge_phase.subprocess, "run",
                    side_effect=lambda call, check: calls.append(call)), \
                unittest.mock.patch.dict(os.environ, {
                    "AUTO_MERGE_PHASES": off}), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(merge_phase.main(NOW), 0)
        return calls, said.getvalue()

    def test_it_merges_the_commit_it_read_and_starts_mains_ci(self):
        # The push of this token starts nothing. Main's last commit has its
        # run, and the merge makes a new one.
        done = {"id": 5, "event": "push", "conclusion": "success"}
        calls, said = self.run_it(runs=[done], pulls=[
            pull("feature", 300), pull()])
        self.assertEqual(calls, [
            ["gh", "api", "-X", "PUT", f"{BASE}/pulls/301/merge", "-f",
             "merge_method=squash", "-f", f"sha={HEAD}", "--silent"],
            ["gh", "workflow", "run", "ci.yml", "--ref", "main"]])
        self.assertIn("#301 at aaaaaaa", said)

    def test_what_keeps_it_from_merging(self):
        done = {"id": 5, "event": "push", "conclusion": "success"}
        for answers in ({"off": "off"}, {"pulls": []},
                        {"pulls": [pull(repository="x/y")]},
                        {"checks": [check("failure")]}):
            self.assertEqual(self.run_it(runs=[done], **answers)[0], [])
        # One that GitHub cannot say all of waits for the next run.
        merge_phase.review_step.pr_state.side_effect = (
            merge_phase.RestError("502"))
        calls, said = self.run_it(runs=[done])
        self.assertEqual(calls, [])
        self.assertIn("#301: error: reading it: 502", said)

    def test_mains_newest_commit_always_gets_its_ci(self):
        def run(**changes):
            return {"id": 5, "event": "workflow_dispatch",
                    "conclusion": "failure", "created_at": "2027", **changes}
        start = ["gh", "workflow", "run", "ci.yml", "--ref", "main"]
        for answers, wanted in (
                # The run that was to start it was lost.
                ({}, [start]),
                # GitHub is about to start a push's own.
                ({"pushed": "2027-01-02T05:57:00Z"}, []),
                # A fork's branch may be called main.
                ({"runs": [run(event="pull_request")]}, [start]),
                ({"runs": [run(conclusion=None)]}, []),
                ({"runs": [run(conclusion="success")]}, []),
                # Only a push's failed run gets to rerun.yml by itself.
                ({"runs": [run(event="push")]}, []),
                ({"runs": [run(id=4), run(created_at="2028")]},
                 [[merge_phase.RERUN, "5"]]),
                ({"runs": [run(created_at="2028", conclusion=None),
                           run(id=4)]}, [])):
            self.assertEqual(self.run_it(pulls=[], **answers)[0], wanted,
                             answers)
        self.assertTrue(os.access(merge_phase.RERUN, os.X_OK))

    def test_record_runs_it_without_an_agent(self):
        text = (WORKFLOWS / "automation.yml").read_text()
        name = ("- name: Merge a phase that the owner approved with its "
                "design\n")
        record = text.split("\n  record:\n")[1]
        step = record.split(name)[1].split("\n      - ")[0]
        for part in ("inputs.loop == 'review'", "inputs.mode == 'live'",
                     "github.ref == 'refs/heads/main'",
                     "continue-on-error: true",
                     "AUTO_MERGE_PHASES: ${{ vars.AUTO_MERGE_PHASES }}",
                     "GH_TOKEN: ${{ github.token }}"):
            self.assertIn(part, step)
        self.assertLess(record.index("- name: Append to the run log"),
                        record.index(name))
        # The self-improvement may not widen it.
        self.assertIn("autoloop/engine/merge_phase.py",
                      merge_phase.coordinator.improve_step.FORBIDDEN)


if __name__ == "__main__":
    unittest.main()

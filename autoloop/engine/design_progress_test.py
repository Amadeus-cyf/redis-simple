#!/usr/bin/env python3
"""Tests of design_progress.py: the issue that shows how far an approved
design is."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import design_progress
import designs
from designs_test import document

HOME = design_progress.project.REPOSITORY
WAITS = {"asked": "design:pub/sub", "why": "weekly quota pace: 81% | used"}


class Rest:
    def __init__(self, pulls=(), issues=()):
        self.pulls, self.issues = list(pulls), list(issues)

    def get_all(self, path):
        if "/pulls?" in path:
            return self.pulls
        assert "creator=github-actions%5Bbot%5D" in path, path
        return self.issues


def pull(branch, number=301, repository=HOME):
    return {"number": number, "head": {
        "ref": branch, "repo": {"full_name": repository}}}


class ProgressTest(unittest.TestCase):
    def states(self, *statuses, pulls=(), plan=None, line=None, needs=None):
        return design_progress.states(
            "pub-sub", designs.parse(document(*statuses, needs=needs)),
            pulls, plan or {}, line or {})

    def test_each_phase_says_where_it_is(self):
        self.assertEqual(
            self.states("built", "planned", "planned", line=WAITS),
            ["built", "next: weekly quota pace: 81% | used", "after 2"])
        # The run was for something else, or ended without a pull request.
        self.assertEqual(self.states("planned", line={"asked": ""}), ["next"])
        self.assertEqual(
            self.states("planned", line=dict(
                WAITS, agent="auto-research", outcome="usage-limit")),
            ["next: the last run ended as `usage-limit` without its pull "
             "request"])
        # One phase at a time, whichever design it is of.
        needs = ["none", "none"]
        self.assertEqual(
            self.states("planned", "planned", needs=needs, line=WAITS,
                        pulls=[pull("auto/phase-pub-sub-1-42")]),
            ["in review: #301", "can start: one phase is built at a time"])
        self.assertEqual(
            self.states("planned", line=WAITS,
                        pulls=[pull("auto/phase-other-1-42")]),
            ["can start: one phase is built at a time"])
        self.assertEqual(
            self.states("planned", line=WAITS, pulls=[pull("feature")]),
            ["next: weekly quota pace: 81% | used"])
        # Only the owner can go on.
        held = {"waits_for_owner": ["other: x", "pub-sub: its phase 1 was "
                                    "closed without merging (#290)"]}
        self.assertEqual(self.states("planned", plan=held, line=WAITS), [
            "**waits for you**: its phase 1 was closed without merging "
            "(#290)"])
        # Also while another design's phase is in review.
        self.assertEqual(
            self.states("planned", plan=held, line=WAITS,
                        pulls=[pull("auto/phase-other-1-42")]),
            ["**waits for you**: its phase 1 was closed without merging "
             "(#290)"])

    def update(self, *statuses, issues=(), pulls=()):
        sent = []
        design_progress.update(
            Rest(pulls, issues), lambda *call: sent.append(call),
            {"pub-sub": designs.parse(document(*statuses))}, {}, WAITS)
        return sent

    def test_one_issue_a_design_that_changes_with_it(self):
        (method, path, fields), = self.update("built", "planned")
        self.assertEqual((method, path, fields["title"]), (
            "POST", f"repos/{HOME}/issues", "Progress of the pub-sub design"))
        self.assertIn("1 of 2 phases of [pub-sub]", fields["body"])
        self.assertIn("| 1. Part 1 | built |\n| 2. Part 2 | next: weekly "
                      "quota pace: 81% / used |\n", fields["body"])
        issue = {"number": 9, "state": "open", **fields}
        # GitHub returns a body with other line ends at its end.
        issue["body"] = issue["body"].strip()
        self.assertEqual(self.update("built", "planned", issues=[issue]), [])
        change, = self.update("built", "planned", issues=[issue], pulls=[
            pull("auto/phase-pub-sub-2-42")])
        self.assertEqual(change[:2], ("PATCH", f"repos/{HOME}/issues/9"))
        self.assertEqual(list(change[2]), ["body"])
        self.assertIn("in review: #301", change[2]["body"])
        # A fork's branch may have any name.
        self.assertEqual(self.update(
            "built", "planned", issues=[issue], pulls=[
                pull("auto/phase-pub-sub-2-42", repository="x/y")]), [])

    def test_it_ends_with_the_last_phase(self):
        issue = {"number": 9, "state": "open", "body": "old",
                 "title": "Progress of the pub-sub design"}
        (_, _, fields), = self.update("built", "built", issues=[issue])
        self.assertEqual((fields["state"], fields["state_reason"]),
                         ("closed", "completed"))
        # Closed is closed, and a design built before has no issue.
        closed = dict(issue, state="closed", body=fields["body"])
        self.assertEqual(self.update("built", "built", issues=[closed]), [])
        self.assertEqual(self.update("built", "built"), [])
        # One that the owner closed early is kept, not opened again.
        (_, _, fields), = self.update("built", "planned", issues=[
            dict(closed, body="old")])
        self.assertEqual(list(fields), ["body"])
        # A pull request is no issue, whatever its title.
        self.assertEqual(self.update("built", "planned", issues=[
            dict(issue, pull_request={})])[0][0], "POST")

    def test_a_design_that_cannot_be_read_is_left_out(self):
        self.assertEqual(self.update("odd"), [])

    def test_record_runs_it_after_the_log(self):
        text = (designs.ROOT / ".github/workflows/automation.yml").read_text()
        record = text.split("\n  record:\n")[1]
        name = "- name: Show how far each approved design is\n"
        step = record.split(name)[1].split("\n      - ")[0]
        for part in ("inputs.loop == 'research'", "inputs.mode == 'live'",
                     "github.ref == 'refs/heads/main'",
                     "continue-on-error: true", "/plan/plan.json",
                     "/record/line.json"):
            self.assertIn(part, step)
        self.assertLess(record.index("- name: Append to the run log"),
                        record.index(name))


if __name__ == "__main__":
    unittest.main()

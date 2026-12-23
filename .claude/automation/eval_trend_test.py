#!/usr/bin/env python3
"""Tests of eval_trend.py. No network.

Run: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import datetime
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eval_trend as trend  # noqa: E402

NOW = datetime.datetime(2026, 12, 24, 12, tzinfo=datetime.timezone.utc)
HEAD, NEXT = "a" * 40, "b" * 40


def post(number, body, when, **fields):
    return {"id": number, "user": {"login": "claude[bot]"}, "body": body,
            "author_association": "NONE", "created_at": when,
            "submitted_at": when, **fields}


def pull_data():
    """A round with three points, answered, then the LGTM."""
    def point(number, severity):
        return post(number, f"🔍 **Review agent** · **{severity}**\n\nx",
                    "2026-12-22T10:00:00Z", pull_request_review_id=1)

    def reply(number, to, text):
        return post(number, f"🛠️ **Implementation agent**\n\n{text}",
                    "2026-12-22T11:00:00Z", in_reply_to_id=to,
                    pull_request_review_id=3)
    return {
        "pull": {"number": 8, "head": {"sha": NEXT}, "additions": 5,
                 "deletions": 5, "merged_at": "2026-12-23T01:00:00Z"},
        "reviews": [
            post(1, "🔍 **Review agent** · round 1 of 3 · head "
                 f"{HEAD[:7]}\n\nText.", "2026-12-22T10:00:00Z",
                 commit_id=HEAD),
            post(2, f"🔍 **Review agent** · LGTM · head {NEXT[:7]}",
                 "2026-12-22T12:00:00Z", commit_id=NEXT)],
        "review_comments": [
            point(11, "must-fix"), point(12, "should-fix"), point(13, "nit"),
            point(14, "should-fix"), reply(21, 11, "Fixed in bbbbbbb."),
            reply(22, 12, "Declined: it is meant so.")],
        "issue_comments": [], "commits": [{"sha": HEAD}, {"sha": NEXT}]}


class ObserveTest(unittest.TestCase):
    def test_the_points_and_what_became_of_them(self):
        self.assertEqual(trend.observe(pull_data(), NOW), {
            "pr": 8, "week": "2026-12-21", "rounds": 1,
            "answers": {"fixed": 1, "declined": 1, "no reply": 1}})

    def test_a_pull_request_without_a_review_is_left_out(self):
        data = {**pull_data(), "reviews": [], "review_comments": []}
        self.assertIsNone(trend.observe(data, NOW))

    def test_a_week_starts_on_monday(self):
        for time, monday in (("2026-12-21T00:00:00Z", "2026-12-21"),
                             ("2026-12-27T23:59:59Z", "2026-12-21"),
                             ("2026-12-28T00:00:00Z", "2026-12-28")):
            self.assertEqual(trend.week(time), monday)


class CorrectedTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.git("init", "-q", "-b", "main")

    def git(self, *arguments):
        subprocess.run(["git", "-C", self.root, "-c", "user.name=x", "-c",
                        "user.email=x@example.com", *arguments], check=True,
                       capture_output=True)

    def commit(self, title, text, name="file"):
        with open(os.path.join(self.root, name), "w") as file:
            file.write(text)
        self.git("add", "--all")
        self.git("commit", "-q", "-m", title)

    def test_a_fix_counts_against_the_lines_it_changes(self):
        self.commit("Start (#1)", "a\nb\nc\n")
        self.commit("Automation: count (#2)", "a\nb2\nc\n")
        self.commit("Automation: more (#3)", "a\nb2\nc\nd\n")
        # Neither a title that only names fixes, nor added lines count.
        self.commit("Automation: score fixes (#4)", "a\nb2\nc\nd2\n")
        self.commit("Automation: fix the count (#5)", "a\nb3\nc\nd2\ne\n")
        self.commit("[auto-fix] The end (#6)", "a\nb3\nc\n")
        self.assertEqual(trend.corrected(self.root, "2000-01-01"), {
            2: {"#5"}, 4: {"#6"}, 5: {"#6"}})

    def test_which_titles_correct_something(self):
        for title, expected in (
                ("Automation: fix the brief", True), ("Fix a leak", True),
                ("[auto-fix] AOF: wait", True), ("Revert \"x\"", True),
                ("Automation: evaluate fixes, and more", False),
                ("Tests: wait instead of a fixed 2.5 s", False),
                ("Fixtures for the tests", False)):
            self.assertEqual(bool(trend.CORRECTS.match(title)), expected,
                             title)


class ReportTest(unittest.TestCase):
    def data(self):
        def run(outcome, when="2026-12-22T10:00:00+00:00", **fields):
            return {"time": when, "agent": "auto-fix", "outcome": outcome,
                    "pr": 8, "run": 5, **fields}
        rows = [{"pr": number, "week": "2026-12-21", "rounds": rounds,
                 "answers": answers} for number, rounds, answers in (
                     (8, 1, {"fixed": 2, "declined": 1}),
                     (9, 4, {"fixed": 1, "no reply": 1, "answered": 1}))]
        return {"start": datetime.date(2026, 12, 14), "rows": rows,
                "log": [run("success"), run("usage-limit"), run("failure"),
                        run("no-progress"), run("dry-run"),
                        run("none", agent=None),
                        run("success", "2026-12-20T23:00:00+00:00")],
                "costs": {8: (2.0, True), 9: (4.0, True)},
                "corrected": {9: {"#12", "#11"}, 1: {"#9"}}}

    def test_a_week_of_the_table(self):
        self.assertEqual(
            trend.line(self.data(), "2026-12-21"),
            "| 2026-12-21 | 2 | 2.5 | 6 | 3 | 1 | 2 | $3.00 | 4 | 1 | 2 | "
            "#9 |")
        self.assertEqual(
            trend.line(self.data(), "2026-12-14"),
            "| 2026-12-14 | 0 | — | 0 | 0 | 0 | 0 | — | 1 | 0 | 0 | 0 |")

    def test_a_missing_cost_is_told(self):
        data = self.data()
        data["costs"][9] = (4.0, False)
        self.assertIn("| ≥ $3.00 |", trend.line(data, "2026-12-21"))

    def test_every_row_fits_the_heading(self):
        text = trend.report(self.data(), 2)
        table = [line for line in text.splitlines() if line.startswith("|")]
        self.assertEqual({line.count("|") for line in table}, {13})
        self.assertEqual(len(table), 4)
        self.assertIn("- #9: by #11, #12", text)
        self.assertNotIn("- #1:", text)

    def test_a_pull_requests_cost_sums_its_runs(self):
        log = [{"pr": 8, "agent": "auto-review", "run": 1,
                "outcome": "success"},
               {"pr": 8, "agent": "auto-fix", "run": 2, "outcome": "success"},
               {"pr": 9, "agent": "auto-fix", "run": 3, "outcome": "failure"},
               {"pr": 8, "agent": None, "run": 4, "outcome": "quota-wait"},
               {"pr": None, "agent": "auto-fix", "run": 5,
                "outcome": "success"}]
        with unittest.mock.patch.object(
                trend.evidence, "agent_usage",
                side_effect=lambda _, run, slot: {
                    1: {"total_cost_usd": 1.5},
                    2: {"total_cost_usd": 2}}.get(run)):
            self.assertEqual(trend.spent(None, log),
                             {8: (3.5, True), 9: (0, False)})


if __name__ == "__main__":
    unittest.main()

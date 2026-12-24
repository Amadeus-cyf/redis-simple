#!/usr/bin/env python3
"""Tests of eval_trend.py. No network.

Run: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import base64
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eval_trend as trend  # noqa: E402
import next_step_test as fixtures  # noqa: E402
from gh_rest import RateLimitError, RestError  # noqa: E402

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
        "pull": {"number": 8, "head": {"sha": NEXT, "ref": "auto/x"},
                 "additions": 5, "deletions": 5,
                 "created_at": "2026-12-20T01:00:00Z",
                 "merged_at": "2026-12-23T01:00:00Z"},
        "files": [],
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
            "pr": 8, "opened": "2026-12-20T01:00:00Z",
            "week": "2026-12-21", "rounds": 1,
            "answers": {"fixed": 1, "declined": 1, "no reply": 1}})

    def test_a_contested_point_counts_by_its_last_answer(self):
        data = pull_data()
        # Round 2 contests the declined should-fix, which is then fixed.
        data["reviews"].insert(1, post(
            4, f"🔍 **Review agent** · round 2 of 3 · head {HEAD[:7]}\n\nx",
            "2026-12-22T11:20:00Z", commit_id=HEAD))
        data["review_comments"] += [
            post(31, "🔍 **Review agent**\n\nStill open: it is a bug.",
                 "2026-12-22T11:19:00Z", in_reply_to_id=12,
                 pull_request_review_id=4),
            post(32, "🛠️ **Implementation agent**\n\nFixed in ccccccc.",
                 "2026-12-22T11:40:00Z", in_reply_to_id=12,
                 pull_request_review_id=5)]
        found = trend.observe(data, NOW)
        self.assertEqual(found["rounds"], 2)
        self.assertEqual(found["answers"], {"fixed": 2, "no reply": 1})

    def test_a_point_the_lgtm_leaves_for_the_owner_counts_once(self):
        data = pull_data()
        data["reviews"][-1]["body"] += (
            "\n\n**Should-fix**\n\n1. The point of round 1 is still open.\n")
        loop = trend.review_loop.Loop(data, trend.evidence.REPOSITORY, NOW)
        self.assertEqual([p["severity"] for p in loop.events[-1]["points"]],
                         ["should-fix"])
        self.assertEqual(trend.observe(data, NOW)["answers"], {
            "fixed": 1, "declined": 1, "no reply": 1})

    def test_a_pull_request_without_a_review_is_left_out(self):
        data = {**pull_data(), "reviews": [], "review_comments": []}
        self.assertIsNone(trend.observe(data, NOW))

    def test_a_week_starts_on_monday(self):
        for time, monday in (("2026-12-21T00:00:00Z", "2026-12-21"),
                             ("2026-12-27T23:59:59Z", "2026-12-21"),
                             ("2026-12-28T00:00:00Z", "2026-12-28")):
            self.assertEqual(trend.week(time), monday)

    def test_a_mondays_report_ends_with_the_week_before(self):
        date = datetime.date
        for day, last in ((21, date(2026, 12, 14)), (22, date(2026, 12, 21)),
                          (27, date(2026, 12, 21)), (28, date(2026, 12, 21))):
            now = datetime.datetime(2026, 12, day, 1, 43,
                                    tzinfo=datetime.timezone.utc)
            week = datetime.timedelta(weeks=1)
            self.assertEqual(trend.window(1, now), (last, last + week))
            self.assertEqual(trend.window(6, now), (last - 5 * week,
                                                    last + week))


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

    def test_a_fix_that_moves_a_submodule_is_read(self):
        self.commit("Start (#1)", "a\n")
        for title, commit in (("Build: pin it (#2)", HEAD),
                              ("Build: fix the pin (#3)", NEXT)):
            self.git("update-index", "--add", "--cacheinfo",
                     f"160000,{commit},dep")
            with open(os.path.join(self.root, "file"), "a") as file:
                file.write(title + "\n")
            self.git("add", "file")
            self.git("commit", "-q", "-m", title)
        self.assertEqual(trend.corrected(self.root, "2000-01-01"), {})

    def test_a_file_whose_name_has_a_space_is_read(self):
        self.commit("Start (#1)", "a\n", "a file")
        self.commit("Fix it (#2)", "b\n", "a file")
        self.assertEqual(trend.corrected(self.root, "2000-01-01"),
                         {1: {"#2"}})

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
            return {"time": when, "agent": "auto-fix", "action": "fix",
                    "outcome": outcome, "pr": 8, "run": 5, **fields}
        rows = [{"pr": number, "week": "2026-12-21", "rounds": rounds,
                 "answers": answers} for number, rounds, answers in (
                     (8, 1, {"fixed": 2, "declined": 1}),
                     (9, 4, {"fixed": 1, "no reply": 1, "answered": 1}))]
        return {"start": datetime.date(2026, 12, 14), "rows": rows,
                "logged": "2026-12-14",
                "log": [run("success"), run("usage-limit"), run("failure"),
                        run("no-progress"), run("cancelled"),
                        run("unverified"), run("dry-run"),
                        run("success", "2026-12-20T23:00:00+00:00")],
                "costs": {8: (2.0, True), 9: (4.0, True)},
                "corrected": {9: {"#12", "#11"}, 1: {"#9"}}}

    def test_a_week_of_the_table(self):
        self.assertEqual(
            trend.line(self.data(), "2026-12-21"),
            "| 2026-12-21 | 2 | 2.5 | 6 | 3 | 1 | 2 | $3.00 | 6 | 1 | 4 | "
            "#9 |")
        self.assertEqual(
            trend.line(self.data(), "2026-12-14"),
            "| 2026-12-14 | 0 | — | 0 | 0 | 0 | 0 | — | 1 | 0 | 0 | 0 |")

    def test_a_week_before_the_run_log_has_no_runs_to_count(self):
        data = self.data()
        row = "| 2026-12-07 | 0 | — | 0 | 0 | 0 | 0 | — | — | — | — | 0 |"
        self.assertEqual(trend.line(data, "2026-12-07"), row)
        data.update(log=[], logged=None)
        self.assertEqual(trend.line(data, "2026-12-07"), row)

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


def archive(dollars):
    """An agent's transcript, as the artifact's zip."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as file:
        file.writestr("claude-execution-output.json", json.dumps([{
            "type": "result", "total_cost_usd": dollars,
            "usage": dict.fromkeys(trend.evidence.TOKENS, 1)}]))
    return buffer.getvalue()


class CountingRest(fixtures.FakeRest):
    """FakeRest that counts its requests as Rest does."""
    requests = 0

    def get(self, path):
        self.requests += 1
        return super().get(path)

    def download(self, path):
        self.requests += 1
        found = super().download(path)
        if isinstance(found, Exception):
            raise found
        return found


class CollectTest(unittest.TestCase):
    """PRs 8 (reviewed), 9 (not reviewed) and 10 (merged after the table's
    last week), with a run log from before the table's first week."""

    def setUp(self):
        base = trend.BASE
        data = pull_data()
        pulls = [{"number": number, "merged_at": merged,
                  "updated_at": "2026-12-28T01:00:00Z"}
                 for number, merged in (
                     (8, data["pull"]["merged_at"]),
                     (9, "2026-12-22T01:00:00Z"),
                     (10, "2026-12-28T01:00:00Z"), (11, None))]
        self.log = [self.run_of(*fields) for fields in (
            (1, "2026-12-19T01:00:00+00:00", None, None, "none", 5),
            (2, "2026-12-20T02:00:00+00:00", "auto-implement", "fix"),
            (3, "2026-12-22T10:00:00+00:00", "auto-review", "review"),
            (4, "2026-12-22T11:00:00+00:00", "auto-fix", "fix"),
            # Neither is the review loop's.
            (5, "2026-12-22T12:00:00+00:00", "auto-research", "implement",
             "failure", None),
            (6, "2026-12-22T13:00:00+00:00", "smoke", "review"))]
        artifacts = [{"id": 100 + run, "name": "transcript",
                      "workflow_run": {"id": run}} for run in (2, 3, 4, 5, 6)]
        self.responses = {
            f"{base}/pulls?state=closed&sort=updated&direction=desc"
            "&per_page=100&page=1": pulls,
            f"{base}/pulls/8": data["pull"],
            f"{base}/pulls/8/reviews": data["reviews"],
            f"{base}/pulls/8/comments": data["review_comments"],
            f"{base}/issues/8/comments": data["issue_comments"],
            f"{base}/pulls/8/commits": data["commits"],
            f"{base}/pulls/9/reviews": [
                post(5, "🔍 **Review agent** · LGTM", "2026-12-22T10:00:00Z",
                     user={"login": "stranger"})],
            f"{base}/actions/artifacts?name=transcript":
                {"artifacts": artifacts},
            f"{base}/actions/artifacts?name=transcript-2": {"artifacts": []}}
        self.downloads = {
            f"{base}/actions/artifacts/{100 + run}/zip": archive(dollars)
            for run, dollars in ((2, 4), (3, 1.5), (4, 2), (5, 50), (6, 60))}

    @staticmethod
    def run_of(run, time, agent, action, outcome="success", pr=8):
        return {"mode": "live", "run": run, "time": time, "agent": agent,
                "action": action, "outcome": outcome, "pr": pr}

    def collect(self, limit=trend.REQUESTS):
        raw = "\n".join(json.dumps(r) for r in self.log).encode()
        rest = CountingRest({
            **self.responses,
            f"{trend.BASE}/contents/runs.jsonl?ref=auto-research-state": {
                "encoding": "base64", "content": base64.b64encode(raw)}},
            self.downloads)
        monday = datetime.datetime(2026, 12, 28, 1, 43,
                                   tzinfo=datetime.timezone.utc)
        with unittest.mock.patch.object(trend, "corrected",
                                        return_value={}):
            return trend.collect(rest, "", 1, monday, limit), rest

    def test_the_weeks_pull_requests_and_the_review_loops_runs(self):
        data, rest = self.collect()
        self.assertEqual([row["pr"] for row in data["rows"]], [8])
        self.assertEqual([r["run"] for r in data["log"]], [2, 3, 4])
        # Run 2 is older than the table's first week, and counts.
        self.assertEqual(data["costs"], {8: (7.5, True)})
        self.assertEqual(data["logged"], "2026-12-14")
        # The list, one for #9, five for #8, the log, the two lists of
        # transcripts, and one for each of #8's runs.
        self.assertEqual(rest.requests, 1 + 1 + 5 + 1 + 2 + 3)
        self.assertIn("| 2026-12-21 | 1 | 1 | 3 | 1 | 1 | 1 | $7.50 | 2 | 0 "
                      "| 0 | 0 |", trend.report(data, 1))

    def test_a_pull_request_older_than_the_log_has_an_incomplete_cost(self):
        self.log = self.log[2:]
        data, _ = self.collect()
        self.assertEqual(data["costs"], {8: (3.5, False)})

    def test_a_missing_transcript_leaves_the_cost_incomplete(self):
        del self.downloads[f"{trend.BASE}/actions/artifacts/103/zip"]
        self.assertEqual(self.collect()[0]["costs"], {8: (6.0, False)})

    def test_the_newest_transcripts_are_read_within_the_limit(self):
        data, rest = self.collect(limit=11)
        self.assertEqual(rest.requests, 11)
        self.assertEqual(data["costs"], {8: (2.0, False)})

    def test_more_pull_requests_than_the_limit_allows_end_the_report(self):
        with self.assertRaisesRegex(RestError, "ask for fewer weeks"):
            self.collect(limit=6)

    def test_a_rate_limit_is_not_a_missing_transcript(self):
        self.downloads[f"{trend.BASE}/actions/artifacts/103/zip"] = (
            RateLimitError("API rate limit exceeded (HTTP 403)"))
        with self.assertRaises(RateLimitError):
            self.collect()


if __name__ == "__main__":
    unittest.main()

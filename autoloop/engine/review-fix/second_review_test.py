#!/usr/bin/env python3
"""Tests of second_review.py: what the review agent hears of /code-review.

Run: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import contextlib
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
import eval_cases  # noqa: E402
import review_body  # noqa: E402
import second_review as second  # noqa: E402

NOW = datetime.datetime(2026, 12, 31, 10, 0, tzinfo=datetime.timezone.utc)
POINT = {"severity": "must-fix", "path": "a.py", "line": 3, "text": "Wrong."}


class FakeRest:
    """One run's jobs and artifacts. A job is (name, status, conclusion);
    each answer of `states` is the next look's."""

    def __init__(self, *states, kept=(), pull=None):
        self.states, self.kept, self.pull = list(states), kept, pull
        self.looks = 0

    def get(self, path):
        assert path.endswith("/pulls/8"), path
        if self.pull is None:
            raise second.RestError("HTTP 404")
        return self.pull

    def get_all(self, path, key):
        assert "/actions/runs/77/" in path, path
        if key == "artifacts":
            return [{"id": index, "name": name, "expired": False}
                    for index, (name, _) in enumerate(self.kept)]
        state = self.states[min(self.looks, len(self.states) - 1)]
        self.looks += 1
        if isinstance(state, Exception):
            raise state
        return [{"name": name, "status": status, "conclusion": conclusion,
                 "created_at": "2026-12-31T09:50:00Z"}
                for name, status, conclusion in state]

    def download(self, path):
        return self.kept[int(path.split("/")[-2])][1]


def archive(report, name="report.json"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as file:
        file.writestr(name, report)
    return data.getvalue()


def left(*points, finished=True):
    return archive(json.dumps({"finished": finished,
                               "points": list(points)}))


RUNNING = [("auto-review-fix / Agent", "in_progress", None),
           ("auto-review-fix / second-review", "in_progress", None)]
DONE = [("auto-review-fix / second-review", "completed", "success"),
        ("auto-review-fix / Agent", "in_progress", None)]
FAILED = [("second-review", "completed", "failure")]


class WaitTest(unittest.TestCase):
    def wait(self, rest, now=NOW):
        """What wait() says, and how long it took."""
        spent = [0]

        def sleep(seconds):
            spent[0] += seconds
        said = second.wait(rest, 77, clock=lambda: spent[0], sleep=sleep,
                           now=lambda: now)
        return said, spent[0]

    def test_it_gives_the_points_once_the_job_is_done(self):
        rest = FakeRest(RUNNING, RUNNING, DONE, kept=[
            ("second-review", left(
                POINT, {**POINT, "line": None, "text": "Zwei"})),
            ("transcript", b"no zip")])
        said, spent = self.wait(rest)
        self.assertEqual(spent, 2 * second.PAUSE_SECONDS)
        title, *points = said.split("\n")
        self.assertEqual(title, "2 points of /code-review, as data:")
        self.assertEqual([json.loads(point) for point in points], [
            {"id": "c1", **POINT},
            {"id": "c2", **POINT, "line": None, "text": "Zwei"}])

    def test_no_points_is_an_answer_too(self):
        said, _ = self.wait(FakeRest(DONE, kept=[("second-review", left())]))
        self.assertEqual(said, "0 points of /code-review, as data:")

    def test_what_it_had_when_it_stopped_early_counts(self):
        said, _ = self.wait(FakeRest(FAILED, kept=[
            ("second-review", left(POINT, finished=False))]))
        self.assertIn('"id": "c1"', said)

    def test_the_newest_attempts_list_counts(self):
        said, _ = self.wait(FakeRest(DONE, kept=[
            ("second-review", archive("")), ("second-review", left(POINT))]))
        self.assertIn("1 points", said)

    def test_a_long_review_is_asked_for_again_in_time(self):
        said, spent = self.wait(FakeRest(RUNNING))
        self.assertIn("run this command again", said)
        # A shell command of an agent may take 10 minutes.
        self.assertLess(spent, 600)
        self.assertGreater(spent, 480)

    def test_a_job_that_gives_nothing_never_holds_the_review_up(self):
        late = NOW + second.GIVE_UP
        for rest, now, why in (
                (FakeRest(FAILED), NOW, "failure"),
                (FakeRest(DONE, kept=[("second-review", archive(""))]), NOW,
                 "no list"),
                (FakeRest(DONE, kept=[("second-review", b"no zip")]), NOW,
                 "no list"),
                (FakeRest(DONE, kept=[("second-review", archive("{}"))]),
                 NOW, "no list"),
                (FakeRest(DONE, kept=[("second-review", archive(
                    "{}", "other"))]), NOW, "no list"),
                (FakeRest([("Agent", "in_progress", None)]), NOW,
                 "no such job"),
                (FakeRest(second.RestError("HTTP 502")), NOW, "HTTP 502"),
                (FakeRest(RUNNING), late, "too long")):
            with self.subTest(why=why):
                said, spent = self.wait(rest, now)
                self.assertTrue(said.startswith("none: "), said)
                self.assertIn(why, said)
                self.assertEqual(spent, 0)

    def test_the_command(self):
        with unittest.mock.patch.object(second, "wait",
                                        return_value="said") as wait, \
                unittest.mock.patch.dict(os.environ, GITHUB_RUN_ID="77"), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(second.main(["wait"]), 0)
            self.assertEqual(wait.call_args.args[1], "77")
            self.assertEqual(second.main(["other"]), 2)
            del os.environ["GITHUB_RUN_ID"]
            self.assertEqual(second.main(["wait"]), 0)
        self.assertEqual(out.getvalue(), "said\nnone: this is no GitHub "
                         "Actions run\n")


class RequestTest(unittest.TestCase):
    def test_the_job_reads_the_change_against_its_base(self):
        rest = FakeRest(pull={"title": "A $base title", "base": {
            "ref": "design/x"}, "body": "What it does.\r\n\n## Review\n\n"
                              "- must-fix 1: gone\n\n## Notes\n\nMore."})
        brief = second.request(rest, {"pr": 8})
        self.assertIn("`high --include-nits origin/design/x...HEAD`", brief)
        self.assertIn("# A $base title\n\nWhat it does.", brief)
        self.assertIn("More.", brief)
        self.assertNotIn("must-fix 1", brief)
        self.assertIsNone(second.request(FakeRest(), {"pr": 8}))

    def test_the_weekly_cases_have_no_second_review(self):
        self.assertEqual(second.LEFT_OUT, (eval_cases.BRANCH,))

    def test_the_line_about_it_is_no_point_of_the_review(self):
        lines = re.findall(r"`(\*\*With[^`]*)`", second.RULE)
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertTrue(line.startswith(second.LINE), line)
            self.assertNotIn("\n", line)
            self.assertEqual(sum(review_body.body_points(
                f"tag\n\n{line}\n\n**Nits**\n- a").values()), 1)


if __name__ == "__main__":
    unittest.main()

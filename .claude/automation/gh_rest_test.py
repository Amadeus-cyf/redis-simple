#!/usr/bin/env python3
"""Tests of gh_rest.py, with `gh` replaced: no test reaches the network.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import json
import os
import subprocess
import sys
import unittest
import unittest.mock

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import gh_rest  # noqa: E402


def answer(data=None, error=None):
    """What subprocess.run returns for one `gh api` call."""
    return subprocess.CompletedProcess(
        [], 0 if error is None else 1, stdout=json.dumps(data).encode(),
        stderr=(error or "").encode())


class RestTest(unittest.TestCase):
    def setUp(self):
        self.waits = []
        self.rest = gh_rest.Rest(sleep=self.waits.append)

    def run_with(self, *answers):
        """Patches subprocess.run to give these answers (or raise them) in
        turn; returns the mock, whose calls are the `gh` commands."""
        patcher = unittest.mock.patch.object(
            gh_rest.subprocess, "run", side_effect=list(answers))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def paths(self, run):
        return [call.args[0][-1] for call in run.call_args_list]

    def test_error_is_the_last_line_gh_printed(self):
        self.run_with(answer(error=(
            '{"message": "Not Found"}\ngh: Not Found (HTTP 404)\n')))
        with self.assertRaises(gh_rest.RestError) as raised:
            self.rest.get("repos/a/b")
        # The line itself, not a list's repr.
        self.assertEqual(str(raised.exception),
                         "gh api repos/a/b: gh: Not Found (HTTP 404)")
        self.assertEqual(self.waits, [])

    def test_error_without_output(self):
        self.run_with(answer(error=""))
        with self.assertRaises(gh_rest.RestError) as raised:
            self.rest.get("repos/a/b")
        self.assertEqual(str(raised.exception), "gh api repos/a/b: failed")

    def test_refusal_is_not_tried_again(self):
        run = self.run_with(answer(error=(
            "gh: GitHub access to this repository is not enabled for this "
            "session (HTTP 403)")), answer({"ok": True}))
        with self.assertRaises(gh_rest.RestError):
            self.rest.get("repos/a/b")
        self.assertEqual(run.call_count, 1)

    def test_a_rate_limit_is_told_from_other_refusals(self):
        run = self.run_with(answer(error=(
            "gh: API rate limit exceeded for installation. (HTTP 403)")))
        with self.assertRaises(gh_rest.RateLimitError):
            self.rest.get("repos/a/b")
        self.assertEqual(run.call_count, 1)
        self.run_with(answer(error="gh: Not Found (HTTP 404)"))
        with self.assertRaises(gh_rest.RestError) as raised:
            self.rest.get("repos/a/b")
        self.assertNotIsInstance(raised.exception, gh_rest.RateLimitError)

    def test_every_request_is_counted(self):
        full = [{"number": n} for n in range(gh_rest.PAGE_SIZE)]
        self.run_with(answer(error="gh: Bad Gateway (HTTP 502)"),
                      answer(full), answer([]), answer("zip"))
        self.rest.get_all("repos/a/b/pulls")
        self.rest.download("repos/a/b/zip")
        self.assertEqual(self.rest.requests, 4)

    def test_failure_that_may_pass_is_tried_again(self):
        run = self.run_with(
            answer(error="gh: Bad Gateway (HTTP 502)"),
            subprocess.TimeoutExpired("gh", gh_rest.TIMEOUT_SECONDS),
            answer({"ok": True}))
        self.assertEqual(self.rest.get("repos/a/b"), {"ok": True})
        self.assertEqual(run.call_count, 3)
        self.assertEqual(self.waits, [gh_rest.RETRY_SECONDS,
                                      gh_rest.RETRY_SECONDS * 2])
        self.assertEqual(run.call_args.kwargs["timeout"],
                         gh_rest.TIMEOUT_SECONDS)

    def test_gives_up_after_the_last_attempt(self):
        run = self.run_with(*[answer(error=(
            "gh: You have exceeded a secondary rate limit (HTTP 429)"))] * 5)
        with self.assertRaises(gh_rest.RestError) as raised:
            self.rest.download("repos/a/b/zip")
        self.assertIn("HTTP 429", str(raised.exception))
        self.assertEqual(run.call_count, gh_rest.ATTEMPTS)

    def test_missing_gh(self):
        self.run_with(FileNotFoundError("gh"))
        with self.assertRaises(gh_rest.RestError) as raised:
            self.rest.get("repos/a/b")
        self.assertEqual(str(raised.exception), "gh is not installed")

    def test_get_all_reads_every_page(self):
        full = [{"number": n} for n in range(gh_rest.PAGE_SIZE)]
        run = self.run_with(answer(full), answer(full[:3]))
        self.assertEqual(len(self.rest.get_all("repos/a/b/pulls?state=all")),
                         gh_rest.PAGE_SIZE + 3)
        self.assertEqual(self.paths(run), [
            "repos/a/b/pulls?state=all&per_page=100&page=1",
            "repos/a/b/pulls?state=all&per_page=100&page=2"])

    def test_get_all_reads_the_list_under_a_key(self):
        run = self.run_with(answer({"total_count": 1,
                                    "workflow_runs": [{"id": 7}]}))
        self.assertEqual(self.rest.get_all("repos/a/b/actions/runs",
                                           key="workflow_runs"), [{"id": 7}])
        self.assertEqual(self.paths(run),
                         ["repos/a/b/actions/runs?per_page=100&page=1"])


if __name__ == "__main__":
    unittest.main()

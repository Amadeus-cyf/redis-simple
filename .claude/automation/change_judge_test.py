#!/usr/bin/env python3
"""Tests of change_judge.py: which pull request the review loop has the
model judge grade, and when it starts none.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import datetime
import os
import sys
import unittest

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import change_judge  # noqa: E402
from gh_rest import RestError  # noqa: E402

UTC = datetime.timezone.utc
# 15:00 in Tokyo on 2026-12-14; Tokyo's day began at 15:00 UTC on the 13th.
NOW = datetime.datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
REPOSITORY = change_judge.REPOSITORY
AGENT = {"filename": ".claude/agents/auto-fix.md", "status": "modified",
         "sha": "1" * 40}
SERVER = {"filename": "server/db/db.cpp", "status": "modified",
          "sha": "2" * 40}


def pull(number, branch="feature", draft=False, labels=("auto-loop",)):
    return {"number": number, "draft": draft,
            "head": {"ref": branch, "sha": f"{number:040d}",
                     "repo": {"full_name": REPOSITORY}},
            "labels": [{"name": name} for name in labels]}


def run(number, key, when=NOW, branch="main", event="workflow_dispatch"):
    return {"display_title": change_judge.TITLE.format(pr=number, key=key),
            "head_branch": branch, "event": event,
            "created_at": when.isoformat().replace("+00:00", "Z")}


class KeyTest(unittest.TestCase):
    def test_only_the_files_the_rubric_covers_make_the_version(self):
        version = change_judge.key([AGENT])
        self.assertRegex(version, r"^[0-9a-f]{12}$")
        # A push that changes only other files, or reorders the list,
        # leaves the version as it was.
        self.assertEqual(change_judge.key([SERVER, AGENT]), version)
        self.assertIsNone(change_judge.key([SERVER]))
        self.assertIsNone(change_judge.key([]))

    def test_new_contents_or_a_new_file_make_a_new_version(self):
        version = change_judge.key([AGENT])
        self.assertNotEqual(change_judge.key([dict(AGENT, sha="3" * 40)]),
                            version)
        workflow = {"filename": ".github/workflows/ci.yml",
                    "status": "modified", "sha": "4" * 40}
        self.assertNotEqual(change_judge.key([AGENT, workflow]), version)

    def test_a_file_moved_out_of_what_the_rubric_covers_counts(self):
        moved = {"filename": "notes/auto-fix.md", "status": "renamed",
                 "previous_filename": ".claude/agents/auto-fix.md",
                 "sha": "1" * 40}
        self.assertIsNotNone(change_judge.key([moved]))


class StartedTest(unittest.TestCase):
    def test_only_the_loops_dispatches_from_main_count(self):
        runs = [run(226, "a" * 12),
                run(226, "b" * 12, branch="judge-in-loop"),
                run(226, "c" * 12, event="push"),
                {"display_title": "change-eval #226", "head_branch": "main",
                 "event": "workflow_dispatch",
                 "created_at": "2026-12-14T05:00:00Z"},
                {"display_title": "change-eval rubric main",
                 "head_branch": "main", "event": "workflow_dispatch",
                 "created_at": "2026-12-14T05:00:00Z"}]
        self.assertEqual(change_judge.started(runs), [(226, "a" * 12, NOW)])


class ChooseTest(unittest.TestCase):
    def choose(self, pulls, runs=(), files=None):
        files = files or {}
        return change_judge.choose(
            pulls, lambda number: files.get(number, [AGENT]), list(runs),
            NOW)

    def test_the_first_ready_pull_request_with_an_ungraded_version(self):
        version = change_judge.key([AGENT])
        choice, why = self.choose(
            [pull(7, draft=True), pull(8), pull(9)],
            files={8: [SERVER]})
        self.assertEqual(choice, {"pr": 9, "key": version,
                                  "head": f"{9:040d}",
                                  "attempts": change_judge.ATTEMPTS})
        self.assertIn("no run has graded", why)

    def test_a_graded_version_waits_for_a_new_one(self):
        version = change_judge.key([AGENT])
        choice, why = self.choose([pull(9)], [run(9, version)])
        self.assertIsNone(choice)
        self.assertEqual(why, "no ungraded change to the agents")
        newer = [dict(AGENT, sha="5" * 40)]
        choice, _ = self.choose([pull(9)], [run(9, version)],
                                files={9: newer})
        self.assertEqual(choice["key"], change_judge.key(newer))

    def test_a_pull_request_gets_at_most_its_share(self):
        yesterday = NOW - datetime.timedelta(days=1)
        runs = [run(9, f"{n:012x}", when=yesterday)
                for n in range(change_judge.PER_PULL)]
        choice, why = self.choose([pull(9), pull(10)], runs)
        self.assertEqual(choice["pr"], 10)
        choice, why = self.choose([pull(9)], runs)
        self.assertIsNone(choice)
        self.assertIn("#9 had 3 gradings", why)

    def test_the_days_cap_counts_tokyos_day(self):
        # 16:00 UTC on the 13th is 01:00 on the 14th in Tokyo: today.
        today = datetime.datetime(2026, 12, 13, 16, 0, tzinfo=UTC)
        before = datetime.datetime(2026, 12, 13, 14, 59, tzinfo=UTC)
        runs = [run(1, "a" * 12, when=today), run(2, "b" * 12, when=today)]
        choice, why = self.choose([pull(9)], runs)
        self.assertIsNone(choice)
        self.assertIn("2 gradings started today", why)
        runs[1] = run(2, "b" * 12, when=before)
        choice, _ = self.choose([pull(9)], runs)
        self.assertEqual(choice["pr"], 9)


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
    BASE = f"repos/{REPOSITORY}"

    def responses(self, pulls, runs=()):
        answer = {f"{self.BASE}/pulls": pulls,
                  f"{self.BASE}/actions/workflows/change-eval.yml/runs":
                  {"workflow_runs": list(runs)}}
        for item in pulls:
            answer[f"{self.BASE}/pulls/{item['number']}/files"] = [AGENT]
        return answer

    def test_it_takes_the_loops_order_and_asks_main_dispatches(self):
        # Fixes first, then opted-in pull requests, then the oldest auto/
        # ones: review_step.handled's order. A fork's is never driven.
        fork = pull(1)
        fork["head"]["repo"]["full_name"] = "someone/redis-simple"
        pulls = [fork, pull(5, "auto/2026-12-14-implement-1", labels=()),
                 pull(6), pull(4, "auto/fix-ci-cb27a00", labels=())]
        rest = FakeRest(self.responses(pulls))
        choice, _ = change_judge.pending(rest, NOW, max_auto=2)
        self.assertEqual(choice["pr"], 4)
        self.assertIn(f"{self.BASE}/actions/workflows/change-eval.yml/runs"
                      "?event=workflow_dispatch&branch=main&per_page=100",
                      rest.paths)
        rest = FakeRest(self.responses(pulls, [run(4, choice["key"])]))
        choice, _ = change_judge.pending(rest, NOW, max_auto=2)
        self.assertEqual(choice["pr"], 6)

    def test_it_asks_github_nothing_while_claude_waits(self):
        rest = FakeRest(error=AssertionError("asked GitHub"))
        choice, why = change_judge.pending(rest, NOW, waits="a usage limit")
        self.assertIsNone(choice)
        self.assertEqual(why, "Claude waits: a usage limit")
        self.assertEqual(rest.paths, [])

    def test_an_answer_github_cannot_give_starts_nothing(self):
        rest = FakeRest(error=RestError("gh api: HTTP 404"))
        choice, why = change_judge.pending(rest, NOW)
        self.assertIsNone(choice)
        self.assertIn("GitHub could not say", why)


if __name__ == "__main__":
    unittest.main()

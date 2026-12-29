#!/usr/bin/env python3
"""Tests of owed.py: what research still has to do is found again, whatever
ended the runs that were to do it.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import datetime
import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(
    __file__))))
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.RESEARCH, loop_paths.REVIEW,
                   loop_paths.PROJECT)
import owed  # noqa: E402

NOW = datetime.datetime(2026, 12, 29, 5, 30, tzinfo=datetime.timezone.utc)


def at(hours):
    """A time that many hours ago, as GitHub and the run log write it."""
    return (NOW - datetime.timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def asked(title, hours=10, conclusion="success", number=1):
    return {"id": number, "display_title": f"Research loop: {title}",
            "created_at": at(hours), "conclusion": conclusion}


def row(hours, outcome="success", agent="auto-research", **fields):
    return {"loop": "research", "time": at(hours), "agent": agent,
            "action": "implement", "outcome": outcome, **fields}


BY_HAND = "The run was canceled by @o."
TIMEOUT = "The job has exceeded the maximum execution time of 4h0m0s"


class FakeRest:
    """GitHub, with these runs of auto-research.yml. Those in `worked` had a
    job, whose annotation says how it was cancelled."""

    def __init__(self, runs, worked):
        self.runs, self.worked, self.paths = runs, worked, []

    def get(self, path):
        self.paths.append(path)
        return {"workflow_runs": self.runs}

    def get_all(self, path, key=None):
        number = int(path.split("/")[-2])
        if path.endswith("/annotations"):
            return [{"message": self.worked[number]},
                    {"message": "The operation was canceled."}]
        assert (path.endswith("/jobs"), key) == (True, "jobs"), path
        # An older job has no steps any more.
        return [{"id": number, "conclusion": "cancelled", "steps": []}
                ] if number in self.worked else []


class RequestsTest(unittest.TestCase):
    def open(self, runs, log=(), worked=None):
        self.rest = FakeRest(runs, worked or {})
        return owed.requests(self.rest, "o/r", list(log), NOW)

    def test_one_that_no_agent_answered_stays_open(self):
        # 2026-12-28: it waited for the quota, then main's CI was red, and
        # the run that had carried it ended without starting another.
        runs = [asked("design pub/sub", 80)]
        lost = [row(70, "quota-wait", agent=None, asked="design:pub/sub"),
                row(15, "none", agent=None, asked="design:pub/sub")]
        self.assertEqual(self.open(runs, lost), ["design:pub/sub"])
        # Only the owner's dispatches ask for something.
        self.assertIn("event=workflow_dispatch&branch=main&actor=o&",
                      self.rest.paths[0])

    def test_an_agents_run_answers_the_requests_before_it(self):
        runs = [asked("design pub/sub", 10)]
        for line in (row(9, phase="pub-sub/1"),
                     row(9, asked="design:pub-sub"),
                     row(9, "rejected", asked="design:Pub Sub"),
                     row(9, action="design", agent="auto-design")):
            self.assertEqual(self.open(runs, [line]), [], line)
        for line in (row(11, phase="pub-sub/1"),
                     row(9, asked=""), row(9, asked="design:cluster"),
                     row(9, "usage-limit", phase="pub-sub/1"),
                     row(9, "unfinished", phase="pub-sub/1"),
                     row(9, phase="pub-sub/1", loop="review")):
            self.assertEqual(self.open(runs, [line]), ["design:pub/sub"],
                             line)

    def test_failures_end_it_after_three_tries(self):
        runs = [asked("design cluster", 10)]
        lost = [row(9, "failure", asked="design:cluster"),
                row(8, "cancelled", asked="design:cluster"),
                row(7, "unverified", asked="design:cluster")]
        self.assertEqual(self.open(runs, lost[:2]), ["design:cluster"])
        self.assertEqual(self.open(runs, lost), [])

    def test_the_other_kinds_are_told_apart(self):
        runs = [asked("started by hand", 5), asked("design a", 6),
                asked("goes on", 4),
                asked("the hourly check", 3),
                asked("design old", 24 * 31),
                {"id": 9, "display_title": "auto-research",
                 "created_at": at(2), "conclusion": "success"}]
        self.assertEqual(self.open(runs), ["design:a", ""])
        self.assertEqual(self.open(runs, [row(1)]), ["design:a"])
        # An improvement answers none of them, also one of the older lines,
        # which name the research loop.
        for loop in ("research", "self-improve"):
            self.assertEqual(self.open(runs, [row(
                1, action="improve", agent="auto-improve", loop=loop)]),
                ["design:a", ""])

    def test_the_self_improve_loops_own_are_its_workflows(self):
        log = [row(1), row(9, action="improve", loop="self-improve")]
        with unittest.mock.patch.object(FakeRest, "get", autospec=True,
                                        side_effect=FakeRest.get) as get:
            found = owed.requests(
                FakeRest([dict(asked("x", 5), display_title=
                               "Self-improve loop: started by hand")], []),
                "o/r", log, NOW, owed.SELF_IMPROVE)
        self.assertIn("/workflows/self-improve.yml/runs?",
                      get.call_args_list[0].args[1])
        self.assertEqual(found, [""])
        # It asks for both tracks, and each answers for itself.
        rest = FakeRest([dict(asked("x", 5), display_title=
                              "Self-improve loop: started by hand")], [])
        log = [row(1, action="improve", loop="self-improve", track="ideas")]
        for track, left in (("fixes", [""]), ("ideas", [])):
            self.assertEqual(owed.requests(rest, "o/r", log, NOW,
                                           owed.SELF_IMPROVE, track), left)

    def test_one_asked_twice_is_one(self):
        runs = [asked("design pub/sub", 5), asked("design Pub sub", 9)]
        self.assertEqual(self.open(runs), ["design:pub/sub"])

    def test_the_owner_withdraws_one_by_cancelling_its_work(self):
        runs = [asked("design a", 9),
                asked("design a", 8, "cancelled", number=7)]
        self.assertEqual(self.open(runs, worked={7: BY_HAND}), [])
        # GitHub cancels a run that waits when a newer one comes.
        self.assertEqual(self.open(runs), ["design:a"])
        self.assertEqual(self.open(runs[1:]), ["design:a"])

    def test_the_owner_may_cancel_the_later_run_that_took_it_up(self):
        # The dispatch waited, and an hourly check started the agent.
        runs = [asked("design a", 9)]
        later = row(5, "cancelled", asked="design:a", run=8)
        self.assertEqual(self.open(runs, [later], {8: BY_HAND}), [])
        # A run that worked on something else, or on an older request.
        for other in (dict(later, asked="design:b"),
                      dict(later, time=at(10))):
            self.assertEqual(self.open(runs, [other], {8: BY_HAND}),
                             ["design:a"])
        # Asked again since, it is owed again.
        self.assertEqual(self.open([*runs, asked("design a", 4)], [later],
                                   {8: BY_HAND}), ["design:a"])

    def test_a_job_that_ran_out_of_time_is_a_try_and_withdraws_nothing(self):
        runs = [asked("design a", 9, "cancelled", number=7)]
        late = [row(5, "cancelled", asked="design:a", run=7),
                row(4, "cancelled", asked="design:a", run=8),
                row(3, "cancelled", asked="design:a", run=9)]
        worked = {7: TIMEOUT, 8: TIMEOUT, 9: TIMEOUT}
        self.assertEqual(self.open(runs, late[:1], worked), ["design:a"])
        self.assertEqual(self.open(runs, late[:2], worked), ["design:a"])
        self.assertEqual(self.open(runs, late, worked), [])


class LogTest(unittest.TestCase):
    def test_what_was_cut_short_goes_first(self):
        for outcome in ("usage-limit", "refused", "unfinished"):
            log = [row(9), row(5, outcome, phase="a-b/2"),
                   row(4, "quota-wait", agent=None),
                   row(3, "usage-limit", loop="review")]
            self.assertEqual(owed.cut_short(log), ["design:a-b"])
        self.assertEqual(owed.cut_short([row(5, "refused")]), [""])
        self.assertEqual(owed.cut_short([row(5, "refused",
                                             action="improve")]), [])
        for log in ([], [row(5, "failure")],
                    [row(5, "refused"), row(4, "success")]):
            self.assertEqual(owed.cut_short(log), [])


if __name__ == "__main__":
    unittest.main()

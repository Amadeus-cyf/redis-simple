#!/usr/bin/env python3
"""Tests of coordinator.py.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import base64
import datetime
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
import unittest.mock

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import coordinator  # noqa: E402
import improve_evals  # noqa: E402

UTC = datetime.timezone.utc
# 2026-12-13 is a Sunday: 01:07 in Tokyo is 16:07 UTC the day before.
SUNDAY_0107 = datetime.datetime(2026, 12, 12, 16, 7, tzinfo=UTC)
SUNDAY_0030 = datetime.datetime(2026, 12, 12, 15, 30, tzinfo=UTC)
MONDAY_1500 = datetime.datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
MAIN = "cb27a00" + "0" * 33


def record(moment, **fields):
    line = {"time": moment.isoformat(), "kind": "event", "mode": "live",
            "outcome": "success"}
    line.update(fields)
    return line


def make_plan(decision, **overrides):
    arguments = {"kind": "event", "mode": "live", "log": [],
                 "now": MONDAY_1500, "main_sha": MAIN, "run_number": 42}
    arguments.update(overrides)
    return coordinator.plan(decision, **arguments)


REVIEW = {"action": "review", "pr": 175, "round": 1,
          "reason": "ready for its first review"}
IMPLEMENT = {"action": "implement", "pr": None,
             "reason": "no auto/ pull request is open"}
IMPROVE = {"action": "improve", "pr": None, "track": "fixes",
           "reason": "1 item of evidence since 2026-11-29 of what the "
                     "automation could do better",
           "evidence": [{"kind": "run", "step": "fix-flake main",
                         "text": "failure", "times": 2,
                         "time": "2026-12-12T10:00:00+00:00",
                         "run": "https://github.com/Amadeus-cyf/"
                                "erukv/actions/runs/1"}],
           "earlier": []}
LEDGER = ("# Ledger\n\n- 2026-12-06 · improve · retries · added a test\n"
          "- 2026-12-07 · #175 · a finding · should-fix\n")


class RunKindTest(unittest.TestCase):
    def test_a_research_turn_stays_due_until_it_is_taken(self):
        def kind(*log):
            kinds = {coordinator.run_kind(MONDAY_1500, event, requested, log,
                                          loop="research")
                     for event, requested in (
                         ("workflow_dispatch", "resume"),
                         ("schedule", "auto"), ("workflow_run", "auto"))}
            self.assertEqual(len(kinds), 1)
            return kinds.pop()

        def turn(**fields):
            return record(SUNDAY_0107, **dict({
                "loop": "research", "kind": "scheduled",
                "agent": "auto-research"}, **fields))
        waits = [turn(outcome="usage-limit"), turn(outcome="refused"),
                 turn(outcome="unfinished"),
                 turn(outcome="quota-wait", agent=None),
                 # plan() held it, as at the day's failure limit.
                 turn(outcome="none", agent=None),
                 turn(outcome="decide-error", agent=None)]
        for line in waits:
            self.assertEqual(kind(turn(time="2026-12-10T00:00:00+00:00"), line),
                             "scheduled", line)
            # A later run took it, or the review loop ran since.
            self.assertEqual(kind(line, turn()), "hourly", line)
            self.assertEqual(kind(line, turn(
                outcome="none", agent=None)), "scheduled", line)
            self.assertEqual(kind(line, record(
                MONDAY_1500, loop="review")), "scheduled", line)
        # Sunday passed without a run that could start it.
        self.assertEqual(kind(), "scheduled")
        # A design or a phase is no turn of the schedule.
        self.assertEqual(kind(turn(asked="design:pub-sub")), "scheduled")
        self.assertEqual(kind(turn(asked="improve")), "hourly")
        # Three failures end it, and Tuesday brings the next one.
        self.assertEqual(kind(*[turn(outcome="failure")] * 2), "scheduled")
        self.assertEqual(kind(*[turn(outcome="failure")] * 3), "hourly")
        self.assertEqual(coordinator.turn_start(MONDAY_1500).isoformat(),
                         "2026-12-13T01:00:00+09:00")
        # The owner's dispatch starts one any time.
        self.assertEqual(coordinator.run_kind(
            MONDAY_1500, "workflow_dispatch", "scheduled", [turn()],
            loop="research"), "scheduled")

    def test_a_fire_on_a_scheduled_day_from_one_is_the_scheduled_run(self):
        self.assertEqual(
            coordinator.run_kind(SUNDAY_0107, "schedule", "auto", []),
            "scheduled")

    def test_a_turn_that_was_taken_is_not_due_before_the_next_day(self):
        taken = [record(SUNDAY_0107 - datetime.timedelta(days=3),
                        kind="scheduled", agent="auto-research")]
        for now, kind in ((SUNDAY_0030, "hourly"),
                          (SUNDAY_0107, "scheduled")):
            self.assertEqual(coordinator.run_kind(
                now, "schedule", "auto", taken), kind)

    def test_the_scheduled_run_happens_once_unless_it_failed(self):
        later = SUNDAY_0107 + datetime.timedelta(hours=1)
        done = [record(SUNDAY_0107, kind="scheduled", outcome="success",
                       agent="auto-research")]
        self.assertEqual(
            coordinator.run_kind(later, "schedule", "auto", done), "hourly")
        for outcome in ("usage-limit", "failure", "skipped"):
            failed = [record(SUNDAY_0107, kind="scheduled", outcome=outcome,
                             agent="auto-research")]
            self.assertEqual(
                coordinator.run_kind(later, "schedule", "auto", failed),
                "scheduled", outcome)

    def test_dry_run_counts_as_the_days_scheduled_run(self):
        later = SUNDAY_0107 + datetime.timedelta(hours=1)
        done = [record(SUNDAY_0107, kind="scheduled", outcome="dry-run",
                       agent="auto-research")]
        self.assertEqual(
            coordinator.run_kind(later, "schedule", "auto", done), "hourly")

    def test_other_events_are_event_runs_and_the_owner_may_ask(self):
        for event in ("workflow_run", "issue_comment", "push",
                      "pull_request_target", "workflow_dispatch"):
            self.assertEqual(
                coordinator.run_kind(SUNDAY_0107, event, "auto", []),
                "event")
        self.assertEqual(
            coordinator.run_kind(MONDAY_1500, "workflow_dispatch",
                                 "scheduled", []), "scheduled")
        self.assertEqual(
            coordinator.run_kind(MONDAY_1500, "workflow_dispatch", "smoke",
                                 []), "smoke")


class HelpersTest(unittest.TestCase):
    def test_step_key(self):
        self.assertEqual(coordinator.step_key("review", 175, "a" * 40, 1),
                         "review #175 aaaaaaaaaaaa r1")
        self.assertEqual(coordinator.step_key("fix-ci", None, MAIN),
                         "fix-ci main cb27a0000000")

    def test_protected_paths(self):
        self.assertEqual(coordinator.protected_paths([
            "server/db/db.cpp", ".github/workflows/ci.yml",
            "scripts/measure/README.md", ".claude/agents/auto-review.md",
            ".github/workflows/auto-research.yml"]),
            [".claude/agents/", ".github/workflows/auto-research.yml",
             "scripts/measure/"])
        self.assertEqual(coordinator.protected_paths(
            ["scripts/measurements.txt", ".github/workflows/auto-research"]),
            [])

    def test_branch_for(self):
        self.assertEqual(coordinator.branch_for(
            "fix-flake", {"fix_branch": "auto/fix-flake-fe61283"}, None,
            MAIN, MONDAY_1500, 7), "auto/fix-flake-fe61283")
        self.assertEqual(coordinator.branch_for(
            "fix-ci", {"failure": {"fix_branch": "auto/fix-ci-ec5b2b2"}},
            None, MAIN, MONDAY_1500, 7), "auto/fix-ci-ec5b2b2")
        self.assertEqual(coordinator.branch_for(
            "fix", {}, "docs-concise-readmes", MAIN, MONDAY_1500, 7),
            "docs-concise-readmes")
        self.assertEqual(coordinator.branch_for(
            "implement", {}, None, MAIN, MONDAY_1500, 7),
            "auto/2026-12-14-implement-7")
        self.assertEqual(coordinator.branch_for(
            "fix-ci", {}, None, MAIN, MONDAY_1500, 7), "auto/fix-ci-cb27a00")
        self.assertEqual(coordinator.branch_for(
            "improve", {"track": "ideas"}, None, MAIN, MONDAY_1500, 7),
            "improve/ideas-2026-12-14-7")

    def test_read_log_skips_damaged_lines(self):
        text = "\n".join([json.dumps(record(MONDAY_1500)), "{not json",
                          json.dumps({"time": "no time"}), "",
                          json.dumps({"kind": "event"}),
                          json.dumps(record(MONDAY_1500, run=2))])
        self.assertEqual([line.get("run") for line in
                          coordinator.read_log(text)], [None, 2])

    def test_read_report_and_ledger_lines(self):
        self.assertEqual(coordinator.read_report(""), {})
        self.assertEqual(coordinator.read_report("[1]"), {})
        self.assertEqual(coordinator.read_report("{bad"), {})
        report = {"ledger": ["a\nb", 3, "", "x" * 600] + ["y"] * 30}
        lines = coordinator.ledger_lines(report)
        self.assertEqual(lines[0], "a b")
        self.assertEqual(len(lines[1]), coordinator.LEDGER_LINE_LENGTH)
        self.assertEqual(len(lines), coordinator.LEDGER_LINES)

    def test_a_long_report_loses_no_page_that_was_read(self):
        pages = coordinator.improve_step.GUIDANCE
        read = [f"2026-12-13 · improve · read · {url} · to 2026-12-{day}"
                for day in (10, 12) for url in pages]
        # A line is cut at its end, so what it leaves for the next turn
        # stands at its start.
        left = ("2026-12-13 · improve · post · https://x/y · "
                "left for next week: ")
        posts = [left + "a rule " * 90] + [
            f"2026-12-13 · improve · post · https://x/{number} · no"
            for number in range(44)]
        models = "2026-12-13 · improve · models · nothing newer"
        # Wherever the agent put them in the report.
        for ledger in (posts + read + [models], [models] + read + posts):
            lines = coordinator.ledger_lines({"ledger": ledger})
            self.assertEqual(len(lines),
                             len(pages) + coordinator.LEDGER_LINES)
            text = coordinator.improve_notes(
                "".join(f"- {line}\n" for line in lines), "ideas")
            for line in read[len(pages):]:
                self.assertEqual(text.count(f"- {line}"), 1)
            self.assertIn(f"- {left}a rule", text)
        self.assertIn(models, text)
        # As the agent's definition has it write them.
        definition = coordinator.agent_definition("auto-improve")
        for line in (coordinator.READ_LINE, coordinator.POST_LINE):
            self.assertIn(f"`<date>{line}<", definition)

    def test_agent_definition_drops_front_matter(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, ".claude", "agents"))
            with open(os.path.join(root, ".claude", "agents", "a.md"), "w",
                      encoding="utf-8") as file:
                file.write("---\nname: a\nmodel: opus\n---\n\nYou are A.\n")
            self.assertEqual(coordinator.agent_definition("a", root),
                             "You are A.")


class PlanTest(unittest.TestCase):
    def test_a_due_review_gets_the_review_agent(self):
        result = make_plan(REVIEW, head="b" * 40, pr_branch="feature")
        self.assertEqual(result["agent"], "auto-review")
        self.assertEqual(result["branch"], "feature")
        self.assertEqual(result["key"], "review #175 bbbbbbbbbbbb r1")
        self.assertEqual(result["label"], "review #175")
        self.assertFalse(result["needs_owner"])

    def test_a_run_on_a_branch_only_plans_unless_it_is_a_smoke_run(self):
        branch = make_plan(REVIEW, ref="my-feature")
        self.assertEqual(branch["mode"], "dry-run")
        self.assertEqual(branch["agent"], "auto-review")
        self.assertFalse(coordinator.runs_agent(branch))
        self.assertTrue(coordinator.runs_agent(make_plan(REVIEW)))
        smoke = make_plan({"action": "none"}, kind="smoke", ref="my-feature")
        self.assertEqual(smoke["mode"], "live")
        self.assertTrue(coordinator.runs_agent(smoke))
        self.assertTrue(coordinator.runs_agent(
            make_plan({"action": "none"}, kind="smoke", mode="dry-run")))
        self.assertFalse(coordinator.runs_agent(
            make_plan(REVIEW, mode="dry-run")))

    def test_a_flaky_test_fix_gets_one_attempt_a_day(self):
        # The review loop takes it on any run, not three times a week.
        step = {"action": "fix-flake", "pr": None,
                "fix_branch": "auto/fix-flake-fe61283",
                "reason": "a test failed and passed on a rerun"}
        self.assertEqual(make_plan(step)["agent"], "auto-fix")
        tried = record(MONDAY_1500, action="fix-flake", agent="auto-fix",
                       outcome="no-progress")
        held = make_plan(step, log=[tried])
        self.assertIsNone(held["agent"])
        self.assertIn("already ran today", held["why"])
        # A run the usage limit stopped spent nothing, one that goes on is
        # the same attempt still, and tomorrow is new.
        for outcome in ("usage-limit", *coordinator.GOES_ON):
            stopped = dict(tried, outcome=outcome)
            self.assertEqual(make_plan(step, log=[stopped],
                                       now=MONDAY_1500 + datetime.timedelta(
                                           hours=1))["agent"], "auto-fix",
                             outcome)
        self.assertEqual(make_plan(step, log=[tried], now=MONDAY_1500 +
                                   datetime.timedelta(days=1))["agent"],
                         "auto-fix")

    def test_a_turn_that_was_never_done_does_not_hold_the_next(self):
        # Both turns start from one commit of main, so they share a key.
        key = coordinator.step_key("implement", None, MAIN)
        log = [record(MONDAY_1500, action="implement", focus="feature",
                      agent="auto-research", key=key, stops=stops,
                      outcome=outcome) for stops, outcome in (
                          (1, "unfinished"), (2, "unfinished"),
                          (3, "no-progress"))]
        plan_ = make_plan(IMPLEMENT, kind="scheduled", log=log)
        self.assertEqual((plan_["key"], plan_["agent"], plan_["focus"]),
                         (key, "auto-research", "performance"))
        # On a pull request the same three hand the step to the owner.
        fix = {"action": "fix", "pr": 175, "reason": "round 1"}
        log = [dict(line, action="fix", pr=175, key="fix #175 " + "b" * 12)
               for line in log]
        self.assertTrue(make_plan(fix, head="b" * 40, log=log)[
            "needs_owner"])

    def test_a_benchmark_run_step_is_started_by_the_coordinator(self):
        step = {"action": "fix", "pr": 179, "dispatch": "benchmark",
                "reason": "the benchmark verdict is unclear: dispatch a full "
                          "run for the head"}
        result = make_plan(step, head="d" * 40, pr_branch="auto/fix-flake")
        self.assertIsNone(result["agent"])
        self.assertEqual(result["dispatch"], 179)
        self.assertEqual(result["label"], "benchmark #179")
        self.assertFalse(coordinator.runs_agent(result))
        # It counts toward the step's tries like an agent's.
        log = [record(MONDAY_1500, key=result["key"], outcome="failure")
               for _ in range(3)]
        held = make_plan(step, head="d" * 40, log=log)
        self.assertNotIn("dispatch", held)
        self.assertTrue(held["needs_owner"])
        for dispatched, expected in (("success", "dispatched"),
                                     ("failure", "failure"),
                                     (None, "failure")):
            self.assertEqual(coordinator.classify(
                result, "skipped", False, None, dispatched=dispatched),
                expected)
        dry = make_plan(step, mode="dry-run")
        self.assertEqual(coordinator.classify(dry, "skipped", False, None,
                                              dispatched="skipped"),
                         "dry-run")

    def test_a_head_gets_at_most_two_dispatched_benchmark_runs(self):
        step = {"action": "fix", "pr": 179, "dispatch": "benchmark",
                "reason": "the benchmark verdict is incomplete: dispatch a "
                          "full run for the head"}
        key = make_plan(step, head="d" * 40)["key"]
        earlier = MONDAY_1500 - datetime.timedelta(hours=3)
        once = [record(earlier, key=key, outcome="dispatched")]
        self.assertEqual(make_plan(step, head="d" * 40, log=once)["dispatch"],
                         179)
        twice = once + [record(earlier, key=key, outcome="dispatched")]
        held = make_plan(step, head="d" * 40, log=twice)
        self.assertNotIn("dispatch", held)
        self.assertTrue(held["needs_owner"])
        self.assertIn("inconclusive", held["why"])
        # A new head is a new step, with its own runs.
        self.assertEqual(make_plan(step, head="e" * 40, log=twice)["dispatch"],
                         179)

    AGAIN = {"action": "fix", "pr": 179, "dispatch": "benchmark",
             "no_slowdown": True, "reason": "the benchmark verdict is "
             "regression, and the fix agent found no slowdown in the change"}

    def test_a_head_without_a_slowdown_is_measured_once_more(self):
        first = dict(self.AGAIN)
        del first["no_slowdown"]
        head = "d" * 40
        earlier = MONDAY_1500 - datetime.timedelta(hours=3)
        # Neither the runs that came before nor the agents' tries count.
        log = [record(earlier, key=make_plan(first, head=head)["key"],
                      pr=179, head=head, outcome="dispatched")] * 2 + [
               record(earlier, key=coordinator.step_key("fix", 179, head),
                      pr=179, head=head, agent="auto-fix",
                      outcome="no-progress")] * 3
        again = make_plan(self.AGAIN, head=head, log=log)
        self.assertEqual((again["dispatch"], again["agent"]), (179, None))
        # Still no better: the owner's, who is told, and the others go on.
        log += [record(earlier, key=again["key"], pr=179, head=head,
                       outcome="dispatched")]
        held = make_plan(self.AGAIN, head=head, log=log)
        self.assertNotIn("dispatch", held)
        self.assertTrue(held["needs_owner"])
        self.assertIn("no better after one more full benchmark run",
                      held["why"])
        self.assertTrue(coordinator.first_notice(held, log))
        log += [coordinator.log_line(held, "none", run={"run": 1}, report={},
                                     after=None)]
        self.assertEqual(coordinator.held_prs(log), [f"179@{head[:12]}"])
        # The owner's label starts another run, and a new head has its own.
        self.assertEqual(make_plan(self.AGAIN, head=head, log=log,
                                   retry=179)["dispatch"], 179)
        self.assertEqual(make_plan(self.AGAIN, head="e" * 40, log=log)[
            "dispatch"], 179)

    def test_a_failed_smoke_run_does_not_hold_the_days_agents(self):
        earlier = MONDAY_1500 - datetime.timedelta(hours=3)
        log = [record(earlier, kind="smoke", agent="smoke",
                      key="smoke", outcome="failure"),
               record(earlier, key="a", outcome="no-progress"),
               record(earlier, key="b", outcome="no-progress")]
        self.assertEqual(make_plan(REVIEW, log=log)["agent"], "auto-review")

    def test_off_holds_everything(self):
        result = make_plan(REVIEW, mode="off")
        self.assertIsNone(result["agent"])
        self.assertIn("off", result["why"])

    def test_smoke_runs_whatever_is_due(self):
        result = make_plan({"action": "none"}, kind="smoke")
        self.assertEqual(result["agent"], "smoke")
        self.assertEqual(result["branch"], "auto/smoke-42")

    def test_a_failed_decision_and_none_start_nothing(self):
        failed = make_plan({"action": "none", "reason": "error: boom"},
                           failed=True)
        self.assertIsNone(failed["agent"])
        self.assertTrue(failed["why"].startswith("next_step.py"))
        idle = make_plan({"action": "none", "reason": "CI is pending"})
        self.assertIsNone(idle["agent"])
        self.assertIn("CI is pending", idle["why"])

    def test_new_pull_requests_wait_for_a_scheduled_run(self):
        for kind in ("hourly", "event"):
            held = make_plan(IMPLEMENT, kind=kind)
            self.assertIsNone(held["agent"], kind)
            self.assertIn("scheduled run", held["why"])
        due = make_plan(IMPLEMENT, kind="scheduled")
        self.assertEqual(due["agent"], "auto-research")
        self.assertEqual(due["branch"], "auto/2026-12-14-implement-42")

    def test_an_auto_pull_request_that_changes_oversight_goes_to_the_owner(
            self):
        result = make_plan(REVIEW, protected=["scripts/measure/"])
        self.assertIsNone(result["agent"])
        self.assertTrue(result["needs_owner"])
        self.assertIn("scripts/measure/", result["why"])

    def test_three_tries_that_left_a_step_where_it_was_go_to_the_owner(
            self):
        key = coordinator.step_key("review", 175, "b" * 40, 1)
        earlier = MONDAY_1500 - datetime.timedelta(days=2)
        log = [record(earlier, key=key, outcome="no-progress"),
               record(earlier, key=key, outcome="failure")]
        self.assertEqual(make_plan(REVIEW, head="b" * 40, log=log)["agent"],
                         "auto-review")
        log.append(record(earlier, key=key, outcome="cancelled"))
        held = make_plan(REVIEW, head="b" * 40, log=log)
        self.assertIsNone(held["agent"])
        self.assertTrue(held["needs_owner"])
        # A new head is a new step.
        self.assertEqual(make_plan(REVIEW, head="c" * 40, log=log)["agent"],
                         "auto-review")

    def test_the_owners_retry_counts_a_held_steps_tries_again(self):
        key = coordinator.step_key("review", 175, "b" * 40, 1)
        earlier = MONDAY_1500 - datetime.timedelta(days=2)
        log = [record(earlier, key=key, outcome="no-progress")
               for _ in range(3)]
        self.assertIsNone(make_plan(REVIEW, head="b" * 40, log=log)["agent"])
        # The run the owner started with the retry, and runs after it.
        retried = make_plan(REVIEW, head="b" * 40, log=log, retry=175)
        self.assertEqual(retried["agent"], "auto-review")
        self.assertEqual(retried["retry"], 175)
        log.append(record(earlier, key=key, pr=175, retry=175,
                          outcome="failure"))
        log.append(record(earlier, key=key, outcome="failure"))
        self.assertEqual(make_plan(REVIEW, head="b" * 40, log=log)["agent"],
                         "auto-review")
        log.append(record(earlier, key=key, outcome="failure"))
        self.assertTrue(make_plan(REVIEW, head="b" * 40,
                                  log=log)["needs_owner"])
        # A retry of another pull request changes nothing here.
        self.assertIsNone(make_plan(REVIEW, head="b" * 40, log=log,
                                    retry=179)["agent"])

    def test_three_failures_today_stop_agents_until_tomorrow(self):
        earlier = MONDAY_1500 - datetime.timedelta(hours=3)
        log = [record(earlier, key=f"fix #{n} x", outcome="failure")
               for n in range(3)]
        held = make_plan(REVIEW, log=log)
        self.assertIsNone(held["agent"])
        self.assertIn("tomorrow", held["why"])
        tomorrow = MONDAY_1500 + datetime.timedelta(days=1)
        self.assertEqual(make_plan(REVIEW, log=log, now=tomorrow)["agent"],
                         "auto-review")

    def test_a_usage_limit_holds_agents_for_thirty_minutes(self):
        log = [record(MONDAY_1500 - datetime.timedelta(minutes=10),
                      outcome="usage-limit", agent="auto-review")]
        held = make_plan(REVIEW, log=log)
        self.assertIsNone(held["agent"])
        self.assertIn("15:20", held["why"])
        later = MONDAY_1500 + datetime.timedelta(minutes=21)
        self.assertEqual(make_plan(REVIEW, log=log, now=later)["agent"],
                         "auto-review")

    def test_both_slots_wait_until_reset_and_preserve_the_scheduled_turn(self):
        reset = SUNDAY_0107 + datetime.timedelta(hours=6)
        limited = record(SUNDAY_0107, outcome="usage-limit", agent="auto-implement",
                         usage_reset=int(reset.timestamp()), slot=2)
        fallback = record(SUNDAY_0107, outcome="usage-limit", agent="auto-review")
        log = [limited, fallback]
        now = reset - datetime.timedelta(seconds=1)
        for action in (REVIEW, IMPLEMENT):
            held = make_plan(action, log=log, kind="scheduled", now=now)
            self.assertIsNone(held["agent"])
            outcome = coordinator.classify(held, "skipped", False, None)
            self.assertEqual(outcome, "quota-wait")
            log.append(dict(held, outcome=outcome))
            self.assertTrue(coordinator.scheduled_due(reset, log))
            self.assertTrue(make_plan(action, log=log, kind="scheduled", now=reset)["agent"])
        step = dict(action="fix", pr=179, dispatch="benchmark", reason="retry")
        self.assertEqual(make_plan(step, log=log, now=now)["dispatch"], 179)

    def test_the_weeks_quota_ahead_of_an_even_pace_holds_agents(self):
        # The week's window opened 12 hours ago, so the pace allows
        # 20% + 80% x 12/168 = 25.7% of the quota by now.
        opened = MONDAY_1500 - datetime.timedelta(hours=12)
        reset = int((opened + datetime.timedelta(days=7)).timestamp())
        read = []

        def weekly(used):
            def reading():
                read.append(used)
                return used, reset
            return reading

        planned = make_plan(REVIEW, weekly=weekly(0.25))
        self.assertEqual(planned["agent"], "auto-review")
        self.assertEqual(planned["weekly"], {"used": 0.25, "reset": reset})
        self.assertNotIn("quota_wait", planned)
        held = make_plan(REVIEW, weekly=weekly(0.3))
        self.assertIsNone(held["agent"])
        self.assertTrue(held["quota_wait"])
        self.assertEqual(held["weekly"], {"used": 0.3, "reset": reset})
        # 30% is the pace 21 hours in: 15:00 UTC, midnight in Tokyo.
        self.assertEqual(
            held["why"], "weekly quota pace: 30% of the week's quota is "
            "used, ahead of an even pace: agents resume from 2026-12-15 "
            "00:00 (Asia/Tokyo)")
        self.assertEqual(coordinator.classify(held, "skipped", False, None),
                         "quota-wait")
        later = opened + datetime.timedelta(hours=21)
        self.assertEqual(make_plan(REVIEW, weekly=weekly(0.3),
                                   now=later)["agent"], "auto-review")
        # A used-up week waits for its reset, and no longer after it.
        spent = make_plan(REVIEW, weekly=weekly(1))
        self.assertIn("resume from 2026-12-21 03:00", spent["why"])
        after = opened + datetime.timedelta(days=7)
        self.assertEqual(make_plan(REVIEW, weekly=weekly(1),
                                   now=after)["agent"], "auto-review")
        # The owner's release of a pull request is the owner's call.
        self.assertEqual(make_plan(REVIEW, weekly=weekly(0.9),
                                   retry=175)["agent"], "auto-review")
        self.assertIsNone(make_plan(REVIEW, weekly=weekly(0.9),
                                    retry=176)["agent"])
        # Without a reading nothing waits.
        self.assertEqual(make_plan(REVIEW, weekly=lambda: None)["agent"],
                         "auto-review")
        self.assertNotIn("weekly", make_plan(REVIEW, weekly=lambda: None))

    def test_the_weeks_quota_is_read_only_before_an_agent_starts(self):
        def weekly():
            raise AssertionError("no agent would start")

        # Nothing due, a step that waits for a scheduled run, a full
        # benchmark run (the coordinator starts it, with no agent), a smoke
        # run, and a day at its cap.
        self.assertIsNone(make_plan({"action": "none", "reason": "waiting"},
                                    weekly=weekly)["agent"])
        self.assertIsNone(make_plan(IMPLEMENT, weekly=weekly)["agent"])
        step = dict(action="fix", pr=179, dispatch="benchmark", reason="r")
        self.assertEqual(make_plan(step, weekly=weekly)["dispatch"], 179)
        self.assertEqual(make_plan(REVIEW, kind="smoke",
                                   weekly=weekly)["agent"], "smoke")
        earlier = MONDAY_1500 - datetime.timedelta(hours=2)
        log = [record(earlier, agent="auto-review", pr=REVIEW["pr"],
                      key=f"k{n}")
               for n in range(coordinator.DAILY_AGENT_CAP)]
        self.assertIn("cap", make_plan(REVIEW, log=log, weekly=weekly)["why"])

    def test_a_held_scheduled_run_keeps_its_turn(self):
        opened = SUNDAY_0107 - datetime.timedelta(hours=1)
        reset = int((opened + datetime.timedelta(days=7)).timestamp())
        held = make_plan(IMPLEMENT, kind="scheduled", now=SUNDAY_0107,
                         weekly=lambda: (0.5, reset))
        self.assertIsNone(held["agent"])
        self.assertNotIn("focus", held)
        outcome = coordinator.classify(held, "skipped", False, None)
        self.assertEqual(outcome, "quota-wait")
        log = [dict(held, outcome=outcome)]
        later = SUNDAY_0107 + datetime.timedelta(hours=1)
        self.assertTrue(coordinator.scheduled_due(later, log))

    def test_a_pull_request_gets_so_many_agents_a_day(self):
        cap = coordinator.DAILY_AGENT_CAP
        earlier = MONDAY_1500 - datetime.timedelta(hours=2)
        pr = REVIEW["pr"]
        # Other pull requests, main, a scheduled or a smoke run, a usage
        # limit, and yesterday count for nothing.
        log = [record(earlier, agent="auto-review", pr=pr, key=f"k{n}")
               for n in range(cap - 1)]
        log += [record(earlier, agent="auto-fix", pr=other, key=f"o{n}")
                for other in (pr + 1, None) for n in range(cap)]
        log += [record(earlier, agent="auto-review", pr=pr, **fields)
                for fields in ({"kind": "scheduled"}, {"kind": "smoke"},
                               {"time": (MONDAY_1500 - datetime.timedelta(
                                   days=1)).isoformat()},
                               {"outcome": "usage-limit",
                                "time": (earlier - datetime.timedelta(
                                    hours=1)).isoformat()})]
        self.assertEqual(make_plan(REVIEW, log=log)["agent"], "auto-review")
        log.append(record(earlier, agent="auto-fix", pr=pr))
        held = make_plan(REVIEW, log=log)
        self.assertIsNone(held["agent"])
        self.assertIn(f"{cap} agents worked on #{pr} today (the cap is "
                      f"{cap})", held["why"])
        self.assertFalse(held["needs_owner"])
        self.assertEqual(
            make_plan(REVIEW, log=log, kind="scheduled")["agent"],
            "auto-review")
        tomorrow = MONDAY_1500 + datetime.timedelta(hours=10)
        self.assertEqual(make_plan(REVIEW, log=log, now=tomorrow)["agent"],
                         "auto-review")
        # A step on main has a cap of its own.
        held = make_plan({"action": "fix-ci", "pr": None, "reason": "r"},
                         log=log)
        self.assertIsNone(held["agent"])
        self.assertIn("worked on main today", held["why"])

    def test_no_total_caps_the_day(self):
        earlier = MONDAY_1500 - datetime.timedelta(hours=2)
        log = [record(earlier, agent="auto-review", pr=200 + n, key=f"k{n}")
               for n in range(40)]
        self.assertEqual(make_plan(REVIEW, log=log)["agent"], "auto-review")


class IsolationTest(unittest.TestCase):
    def test_own_log_keeps_the_same_mode_and_branch(self):
        log = [record(MONDAY_1500, mode="live", run=1),
               record(MONDAY_1500, mode="dry-run", run=2),
               record(MONDAY_1500, mode="live", ref="feature", run=3),
               record(MONDAY_1500, mode="live", ref="main", run=4)]
        self.assertEqual([r["run"] for r in
                          coordinator.own_log(log, "live", "main")], [1, 4])
        self.assertEqual([r["run"] for r in
                          coordinator.own_log(log, "dry-run", "main")], [2])

    def test_a_dry_run_does_not_use_up_the_live_runs(self):
        earlier = MONDAY_1500 - datetime.timedelta(hours=2)
        dry = [record(earlier, mode="dry-run", agent="auto-review",
                      key=f"k{n}") for n in range(12)]
        live = coordinator.own_log(dry, "live", "main")
        self.assertEqual(make_plan(REVIEW, log=live)["agent"], "auto-review")
        # Nor the day's scheduled run.
        done = [record(SUNDAY_0107, kind="scheduled", mode="dry-run",
                       outcome="dry-run")]
        later = SUNDAY_0107 + datetime.timedelta(hours=1)
        self.assertEqual(coordinator.run_kind(
            later, "schedule", "auto",
            coordinator.own_log(done, "live", "main")), "scheduled")

    def test_held_pull_requests_are_skipped_at_their_head(self):
        log = [record(MONDAY_1500, pr=179, head="d" * 40, needs_owner=True),
               record(MONDAY_1500, pr=181, head="e" * 40),
               record(MONDAY_1500, pr=182, needs_owner=True)]
        self.assertEqual(coordinator.held_prs(log),
                         ["179@dddddddddddd", "182"])
        # The owner's retry releases a pull request until it is held again.
        log.append(record(MONDAY_1500, pr=181, retry=179))
        self.assertEqual(coordinator.held_prs(log), ["182"])
        log.append(record(MONDAY_1500, pr=179, head="d" * 40,
                          needs_owner=True))
        self.assertEqual(coordinator.held_prs(log),
                         ["179@dddddddddddd", "182"])

    def test_the_retry_input_is_a_pull_request_number(self):
        self.assertEqual(coordinator.pull_number(" #179 "), 179)
        self.assertEqual(coordinator.pull_number("179"), 179)
        for text in ("", "0", "abc", "179; rm", "-3"):
            self.assertIsNone(coordinator.pull_number(text))

    def test_next_decision_passes_the_skips(self):
        captured = []

        def run_script(name, *arguments, **_):
            captured.append((name, arguments))
            return unittest.mock.Mock(stdout='{"action": "none"}',
                                      stderr="", returncode=0)
        with unittest.mock.patch.object(coordinator, "run_script",
                                        run_script):
            coordinator.next_decision(skip=["179@dddd", "182"])
            coordinator.next_decision(pr=175)
            steps, failed = coordinator.next_decisions(skip=["182"])
            coordinator.next_decisions(count=coordinator.ALL_STEPS)
        self.assertEqual(captured, [
            ("next_step.py", ("--skip", "179@dddd", "--skip", "182",
                              "--max-auto", "2")),
            ("next_step.py", ("--max-auto", "2", "--pr", "175")),
            ("next_step.py", ("--skip", "182", "--max-auto", "2",
                              "--alternatives", "4")),
            ("next_step.py", ("--max-auto", "2", "--alternatives", "100"))])
        # A single decision (next_step.py's error output) reads as a list.
        self.assertEqual((steps, failed), ([{"action": "none"}], False))


class ClassifyTest(unittest.TestCase):
    def setUp(self):
        self.plan = make_plan(REVIEW, head="b" * 40)

    def test_outcomes(self):
        key = self.plan["key"]
        cases = [("success", False, "fix #175 x", "success"),
                 ("success", False, key, "no-progress"),
                 ("success", False, None, "unverified"),
                 ("failure", False, None, "failure"),
                 ("failure", False, key, "failure"),
                 ("failure", True, None, "usage-limit"),
                 ("failure", True, "fix #175 x", "usage-limit"),
                 ("cancelled", False, None, "cancelled"),
                 ("cancelled", False, key, "cancelled"),
                 ("cancelled", True, None, "usage-limit"),
                 ("skipped", False, None, "skipped"),
                 ("", False, None, "skipped")]
        for result, limited, after, expected in cases:
            self.assertEqual(
                coordinator.classify(self.plan, result, limited, after),
                expected, (result, limited, after))

    def test_a_usage_limit_leaves_the_agents_job_green(self):
        # automation.yml fails the job for any other reason; the job that
        # posts a review is skipped then.
        for result in ("success", "skipped"):
            self.assertEqual(coordinator.classify(
                self.plan, result, True, self.plan["key"]), "usage-limit")

    def test_a_refused_token_or_push_is_no_failed_attempt(self):
        key = self.plan["key"]
        # Also when part of its work had moved the step on.
        for result, after in (("success", key), ("failure", None),
                              ("success", "fix #175 x")):
            self.assertEqual(coordinator.classify(
                self.plan, result, False, after, refused=True), "refused")
        self.assertNotIn("refused", coordinator.FAILED)
        self.assertNotIn("refused", coordinator.STREAK_OUTCOMES)
        self.assertEqual(coordinator.classify(
            self.plan, "failure", True, key, refused=True), "usage-limit")
        # The new pull request is the review loop's: no second one.
        self.assertEqual(coordinator.classify(
            self.plan, "success", False, "opened #300", refused=True),
            "success")
        # A second one in a row on the same commit counts.
        again = dict(self.plan, refused_before=True)
        self.assertEqual(coordinator.classify(
            again, "success", False, key, refused=True), "no-progress")
        self.assertEqual(coordinator.classify(
            again, "success", False, key, refused=True, saved=True),
            "no-progress")

    def test_saved_work_leaves_the_step_unfinished_a_few_times(self):
        key = self.plan["key"]
        for stops, expected in ((0, "unfinished"), (1, "unfinished"),
                                (2, "no-progress"), (3, "no-progress")):
            plan_ = dict(self.plan, stops=stops)
            self.assertEqual(coordinator.classify(
                plan_, "success", False, key, saved=True), expected, stops)
            for result, after, other in (
                    ("success", "fix #175 x", "success"),
                    ("success", None, "unverified"),
                    ("failure", key, "failure"),
                    ("cancelled", key, "cancelled")):
                self.assertEqual(coordinator.classify(
                    plan_, result, False, after, saved=True), other)
        self.assertFalse({"unfinished"} & (
            coordinator.FAILED | coordinator.STREAK_OUTCOMES |
            coordinator.TURN_TAKEN))

    def test_only_the_same_step_was_refused_before(self):
        def line(outcome, **fields):
            return record(MONDAY_1500, **dict({
                "outcome": outcome, "key": self.plan["key"], "pr": 175,
                "agent": "auto-review"}, **fields))
        first = line("refused", refused=True)
        for log, expected in (
                ([], False), ([first], True),
                ([first, line("success")], False),
                # Each one after the first counts, not every other one.
                ([first, line("no-progress", refused=True)], True),
                ([first, line("no-progress")], False),
                # The next commit's step, and a run that only waited.
                ([dict(first, key="review #175 other")], False),
                ([first, line("quota-wait", agent=None)], True)):
            self.assertIs(coordinator.refused_before(self.plan, log),
                          expected, log)
        # Work without a pull request starts from main, which moves on.
        new = dict(self.plan, pr=None, action="implement",
                   agent="auto-research", key="implement main bbb",
                   focus="performance")
        before = line("refused", refused=True, pr=None, action="implement",
                      agent="auto-research", key="implement main aaa",
                      focus="performance")
        for change, expected in (
                ({}, True), ({"outcome": "no-progress"}, True),
                ({"refused": None}, False), ({"action": "upgrade"}, False),
                ({"focus": "feature"}, False), ({"phase": "x/1"}, False),
                # Its work was done, so the next idea is not the same work.
                ({"outcome": "success"}, False),
                ({"outcome": "rejected"}, False)):
            self.assertIs(coordinator.refused_before(
                new, [dict(before, **change)]), expected, change)
        # Nor is the repair of another commit.
        repair = dict(new, action="fix-ci", agent="auto-fix", focus=None,
                      branch="auto/fix-ci-bbb")
        for branch, expected in (("auto/fix-ci-bbb", True),
                                 ("auto/fix-ci-aaa", False)):
            self.assertIs(coordinator.refused_before(repair, [dict(
                before, action="fix-ci", agent="auto-fix", focus=None,
                branch=branch)]), expected, branch)
        # The owner's release starts that count again too.
        self.assertFalse(coordinator.refused_before(
            dict(self.plan, retry=175), [first]))
        self.assertFalse(coordinator.refused_before(self.plan, [
            first, line("quota-wait", agent=None, retry=175)]))
        # It leaves the label on after a refusal: that is one release still.
        released = line("refused", refused=True, retry=175)
        again = dict(self.plan, retry=175)
        for plan_, log, expected in (
                (self.plan, [released], True), (again, [released], True),
                # Also when the next run with the label only waited, which
                # takes it off.
                (self.plan, [released, line("quota-wait", agent=None,
                                            retry=175)], True),
                # Or another pull request had an agent beside it, or this
                # one a run without an agent.
                (again, [released, line("success", pr=179, key="fix #179"),
                         line("none", agent=None)], True),
                # A new release, once an agent ran without the label.
                (again, [released, line("no-progress", refused=True)],
                 False),
                (again, [released, line("no-progress", refused=True,
                                        retry=175)], False)):
            self.assertIs(coordinator.refused_before(plan_, log), expected,
                          log)

    def test_a_failed_job_whose_step_moved_on_made_progress(self):
        # The agent did its step, then ended without its structured report
        # (the job fails) or ran out of time: GitHub shows the progress.
        for result in ("failure", "cancelled"):
            self.assertEqual(coordinator.classify(
                self.plan, result, False, "fix #175 x"), "success", result)
            # Not when Claude never started: something else moved it.
            self.assertEqual(coordinator.classify(
                self.plan, result, False, "fix #175 x", ran=False), result)
        smoke = make_plan({"action": "none"}, kind="smoke")
        self.assertEqual(coordinator.classify(smoke, "failure", False,
                                              "other"), "failure")

    def test_an_agent_claude_never_started_is_skipped(self):
        self.assertEqual(coordinator.classify(self.plan, "success", False,
                                              "fix #175 x", ran=False),
                         "skipped")

    def test_a_smoke_run_passes_only_on_a_report_of_every_check(self):
        smoke = make_plan({"action": "none"}, kind="smoke")
        for report, expected in (({"done": True}, "success"),
                                 ({"done": False}, "failure"), ({}, "failure"),
                                 (None, "failure")):
            self.assertEqual(coordinator.classify(
                smoke, "success", False, None, report=report), expected)
        self.assertEqual(coordinator.classify(
            smoke, "success", False, None, ran=False, report={"done": True}),
            "skipped")

    def test_runs_without_an_agent(self):
        none = make_plan({"action": "none", "reason": "waiting"})
        self.assertEqual(coordinator.classify(none, "skipped", False, None),
                         "none")
        failed = make_plan({"action": "none", "reason": "error: x"},
                           failed=True)
        self.assertEqual(coordinator.classify(failed, "", False, None),
                         "decide-error")
        dry = make_plan(REVIEW, mode="dry-run")
        self.assertEqual(coordinator.classify(dry, "skipped", False, None),
                         "dry-run")
        smoke = make_plan({"action": "none"}, kind="smoke", mode="dry-run")
        self.assertEqual(coordinator.classify(smoke, "success", False,
                                              smoke["key"],
                                              report={"done": True}),
                         "success")


class ChainAndNoticeTest(unittest.TestCase):
    def test_chain_only_after_progress_to_a_step_an_event_run_takes(self):
        plan_ = make_plan(REVIEW)
        self.assertTrue(coordinator.should_chain(
            plan_, "success", {"action": "fix", "pr": 175}))
        self.assertFalse(coordinator.should_chain(
            plan_, "success", {"action": "none"}))
        self.assertFalse(coordinator.should_chain(
            plan_, "success", {"action": "implement"}))
        self.assertFalse(coordinator.should_chain(
            plan_, "no-progress", {"action": "fix"}))
        self.assertFalse(coordinator.should_chain(plan_, "success", None))
        dry = make_plan(REVIEW, mode="dry-run")
        self.assertFalse(coordinator.should_chain(
            dry, "success", {"action": "fix"}))

    def test_a_run_whose_work_waits_starts_the_next_at_once(self):
        for loop in ("review", "research"):
            plan_ = dict(make_plan(REVIEW), loop=loop)
            for outcome in ("refused", "unfinished"):
                self.assertTrue(coordinator.should_chain(
                    plan_, outcome, None))
                self.assertFalse(coordinator.should_chain(
                    dict(plan_, mode="dry-run"), outcome, None))

    def test_when_the_loop_is_started_again(self):
        plan_ = make_plan(REVIEW)
        reset = MONDAY_1500 + datetime.timedelta(hours=3)
        self.assertIsNone(coordinator.wake_at(plan_, "success"))
        self.assertEqual(coordinator.wake_at(plan_, "usage-limit", reset),
                         int(reset.timestamp()))
        # Claude did not say when.
        self.assertEqual(
            coordinator.wake_at(plan_, "usage-limit"), int((
                MONDAY_1500 + coordinator.model_quota.FALLBACK).timestamp()))
        waits = dict(plan_, quota_back=1798199400)
        self.assertEqual(coordinator.wake_at(waits, "quota-wait"),
                         1798199400)
        for other in ({"mode": "dry-run"}, {"kind": "smoke"}):
            for outcome in ("usage-limit", "failure"):
                self.assertIsNone(coordinator.wake_at(
                    dict(waits, **other), outcome, reset))

    def test_a_failed_step_is_tried_again_by_itself(self):
        now, soon, later = int(MONDAY_1500.timestamp()), 600, 3600
        for outcome, tried, wait in (
                ("failure", 0, soon), ("cancelled", 0, soon),
                ("no-progress", 0, soon), ("unverified", 0, soon),
                ("failure", 1, later), ("decide-error", 0, later)):
            plan_ = make_plan(REVIEW, log=[record(
                MONDAY_1500, key=make_plan(REVIEW)["key"], pr=175,
                agent="auto-review", outcome="failure")] * tried)
            self.assertEqual(plan_.get("tried", 0), tried)
            self.assertEqual(coordinator.wake_at(
                plan_, outcome, now=MONDAY_1500), now + wait, outcome)

    def test_a_notice_that_did_not_arrive_is_sent_again(self):
        key = coordinator.step_key("fix", 179, "d" * 40)
        hold = record(MONDAY_1500, key=key, pr=179, head="d" * 40,
                      action="fix", why="3 agents left this step",
                      needs_owner=True, notice_key=key, notice_pr=179)
        self.assertEqual(coordinator.unsent_notice([hold]),
                         {"pr": 179, "key": key, "action": "fix",
                          "why": "3 agents left this step"})
        held = dict(make_plan({"action": "fix", "pr": 179}, head="d" * 40),
                    needs_owner=True)
        self.assertTrue(coordinator.first_notice(held, [hold]))
        # A later run delivered it.
        sent = record(MONDAY_1500, pr=181, notice_key=key, notice_pr=179,
                      notice_sent=True)
        self.assertIsNone(coordinator.unsent_notice([hold, sent]))
        self.assertFalse(coordinator.first_notice(held, [hold, sent]))
        # Delivered on the hold's own run.
        self.assertIsNone(coordinator.unsent_notice(
            [dict(hold, notice_sent=True)]))
        # Released by the owner's retry, it needs no notice.
        self.assertIsNone(coordinator.unsent_notice(
            [hold, record(MONDAY_1500, pr=184, retry=179)]))
        # A hold from before delivery was logged is never sent again.
        legacy = {k: v for k, v in hold.items()
                  if not k.startswith("notice_")}
        self.assertIsNone(coordinator.unsent_notice([legacy]))
        self.assertFalse(coordinator.first_notice(held, [legacy]))

    def test_the_summary_names_a_release_and_a_notice(self):
        plan_ = dict(make_plan(REVIEW, retry=179), notice_pending={
            "pr": 179, "key": "fix #179 ddd", "action": "fix", "why": "x"})
        text = coordinator.summary_markdown(plan_)
        self.assertIn("| Step | `review` on #175 |", text)
        self.assertIn("#179's hold (retry)", text)
        self.assertIn("| Owner notice | on #179, for `fix #179 ddd` |", text)

    def test_the_owner_is_told_once_per_held_step(self):
        held = make_plan(REVIEW, protected=["scripts/measure/"])
        self.assertTrue(coordinator.first_notice(held, []))
        log = [record(MONDAY_1500, key=held["key"], needs_owner=True)]
        self.assertFalse(coordinator.first_notice(held, log))
        self.assertFalse(coordinator.first_notice(make_plan(REVIEW), []))
        text = coordinator.notice(held, "https://run")
        self.assertIn(coordinator.NOTIFY_TAG, text)
        self.assertIn("`auto-research-retry`", text)
        # Held again after the owner's retry, the owner is told again.
        again = make_plan(REVIEW, protected=["scripts/measure/"], retry=175)
        self.assertTrue(coordinator.first_notice(again, log))
        log.append(record(MONDAY_1500, pr=175, retry=175))
        self.assertTrue(coordinator.first_notice(held, log))


class BriefTest(unittest.TestCase):
    def test_a_review_brief(self):
        plan_ = make_plan(REVIEW, head="b" * 40, pr_branch="feature")
        text = coordinator.brief(plan_, REVIEW, "You are the review agent.",
                                 notes="secret notes", run_url="https://run")
        self.assertTrue(text.startswith("You are the review agent."))
        self.assertIn("https://run", text)
        self.assertIn("Push nothing", text)
        self.assertNotIn("Push only to", text)
        self.assertIn('"action": "review"', text)
        self.assertIn(coordinator.REVIEW_MARKER, text)
        for line in coordinator.ATTRIBUTION:
            self.assertNotIn(line, text)
        self.assertNotIn(coordinator.PR_FOOTER, text)
        self.assertNotIn("secret notes", text)
        self.assertIn("2026-12-14 15:00", text)
        # The review agent never commits: no word on how a push goes out.
        self.assertNotIn("git push", text)

    def test_an_implementation_brief_has_the_notes(self):
        plan_ = make_plan(IMPLEMENT, kind="scheduled")
        notes = coordinator.notes_section("# Ledger\n\n- line 1\n- line 2\n",
                                          "- idea X: slower by 3%\n")
        text = coordinator.brief(plan_, IMPLEMENT, "You implement.",
                                 notes=notes)
        for line in coordinator.ATTRIBUTION:
            self.assertIn(line, text)
        self.assertIn(coordinator.PR_FOOTER, text)
        self.assertIn("idea X", text)
        self.assertIn("- line 2", text)
        self.assertNotIn(coordinator.REVIEW_MARKER, text)
        self.assertIn("auto/2026-12-14-implement-42", text)
        # A plain push is the agent's way to commit: it starts CI.
        self.assertIn("`git push` goes out with the Claude GitHub App's "
                      "token", text)

    def test_a_smoke_brief_changes_nothing(self):
        plan_ = make_plan({"action": "none"}, kind="smoke")
        text = coordinator.brief(plan_, {}, "")
        self.assertIn("Change nothing", text)
        self.assertIn("auto/smoke-42", text)
        # It checks that git kept no token of the checkout's.
        self.assertIn("http.https://github.com/.extraheader", text)

    def test_a_brief_says_when_the_token_ends_and_what_is_kept(self):
        for step, saved in ((REVIEW, False), (IMPLEMENT, True)):
            plan_ = make_plan(step, kind="scheduled")
            self.assertEqual(
                plan_["agent"] in coordinator.unfinished_work.AGENTS, saved)
            text = coordinator.brief(plan_, step, "You work.")
            self.assertIn("Push and post within 50 minutes", text)
            self.assertEqual("When GitHub refuses your token" in text, saved)
            # `done: false` starts such an agent again: not for nothing.
            for rule in ("`done: false` starts this step again at once",
                         "nothing to go on from, as when no candidate",
                         "finished the step or have nothing to go on from."):
                self.assertEqual(rule in text, saved, rule)

    def test_every_brief_ends_with_a_newline(self):
        # The workflow passes the brief as a step output between markers.
        briefs = [coordinator.brief(make_plan({"action": "none"},
                                              kind="smoke"), {}, ""),
                  coordinator.brief(make_plan(REVIEW), REVIEW, "Review.")]
        for text in briefs:
            self.assertTrue(text.endswith("\n"))

    def test_notes_section(self):
        self.assertEqual(coordinator.notes_section("", ""), "(none yet)")
        ledger = "# Ledger\n\n" + "\n".join(f"- {n}" for n in range(100))
        section = coordinator.notes_section(ledger, "", lines=5)
        self.assertIn("- 99", section)
        self.assertNotIn("- 94\n", section)
        self.assertNotIn("# Ledger", section)
        rejected = "\n".join(f"- idea {n}" for n in range(1000))
        section = coordinator.notes_section("", rejected, limit=100)
        self.assertIn("- idea 0", section)
        self.assertNotIn("- idea 999", section)
        self.assertIn("git show FETCH_HEAD:tried-and-rejected.md", section)


class WorkflowTest(unittest.TestCase):
    """What automation.yml, which holds every loop's Agent jobs, must
    keep, which no run on a branch can test: the Claude GitHub App gives
    its token only to main's file."""

    def test_a_loops_run_is_named_for_what_woke_it(self):
        # Without a name, GitHub shows the title of main's last commit.
        for caller in ("auto-research.yml", "self-improve.yml",
                       "auto-review-fix.yml"):
            with open(os.path.join(coordinator.ROOT, ".github", "workflows",
                                   caller), encoding="utf-8") as file:
                text = file.read()
            name = text.split("\nrun-name: >-\n", 1)[1].split("\n\n")[0]
            events = re.findall(r"^  (\w+):$", text.split("\non:\n", 1)[
                1].split("\n\n")[0], re.MULTILINE)
            self.assertIn("workflow_dispatch", events)
            for event in set(events) - {"workflow_dispatch"}:
                self.assertIn(f"github.event_name == '{event}'", name)
            # A benchmark of a pull request is named after its title. Only
            # main's CI wakes research.
            if caller == "auto-review-fix.yml":
                self.assertIn("workflow_run.event == 'pull_request' &&\n"
                              "  github.event.workflow.name ||", name)

    def test_the_agents_checkouts_keep_no_token(self):
        # checkout@v7 leaves the workflow's token where git reads it before
        # the action's credential helper, so the agent's `git push` went out
        # as github-actions[bot] and its ci and benchmark runs ended
        # action_required (runs 50980552791 and 50980552625).
        with open(os.path.join(coordinator.ROOT, ".github", "workflows",
                               "automation.yml")) as file:
            text = file.read().split("\njobs:\n")[1]
        # Each job by its name: only a job's header is indented by two
        # spaces.
        header = re.compile(r"^  (\w+):$", re.MULTILINE)
        jobs = dict(zip(header.findall(text), header.split(text)[2::2]))
        holders = {name for name, job in jobs.items()
                   if "claude_code_oauth_token:" in job}
        self.assertLessEqual({"agent", "agent_2"}, holders)
        for name in sorted(holders):
            checkouts = jobs[name].split("- uses: actions/checkout@")[1:]
            self.assertTrue(checkouts, name)
            for checkout in checkouts:
                self.assertIn("persist-credentials: false",
                              checkout.split("\n      - ")[0], name)

    def test_every_caller_passes_every_secret_the_worker_reads(self):
        # A called workflow reads only the secrets its caller passes. One
        # left out is empty there, with no error, even in a job that names
        # the environment holding it: the first agent after the loops were
        # split started without its token (run 51129037010).
        def read(name):
            with open(os.path.join(coordinator.ROOT, ".github",
                                   "workflows", name)) as file:
                return file.read()

        trigger, text = read("automation.yml").split("\njobs:\n")
        header = re.compile(r"^  (\w+):$", re.MULTILINE)
        jobs = dict(zip(header.findall(text), header.split(text)[2::2]))
        used = sorted(set(re.findall(r"\bsecrets\.(\w+)", text)))
        self.assertEqual(used, ["CLAUDE_CODE_OAUTH_TOKEN"])
        declared = trigger.split("\n  workflow_call:\n    secrets:\n")[1]
        self.assertEqual(
            re.findall(r"^      (\w+):$", declared.split("\n    inputs:")[0],
                       re.MULTILINE), used)
        for caller in ("auto-research.yml", "self-improve.yml",
                       "auto-review-fix.yml"):
            job = read(caller).split(
                "\n    uses: ./.github/workflows/automation.yml\n")[1]
            passed = job.split("\n    secrets:\n")[1].split("\n    with:\n")[0]
            self.assertEqual(
                passed.splitlines(),
                [f"      {name}: ${{{{ secrets.{name} }}}}" for name in used],
                caller)
        # The values are an environment's, so only a job that names one
        # gets them.
        for name, job in jobs.items():
            if "secrets." in job:
                self.assertIn("\n    environment:\n      name: ", job, name)
                # No "deployed to agents" on every pull request.
                self.assertIn("\n      deployment: false\n", job, name)


class ModelTest(unittest.TestCase):
    """The model the Agent jobs and the evaluations run (operations.md,
    "Switching the model")."""

    @staticmethod
    def read(name):
        with open(os.path.join(coordinator.ROOT, ".github", "workflows",
                               name)) as file:
            return file.read()

    def using(self, *used):
        """Every workflow that uses one of these actions or workflows."""
        return {name for name in os.listdir(os.path.join(
            coordinator.ROOT, ".github", "workflows"))
                if any(f"uses: {one}" in self.read(name) for one in used)}

    def users(self):
        """Every workflow that runs the action."""
        return self.using("anthropics/claude-code-action@")

    def test_every_job_runs_the_model_of_one_file(self):
        # models.json alone names it, so that a branch can change it and
        # the evaluations can compare the two.
        pick = ("${{ matrix.label == 'candidate' && "
                "needs.plan.outputs.model || needs.plan.outputs.live }}")
        jobs = (("automation.yml", "${{ needs.decide.outputs.model }}", 3),
                ("change-judge.yml", "${{ inputs.model }}", 2),
                ("review-eval.yml", pick, 2), ("edit-eval.yml", pick, 1),
                ("implementation-eval.yml", pick, 1),
                ("review-compare.yml", "${{ needs.pick.outputs.model }}", 2),
                ("hidden-check.yml", "${{ needs.plan.outputs.model }}", 6),
                ("hidden-write.yml", "${{ steps.brief.outputs.model }}", 2),
                ("real-cases.yml", "${{ steps.brief.outputs.model }}", 2),
                ("verdict-eval.yml", "${{ needs.plan.outputs.model }}", 3))
        self.assertEqual({name for name, *_ in jobs}, self.users())
        for name, source, count in jobs:
            text = self.read(name)
            self.assertEqual(re.findall(r"--model (.+)", text),
                             [source] * count, name)
            self.assertEqual(text.count("uses: anthropics/claude-code-action"),
                             count, name)
            if source == pick:
                self.assertIn('models.py --candidate "${MODEL}" >> '
                              '"$GITHUB_OUTPUT"', text, name)
                self.assertIn(EvalPublishTest.run_name(name[:-4]), text, name)
        self.assertIn("model: ${{ steps.plan.outputs.model }}",
                      self.read("automation.yml"))
        for name in ("change-eval.yml", "rubric-eval.yml"):
            self.assertIn("model: ${{ steps.plan.outputs.live }}",
                          self.read(name))
            self.assertIn("model: ${{ needs.plan.outputs.model }}",
                          self.read(name))

    def test_they_run_it_on_one_build_of_the_action(self):
        # A model proven on another Claude Code than the agents' is not.
        pins = {name: set(re.findall(r"claude-code-action@(\w+)",
                                     self.read(name)))
                for name in self.users()}
        self.assertEqual(len(set.union(*pins.values())), 1, pins)

    def test_only_the_owner_changes_a_workflow_that_runs_it(self):
        # One that calls it counts too: it plans the runs and hands on the
        # model's token.
        users = self.users()
        callers = self.using(*(f"./.github/workflows/{name}"
                               for name in users))
        self.assertLessEqual({"change-eval.yml", "rubric-eval.yml"}, callers)
        self.assertEqual({f".github/workflows/{name}" for name in
                          users | callers} - set(coordinator.PROTECTED), set())

    def test_the_commit_credit_names_it(self):
        name = coordinator.models.title(coordinator.models.live())
        self.assertIn(f"Co-Authored-By: {name} <noreply@anthropic.com>",
                      coordinator.ATTRIBUTION)


class RetryLabelTest(unittest.TestCase):
    def test_labeled_retry_takes_the_lowest_labeled_pull_request(self):
        rest = unittest.mock.Mock()
        rest.get.return_value = [{"number": 184, "pull_request": {}},
                                 {"number": 179, "pull_request": {}},
                                 {"number": 5}]
        self.assertEqual(coordinator.labeled_retry(rest, "o/r"), 179)
        self.assertIn("labels=auto-research-retry", rest.get.call_args[0][0])
        rest.get.return_value = [{"number": 5}]
        self.assertIsNone(coordinator.labeled_retry(rest, "o/r"))


class WaitTest(unittest.TestCase):
    def test_a_usage_limit_holds_claude_until_its_reset(self):
        self.assertEqual(coordinator.usage_wait([], MONDAY_1500),
                         MONDAY_1500)
        reset = MONDAY_1500 + datetime.timedelta(hours=2)
        limited = record(MONDAY_1500, outcome="usage-limit",
                         usage_reset=int(reset.timestamp()))
        self.assertEqual(coordinator.usage_wait([limited], MONDAY_1500),
                         reset)
        unknown = record(MONDAY_1500, outcome="usage-limit")
        until = coordinator.usage_wait([unknown], MONDAY_1500)
        self.assertEqual(until, MONDAY_1500 + coordinator.model_quota.FALLBACK)

    def test_what_makes_claude_wait_is_said(self):
        self.assertIsNone(coordinator.limit_waits([], MONDAY_1500))
        reset = MONDAY_1500 + datetime.timedelta(hours=2)
        limited = record(MONDAY_1500, outcome="usage-limit",
                         usage_reset=int(reset.timestamp()))
        self.assertIn("a usage limit, until 2026-12-14 17:00",
                      coordinator.limit_waits([limited], MONDAY_1500))
        opened = MONDAY_1500 - datetime.timedelta(hours=12)
        week = int((opened + datetime.timedelta(days=7)).timestamp())
        self.assertEqual(
            coordinator.pace_waits(lambda: (0.3, week), MONDAY_1500),
            "the week's quota runs ahead of an even pace")
        for reading in ((0.25, week), None):
            self.assertIsNone(
                coordinator.pace_waits(lambda: reading, MONDAY_1500))


class JudgeJobTest(unittest.TestCase):
    """automation.yml's jobs that start the model judge and the
    evaluations, which no run on a branch can test."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(coordinator.ROOT, ".github", "workflows",
                               "automation.yml"), encoding="utf-8") as file:
            text = file.read().split("\njobs:\n")[1]
        header = re.compile(r"^  (\w+):$", re.MULTILINE)
        cls.jobs = dict(zip(header.findall(text), header.split(text)[2::2]))

    def test_it_only_starts_change_eval_from_main(self):
        job = self.jobs["judge"]
        permissions = job.split("    permissions:\n", 1)[1].split("\n    ")[0]
        self.assertEqual(permissions.split("#")[0].strip(), "actions: write")
        for held in ("secrets.", "environment:", "actions/checkout",
                     "python3"):
            self.assertNotIn(held, job)
        self.assertIn("inputs.loop == 'review'", job)
        self.assertIn("github.ref == 'refs/heads/main'", job)
        self.assertIn("gh workflow run change-eval.yml", job)
        self.assertIn("--ref main", job)

    def test_the_workflows_the_loop_starts_let_it(self):
        # The action refuses a run a bot started, and a dispatch with a
        # job's token is github-actions'.
        for name in ("change-judge", "verdict-eval",
                     *improve_evals.EVALUATIONS):
            with open(os.path.join(
                    coordinator.ROOT, ".github", "workflows",
                    f"{name}.yml"), encoding="utf-8") as file:
                steps = file.read().split("claude-code-action@")[1:]
            self.assertTrue(steps, name)
            for step in steps:
                step = step.split("\n      - ")[0]
                self.assertIn("\n          allowed_bots: github-actions\n",
                              step, name)
                # allowed_bots turns the action's default mode off.
                self.assertIn("--permission-mode ", step, name)

    def test_both_agents_know_every_comment_that_a_workflow_posts(self):
        # The fix agent answers none of the evaluations', and the review
        # agent takes no point from one. `publish` jobs post them.
        folder = os.path.join(coordinator.ROOT, ".github", "workflows")
        markers = {improve_evals.MARKER.removesuffix(" -->")}
        for name in sorted(os.listdir(folder)):
            with open(os.path.join(folder, name), encoding="utf-8") as file:
                _, _, job = file.read().partition("\n  publish:\n")
            markers.update(re.findall(r'marker="(<!-- [a-z-]+)', job))
        self.assertGreaterEqual(markers, {
            "<!-- change-eval", "<!-- edit-eval", "<!-- implementation-eval",
            "<!-- review-eval", "<!-- verdict-eval"})
        for name in ("auto-fix", "auto-review"):
            with open(os.path.join(coordinator.ROOT, ".claude", "agents",
                                   f"{name}.md"), encoding="utf-8") as file:
                text = file.read()
            for marker in markers:
                self.assertIn(f"`{marker}", text, name)

    def test_the_run_ends_after_its_dispatch(self):
        # The next run of the loop, which waits for this one, must find the
        # change-eval run this one started, or it grades that version again.
        needs = self.jobs["record"].split("    needs: [", 1)[1].split("]")[0]
        self.assertIn("judge", [name.strip() for name in needs.split(",")])
        self.assertIn("if: always() && needs.decide.result == 'success'",
                      self.jobs["record"])

    def test_decide_hands_it_the_plan_and_the_owners_switch(self):
        decide = self.jobs["decide"]
        for name in ("judge_pr", "judge_key", "judge_attempts"):
            self.assertIn(f"{name}: ${{{{ steps.plan.outputs.{name} }}}}",
                          decide)
            self.assertIn(f"needs.decide.outputs.{name}", self.jobs["judge"])
        self.assertIn("CHANGE_JUDGE: ${{ vars.CHANGE_JUDGE }}", decide)

    def test_the_evaluations_job_only_starts_them_from_main(self):
        job = self.jobs["evals"]
        permissions = job.split("    permissions:\n", 1)[1].split(
            "\n    steps:")[0]
        self.assertEqual([line.split("#")[0].strip()
                          for line in permissions.splitlines()],
                         ["actions: write", "contents: read",
                          "pull-requests: write"])
        for held in ("secrets.", "environment:", "actions/checkout",
                     "python3"):
            self.assertNotIn(held, job)
        # The review loop's small sets, the self-improve loop's proofs.
        self.assertIn("inputs.loop != 'research'", job)
        self.assertIn("needs.decide.outputs.evals == 'true'", job)
        self.assertIn("github.ref == 'refs/heads/main'", job)
        self.assertIn('ref: "main"', job)
        self.assertIn("evals: ${{ steps.plan.outputs.evals }}",
                      self.jobs["decide"])
        self.assertIn("IMPROVE_EVALS: ${{ vars.IMPROVE_EVALS }}",
                      self.jobs["decide"])
        self.assertIn("HIDDEN_CHECK: ${{ vars.HIDDEN_CHECK }}",
                      self.jobs["decide"])
        needs = self.jobs["record"].split("    needs: [", 1)[1].split("]")[0]
        self.assertIn("evals", [name.strip() for name in needs.split(",")])

    @unittest.skipUnless(shutil.which("jq") and shutil.which("bash"),
                         "needs jq and bash")
    def test_the_evaluations_job_sends_what_decide_planned(self):
        steps = re.findall(r"\n        run: \|\n((?: {10}.*\n|\n)+)",
                           self.jobs["evals"])
        self.assertEqual(len(steps), 2)
        start = {"workflow": "edit-eval.yml", "key": "proof-0123456789ab",
                 "inputs": {"definition_ref": "e" * 40, "tasks": "a b",
                            "attempts": "3", "baseline": "true",
                            "model": ""}}
        body, last = "It's `a` | \"b\"\n$(false)\n", "done"
        for number, target in ((None, "POST repos/o/r/issues/240/comments"),
                               (9, "PATCH repos/o/r/issues/comments/9")):
            with tempfile.TemporaryDirectory() as folder:
                os.makedirs(os.path.join(folder, "plan"))
                with open(os.path.join(folder, "plan", "plan.json"),
                          "w") as file:
                    json.dump({"evals": [{
                        "pr": 240, "start": [start], "comments": [
                            {"id": number, "body": body}]}, {
                        "pr": 241, "start": [dict(
                            start, workflow="review-eval.yml")],
                        "comments": [{"id": None, "body": last}]}, {
                        "pr": 242, "start": [], "comments": [],
                        "again": 52}]}, file)
                # A gh that keeps its arguments and what it was sent.
                with open(os.path.join(folder, "gh"), "w") as file:
                    file.write('#!/usr/bin/env bash\necho "$*" >> calls\n'
                               'while (( $# )); do [[ "$1" != --input ]] || '
                               '{ if [[ "$2" == - ]]; then cat; else cat "$2"'
                               '; fi | jq -c . >> sent; }; shift; done\n')
                os.chmod(os.path.join(folder, "gh"), 0o755)
                for step in steps:
                    subprocess.run(
                        ["bash", "-e", "-c", textwrap.dedent(step)],
                        cwd=folder, check=True, capture_output=True,
                        env={"PATH": folder + ":" + os.environ["PATH"],
                             "GITHUB_REPOSITORY": "o/r"})
                with open(os.path.join(folder, "sent")) as file:
                    sent = [json.loads(line) for line in file]
                with open(os.path.join(folder, "calls")) as file:
                    calls = file.read().splitlines()
            self.assertEqual(sent[0], {"ref": "main", "inputs": dict(
                start["inputs"], pr="240", key=start["key"])})
            self.assertEqual(sent[1]["inputs"]["pr"], "241")
            self.assertEqual(sent[2:], [{"body": body}, {"body": last}])
            self.assertIn("-X POST --input - repos/o/r/issues/241/comments ",
                          calls[4])
            self.assertEqual(
                "api -X POST --silent repos/o/r/actions/runs/52/"
                "rerun-failed-jobs", calls[2])
            self.assertIn("repos/o/r/actions/workflows/edit-eval.yml/"
                          "dispatches", calls[0])
            self.assertIn("workflows/review-eval.yml/", calls[1])
            method, path = target.split()
            self.assertIn(f"-X {method} --input - {path} ", calls[3])


class EvalPublishTest(unittest.TestCase):
    """The evaluations the self-improve loop starts for an improve pull
    request (improve_evals.py): what names their runs, the job that posts
    each one's scorecard on the pull request, and the one that wakes the
    loop."""

    SCORERS = {"review-eval": "score", "edit-eval": "report",
               "implementation-eval": "score"}

    @staticmethod
    def run_name(name):
        return ("run-name: >-\n  " + name +
                "${{ inputs.pr != '' && format(' #{0}', inputs.pr) || '' }}"
                "${{ inputs.key != '' && format(' {0}', inputs.key) || '' }}"
                "\n  on ${{ inputs.model || 'the live model' }}\n")

    @staticmethod
    def jobs(name):
        with open(os.path.join(coordinator.ROOT, ".github", "workflows",
                               f"{name}.yml"), encoding="utf-8") as file:
            trigger, text = file.read().split("\njobs:\n")
        header = re.compile(r"^  (\w+):$", re.MULTILINE)
        return trigger, dict(zip(header.findall(text),
                                 header.split(text)[2::2]))

    def test_each_takes_the_pull_request_and_the_key(self):
        self.assertEqual(set(improve_evals.EVALUATIONS), set(self.SCORERS))
        for name, scorer in self.SCORERS.items():
            trigger, jobs = self.jobs(name)
            for field in ("pr", "key", "model", "tasks"):
                block = trigger.split(f"\n      {field}:\n", 1)[1]
                self.assertIn("default: ''",
                              re.split(r"\n {6}(?=\w)", block)[0], name)
            # The name of a run the loop starts, as the run-name renders
            # it, is one improve_evals finds.
            for model in ("the live model", "claude-opus-5-6"):
                title = f"{name} #240 proof-0123456789ab on {model}"
                listed = {other: [] for other in self.SCORERS}
                listed[name] = [{"display_title": title, "head_branch": "main",
                                 "event": "workflow_dispatch",
                                 "status": "queued"}]
                runs = improve_evals.Runs(240, listed, None)
                self.assertEqual(runs.state(
                    name, "proof-0123456789ab", ("x",), 1),
                    ("running", None), title)
            # What it reads from a finished one.
            self.assertIn("name: results\n          path: results.json",
                          jobs[scorer], name)
            self.assertIn("--results results.json", jobs[scorer], name)

    def test_a_branch_supplies_only_new_tasks_and_no_answer_stays(self):
        for name, agent in (("review-eval", "review"), ("edit-eval", "edit"),
                            ("implementation-eval", "implement")):
            _, jobs = self.jobs(name)
            self.assertIn(f"take --evaluation {name}", jobs["plan"], name)
            for job, text in jobs.items():
                # The tasks are laid beside main's scorers, in a checkout
                # of the commit of main that started the run.
                if "/added/tasks" in text:
                    self.assertIn("ref: ${{ github.sha }}", text, name)
            if name == "edit-eval":
                self.assertNotIn("added", jobs[agent])
            else:
                before, _ = jobs[agent].split("anthropics/claude-code-action",
                                              1)
                self.assertRegex(before, r'rm -rf \S+ "\$\{RUNNER_TEMP\}'
                                 '/added"', name)

    def test_its_scorecard_goes_on_the_pull_request_without_a_token(self):
        for name, scorer in self.SCORERS.items():
            _, jobs = self.jobs(name)
            self.assertIn("name: scorecard\n          path: scorecard.md",
                          jobs[scorer], name)
            job = jobs["publish"]
            self.assertIn(f"needs: [plan, {scorer}]", job, name)
            self.assertIn("inputs.pr != ''", job, name)
            permissions = job.split("    permissions:\n", 1)[1].split(
                "\n    steps:")[0]
            self.assertEqual(permissions.split(),
                             ["contents:", "read", "pull-requests:", "write"],
                             name)
            # It runs no repository code and holds no model token.
            for held in ("secrets.", "environment:", "actions/checkout",
                         "python3", "claude-code-action"):
                self.assertNotIn(held, job, name)
            self.assertIn(f'marker="<!-- {name} -->"', job, name)
            # Two loops start it: the key says for what.
            self.assertIn('started="by the automation, as ', job, name)
            self.assertIn('[[ ! "${PR}" =~ ^[1-9][0-9]*$ ]]', job, name)

    def test_the_end_of_one_that_a_loop_started_wakes_the_loop(self):
        # GitHub starts nothing for the end of a run that a workflow's own
        # token started (runs 52445539626 and 52452048963).
        for name in self.SCORERS:
            _, jobs = self.jobs(name)
            job = jobs.pop("wake")
            # It waits for every other job: one that is left out could
            # still run when the loop looks.
            needs = re.search(r"\n    needs: \[(.*)\]\n", job)[1].split(", ")
            self.assertEqual(sorted(needs), sorted(jobs), name)
            self.assertIn("\n    if: always() && inputs.key != '' && "
                          "github.ref == 'refs/heads/main'\n", job, name)
            permissions = job.split("    permissions:\n", 1)[1].split(
                "\n    steps:")[0]
            self.assertEqual(re.findall(r"^      ([\w-]+: \w+)", permissions,
                                        re.MULTILINE),
                             ["actions: write", "contents: read"], name)
            self.assertIn("        run: python3 autoloop/engine/restart.py "
                          "ended\n", job, name)
            for held in ("secrets.", "environment:", "claude-code-action"):
                self.assertNotIn(held, job, name)

    def test_the_agents_know_whose_the_evaluations_comments_are(self):
        markers = [f"<!-- {name} -->" for name in self.SCORERS] + [
            improve_evals.MARKER.removesuffix(" -->")]
        for agent in ("auto-fix", "auto-review"):
            text = " ".join(coordinator.agent_definition(agent).split())
            rule = text.split("the evaluations' comments", 1)[1].split(
                " Untagged posts", 1)[0]
            for marker in markers:
                self.assertIn(f"`{marker}`", rule, agent)


class ImproveTest(unittest.TestCase):
    """The week's improvement to the automation (improve_step.py), as the
    coordinator plans, briefs, checks, and records it."""

    def plan(self, **overrides):
        arguments = {"kind": "scheduled", "now": SUNDAY_0107}
        arguments.update(overrides)
        return dict(make_plan(IMPROVE, **arguments), loop="self-improve")

    def test_a_scheduled_turn_takes_it_on_an_improve_branch(self):
        plan_ = self.plan()
        self.assertEqual(plan_["agent"], "auto-improve")
        self.assertEqual(plan_["branch"], "improve/fixes-2026-12-13-42")
        self.assertEqual(plan_["key"], "improve fixes main cb27a0000000")
        # It opens a pull request, so it waits for a scheduled run.
        held = self.plan(kind="event")
        self.assertIsNone(held["agent"])
        self.assertIn("waits for a scheduled run", held["why"])

    def test_a_finished_turn_ends_the_count_of_its_tries(self):
        week = SUNDAY_0107 - datetime.timedelta(days=7)
        failures = [record(week + datetime.timedelta(hours=hour),
                           kind="scheduled", action="improve",
                           key="improve fixes main cb27a0000000",
                           outcome="failure") for hour in range(3)]
        held = self.plan(log=failures)
        self.assertIsNone(held["agent"])
        self.assertTrue(held["needs_owner"])
        # Next week's turn on the same main commit starts its count again.
        finished = dict(failures[0], time=(week + datetime.timedelta(
            hours=4)).isoformat(), outcome="rejected")
        self.assertEqual(self.plan(log=failures + [finished])["agent"],
                         "auto-improve")

    def test_a_pull_request_that_changes_a_guard_goes_to_the_owner(self):
        step = dict(REVIEW, pr=230)
        held = make_plan(step, head="b" * 40,
                         pr_branch="improve/2026-12-13-42",
                         protected=["coordinator.MAX_AUTO"])
        self.assertIsNone(held["agent"])
        self.assertTrue(held["needs_owner"])
        self.assertIn("#230 changes what an improve pull request may not "
                      "change (coordinator.MAX_AUTO)", held["why"])
        auto = make_plan(step, head="b" * 40, pr_branch="auto/x",
                         protected=[".claude/agents/"])
        self.assertIn("what decides, runs, or judges the automation",
                      auto["why"])

    def test_a_file_moved_out_of_a_protected_folder_is_changed(self):
        rest = unittest.mock.Mock()
        rest.get.return_value = {"head": {"sha": "b" * 40, "ref": "auto/x"}}
        for files, wanted in (
                ([{"filename": "server/a.py",
                   "previous_filename": "autoloop/engine/a.py"}],
                 ["autoloop/"]),
                ([{"filename": "server/a.cpp",
                   "previous_filename": "server/b.cpp"}], [])):
            rest.get_all.return_value = files
            self.assertEqual(coordinator.pull_facts(
                rest, coordinator.REPOSITORY, 230)[2], wanted)

    def test_the_reviewer_knows_that_its_lgtm_merges_a_phase(self):
        definition = coordinator.agent_definition("auto-review")
        for text in (coordinator.PHASE_REVIEW, definition):
            words = " ".join(text.split())
            for part in ("merge_phase.py", "not ready: the owner decides",
                         "in the same run" if text is definition else
                         "in this same run"):
                self.assertIn(part, words)
        self.assertIn("return a verdict, answer `owner`",
                      " ".join(coordinator.PHASE_REVIEW.split()))

    def facts(self, files, head_source="", base_source=None):
        """pull_facts() of an improve pull request whose branch left main
        at `d...`, where the coordinator was `base_source` (as it is here,
        by default)."""
        rest = unittest.mock.Mock()
        guarded = coordinator.improve_step.GUARDED
        base = f"repos/{coordinator.REPOSITORY}"
        sources = {"b" * 40: head_source,
                   "d" * 40: base_source or coordinator.read_text(
                       os.path.join(coordinator.ROOT, guarded))}

        def get(path):
            if path == f"{base}/pulls/230":
                return {"head": {"sha": "b" * 40,
                                 "ref": "improve/2026-12-13-42"}}
            if path == f"{base}/compare/main...{'b' * 40}?per_page=1":
                return {"merge_base_commit": {"sha": "d" * 40}}
            file, commit = path.split("?ref=")
            self.assertEqual(file, f"{base}/contents/{guarded}")
            # GitHub wraps the encoded file in lines, as encodebytes does.
            return {"content": base64.encodebytes(
                sources[commit].encode()).decode()}

        rest.get.side_effect = get
        rest.get_all.return_value = files
        head, branch, protected = coordinator.pull_facts(
            rest, coordinator.REPOSITORY, 230)
        self.assertEqual((head, branch), ("b" * 40, "improve/2026-12-13-42"))
        return protected, rest.get.call_count

    def test_an_improve_pull_requests_guards_are_read_at_its_head(self):
        guarded = coordinator.improve_step.GUARDED
        with open(os.path.join(coordinator.ROOT, guarded),
                  encoding="utf-8") as file:
            source = file.read()
        changed = [{"filename": guarded, "status": "modified"}]
        self.assertEqual(self.facts(changed, source.replace(
            "def plan(", "def plan_(")), ([], 4))
        self.assertEqual(self.facts(changed, source.replace(
            "MAX_AUTO = 2", "MAX_AUTO = 5")), (["coordinator.MAX_AUTO"], 4))
        # A coordinator removed or renamed away keeps none of its guards,
        # and there is nothing to read at the head.
        every = sorted(f"coordinator.{name}"
                       for name in coordinator.improve_step.GUARDS)
        self.assertEqual(self.facts(
            [{"filename": guarded, "status": "removed"}]), (every, 3))
        self.assertEqual(self.facts(
            [{"filename": "autoloop/old.py", "status": "renamed",
              "previous_filename": guarded}]), (every, 3))
        # Without the coordinator, only the paths count.
        self.assertEqual(self.facts(
            [{"filename": ".claude/agents/auto-fix.md", "status": "modified"},
             {"filename": ".github/workflows/ci.yml", "status": "modified"}]),
            ([".github/"], 1))

    def test_a_guard_main_changed_since_is_not_the_pull_requests(self):
        guarded = coordinator.improve_step.GUARDED
        changed = [{"filename": guarded, "status": "modified"}]
        # The file as it is here is main's now. The branch left main while
        # one limit was lower, one guard worded otherwise and another not
        # there yet.
        now = coordinator.read_text(os.path.join(coordinator.ROOT, guarded))
        old = now
        for text, before in (("MAX_AUTO = 2", "MAX_AUTO = 1"),
                             ("- The owner merges.", "- Only they merge."),
                             ("def capped(", "def at_its_cap(")):
            self.assertIn(text, old)
            old = old.replace(text, before)
        helper = "\n\ndef helper():\n    return 1\n"
        self.assertEqual(self.facts(changed, old + helper, old)[0], [])
        # Its own change to a guard still counts,
        self.assertEqual(self.facts(changed, old + "\nMAX_AUTO = 9\n",
                                    old)[0], ["coordinator.MAX_AUTO"])
        # and so does a merge of main that keeps the branch's old guard:
        # the commit of main it has is then the merged one.
        self.assertEqual(self.facts(changed, now + helper, now)[0], [])
        self.assertEqual(self.facts(
            changed, now.replace("MAX_AUTO = 2", "MAX_AUTO = 1"), now)[0],
            ["coordinator.MAX_AUTO"])

    def test_a_turn_that_found_nothing_to_change_completes(self):
        plan_ = self.plan()
        nothing = {"done": True, "pr": None, "left_for_owner": "",
                   "summary": "both causes are fixed on main",
                   "ledger": ["2026-12-13 · improve · flaky saves · #219"]}
        key = plan_["key"]
        self.assertEqual(coordinator.classify(
            plan_, "success", False, key, report=nothing), "rejected")
        for missing in ({"done": False}, {"summary": " "}, {"ledger": []},
                        {"pr": 240}):
            with self.subTest(**missing):
                self.assertEqual(coordinator.classify(
                    plan_, "success", False, key,
                    report=dict(nothing, **missing)), "no-progress")
        self.assertEqual(coordinator.classify(
            plan_, "success", False, "opened #240", report=nothing),
            "success")
        self.assertIn("rejected", coordinator.COMPLETED)

    def test_its_brief_has_the_rules_of_an_improvement(self):
        plan_ = self.plan()
        text = coordinator.brief(plan_, IMPROVE, "You improve.",
                                 notes=coordinator.improve_notes(LEDGER,
                                                                 "fixes"))
        self.assertTrue(text.startswith("You improve."))
        self.assertIn("## This run: the week's fixes", text)
        self.assertIn("`autoloop/engine/self-improve/improve_step.py` "
                      "defines your task", text)
        self.assertIn("Push only to the branch "
                      "`improve/fixes-2026-12-13-42`. ", text)
        for line in coordinator.ATTRIBUTION:
            self.assertIn(line, text)
        self.assertIn(coordinator.PR_FOOTER, text)
        for name in (coordinator.improve_step.FORBIDDEN +
                     coordinator.improve_step.GUARDS):
            self.assertIn(f"`{name}`", text)
        # And the files improve_step.SCORER matches.
        for name in ("eval_*.py", "eval_*.sh"):
            self.assertIn(f"`{name}`", text)
        self.assertIn('"evidence"', text)
        self.assertIn("with at most\n  3 changes", text)
        self.assertIn("leave it a draft", text)
        # New guidance and models are the other turn's.
        self.assertNotIn("https://openai.com", text)
        self.assertNotIn("report's `proposals`", text)
        self.assertIn("- 2026-12-06 · improve · retries · added a test", text)
        self.assertNotIn("a finding", text)
        self.assertNotIn("an optimization, Redis feature", text)

    def test_a_turn_for_ideas_reads_the_posts(self):
        step = dict(IMPROVE, track="ideas", own_open=[])
        plan_ = dict(make_plan(step, kind="scheduled", now=SUNDAY_0107),
                     loop="self-improve")
        self.assertEqual((plan_["branch"], plan_["key"], plan_["label"]), (
            "improve/ideas-2026-12-13-42", "improve ideas main cb27a0000000",
            "improve ideas"))
        text = coordinator.brief(plan_, step, "You improve.")
        self.assertIn("## This run: the week's ideas", text)
        self.assertIn("with at most\n  2 changes", text)
        # Where it reads the latest agent guidance, one page a line.
        for url in coordinator.improve_step.GUIDANCE:
            self.assertIn(f"\n  - {url}\n", text)
        self.assertIn(f"`{coordinator.models.live()}`", text)
        self.assertIn("`improve-own/2026-12-13-42`", text)
        # Only this turn hands the owner what no task can prove.
        self.assertIn("proposals",
                      coordinator.report_schema(plan_)["required"])
        self.assertNotIn("proposals",
                         coordinator.report_schema(self.plan())["properties"])

    def test_the_owner_gets_an_issue_for_an_idea_no_task_can_prove(self):
        idea = {"title": "A planner\nagent", "post": "https://x", "text": "It"}
        turn = {"action": "improve", "track": "ideas"}
        found = list(coordinator.proposals(turn, {"proposals": [
            idea, dict(idea, text=" "), dict(idea, title="")]}, {}))
        self.assertEqual([(label[0], title) for label, title, _ in found],
                         [("self-improve: idea",
                           "[self-improve: idea] A planner agent")])
        self.assertTrue(found[0][2].startswith("It\n\nFrom: https://x\n"))
        self.assertEqual(len(list(coordinator.proposals(
            turn, {"proposals": [idea] * 9}, {}))), 3)
        for nothing in ({}, {"proposals": None}):
            self.assertEqual(list(coordinator.proposals(turn, nothing, {})),
                             [])
        # No other step's report opens one.
        self.assertEqual(list(coordinator.proposals(
            dict(turn, track="fixes"), {"proposals": [idea]}, {})), [])

    def test_its_own_definition_comes_alone(self):
        own = coordinator.improve_step.OWN
        rest = unittest.mock.Mock()
        rest.get.return_value = {"head": {
            "sha": "b" * 40, "ref": "improve-own/2026-12-13-42"}}
        for files, protected in (
                ([{"filename": own}], []),
                ([{"filename": own}, {"filename": "CLAUDE.md"}],
                 ["CLAUDE.md"]),
                ([{"filename": own, "previous_filename": "x.md"}],
                 ["x.md"])):
            rest.get_all.return_value = files
            _, branch, found = coordinator.pull_facts(
                rest, coordinator.REPOSITORY, 230)
            self.assertEqual(found, protected)
            plan_ = make_plan(dict(REVIEW, pr=230), pr_branch=branch,
                              protected=found)
            self.assertEqual(plan_["needs_owner"], bool(protected))
            if protected:
                self.assertIn("#230 changes more than the improve agent's own "
                              f"definition ({protected[0]})", plan_["why"])

    def test_a_turn_that_opened_only_that_one_did_its_work(self):
        step = dict(IMPROVE, track="ideas", own_open=[])
        plan_ = dict(make_plan(step, kind="scheduled", now=SUNDAY_0107),
                     loop="self-improve")
        opened = {}
        rest = unittest.mock.Mock()
        rest.get.side_effect = lambda path: [
            {"number": number} for branch, number in opened.items()
            if f":{branch}&" in path]
        done = {"done": True, "summary": "one idea", "pr": 241,
                "ledger": ["a line"]}

        def outcome(plan_, result="success", report=done, **ending):
            key = coordinator.opened_key(rest, plan_, report)
            return key, coordinator.classify(plan_, result, False, key,
                                             report=report, **ending)
        # It may open that one first, so a turn that was cut off after it
        # is not over: GitHub refused the other push, the job ended without
        # a report, or it ran out of time.
        cut_off = (("success", dict(done, done=False), {"refused": True},
                    "refused"),
                   ("failure", {}, {}, "failure"),
                   ("cancelled", {}, {}, "cancelled"))
        self.assertEqual(outcome(plan_), (plan_["key"], "no-progress"))
        opened["improve-own/2026-12-13-42"] = 241
        self.assertEqual(outcome(plan_), ("opened #241", "success"))
        for result, report, ending, expected in cut_off:
            self.assertEqual(outcome(plan_, result, report, **ending),
                             (plan_["key"], expected))
            self.assertIn(expected, coordinator.RETRIED)
        # The one with the turn's changes comes first, however it ended.
        opened[plan_["branch"]] = 240
        for result, report, ending, _ in (("success", done, {}, None),
                                          *cut_off):
            self.assertEqual(outcome(plan_, result, report, **ending),
                             ("opened #240", "success"))
        # A turn for fixes has no such pull request.
        rest.get.reset_mock()
        self.assertEqual(outcome(self.plan())[1], "no-progress")
        rest.get.assert_called_once()

    def test_the_hard_rules_allow_the_step_that_settles_it(self):
        # An improvement's draft is on no auto/ branch and has no label yet,
        # and settle closes it without a benchmark verdict.
        step = {"action": "settle", "pr": 240, "reason": "revert them",
                "head": "b" * 40, "draft": True, "mark_ready": True,
                "branch": "improve/2026-12-13-42", "drop": []}
        plan_ = make_plan(step, head="b" * 40, pr_branch=step["branch"])
        self.assertEqual(plan_["agent"], "auto-fix")
        text = " ".join(coordinator.brief(
            plan_, step, coordinator.agent_definition("auto-fix")).split())
        rules = text.split("## Hard rules", 1)[1]
        self.assertIn("with two exceptions: a CI-only repair assigned under "
                      "the fix agent's `fix-ci` rules, and the week's "
                      "improvement on a same-repository `improve/` branch, "
                      "which gets `settle` and merges of its base before it "
                      "has the label.", rules)
        self.assertIn("Close only on a verified `no-gain` verdict, in "
                      "`close` a design whose rounds ended without "
                      "agreement, in `settle` an `improve/` PR with no "
                      "change left, or in "
                      "`improve` the ones its decision lists as `stuck`.",
                      rules)

    def test_its_definition_aims_at_every_other_agent(self):
        # A new agent's definition joins the improve agent's aim.
        agents = os.path.join(coordinator.ROOT, ".claude", "agents")
        with open(os.path.join(agents, "auto-improve.md"),
                  encoding="utf-8") as file:
            text = file.read()
        others = sorted(name for name in os.listdir(agents)
                        if name.endswith(".md") and
                        name != "auto-improve.md")
        self.assertTrue(others)
        for name in others:
            self.assertIn(f"`{name}`", text)

    def test_the_workflows_run_it_and_let_the_owner_switch_it(self):
        workflows = os.path.join(coordinator.ROOT, ".github", "workflows")
        with open(os.path.join(workflows, "automation.yml"),
                  encoding="utf-8") as file:
            text = file.read().split("\njobs:\n")[1]
        header = re.compile(r"^  (\w+):$", re.MULTILINE)
        jobs = dict(zip(header.findall(text), header.split(text)[2::2]))
        condition = jobs["agent"].split("    if: >-\n", 1)[1].split(
            "\n    environment:", 1)[0]
        # Every agent slot one runs, not only the improve agent; the
        # review agent's turn depends on the review mode.
        for agent in set(coordinator.AGENTS.values()) - {"auto-review"}:
            self.assertIn(f'"{agent}"', condition)
        # Its other track is slot two's.
        self.assertIn('"auto-improve"', jobs["agent_2"])
        self.assertIn("inputs.loop != 'research'", jobs["agent_2"])
        self.assertIn("AUTO_IMPROVE: ${{ vars.AUTO_IMPROVE }}", jobs["decide"])
        with open(os.path.join(workflows, "self-improve.yml"),
                  encoding="utf-8") as file:
            wakes = file.read().split("\non:\n")[1].split("\n\n")[0]
        # What proves an improvement, and its CI, wake the loop that waits.
        # The hidden check runs in the owner's private repository: this one
        # has no run of it whose end could.
        named = wakes.split("workflows: [", 1)[1].split("]")[0].split(", ")
        self.assertEqual(sorted(named), sorted(
            {"ci", *improve_evals.EVALUATIONS}))
        prefix = coordinator.improve_step.BRANCH_PREFIX
        self.assertIn(f"branches: [main, '{prefix}**']", wakes)

    def test_its_notes_are_the_earlier_improvements_ledger_lines(self):
        def notes(ledger, track="fixes", **options):
            return coordinator.improve_notes(ledger, track, **options)
        self.assertEqual(notes(LEDGER).splitlines()[1:],
                         ["", "- 2026-12-06 · improve · retries · added a "
                          "test"])
        self.assertEqual(notes("# Ledger\n"), "(none yet)")
        # The posts read are for the turn that reads them, and crowd out no
        # cause.
        post = "- 2026-12-06 · improve · post · https://x · no task\n"
        self.assertEqual(notes(post), "(none yet)")
        self.assertEqual(notes(LEDGER + post * 9, "ideas", lines=2)
                         .splitlines()[2:], [
                             "- 2026-12-06 · improve · retries · added a test",
                             *[post.strip()] * 2])
        # How far a page was read is there however long ago, once a page.
        read = "- 2026-{} · improve · read · {} · to 2026-{}\n"
        ledger = (read.format("11-29", "https://a", "11-20") +
                  read.format("12-06", "https://b", "12-01") + LEDGER +
                  post * 40 + read.format("12-13", "https://a", "12-10"))
        self.assertEqual(notes(ledger, "ideas").splitlines()[2:], [
            "- 2026-12-06 · improve · retries · added a test",
            read.format("12-13", "https://a", "12-10").strip(),
            read.format("12-06", "https://b", "12-01").strip(),
            *[post.strip()] * 30])
        self.assertNotIn("https://a", notes(ledger))
        many = "".join(f"- 2026-11-{day:02d} · improve · c{day} · x\n"
                       for day in range(1, 31)) + "- x · improve · y · z\n"
        lines = notes(many, lines=5).splitlines()
        self.assertEqual(lines[2:], ["- 2026-11-27 · improve · c27 · x",
                                     "- 2026-11-28 · improve · c28 · x",
                                     "- 2026-11-29 · improve · c29 · x",
                                     "- 2026-11-30 · improve · c30 · x",
                                     "- x · improve · y · z"])


NITS = {"action": "fix-nits", "pr": None, "reason": "2 nits",
        "nits": [{"pr": 5, "nit": "a"}, {"pr": 6, "nit": "b"}],
        "nits_from": [4, 5, 6], "nits_left": True}


class NitsTest(unittest.TestCase):
    """The week's nits (nits.py)."""

    def test_its_branch_label_and_log_line(self):
        plan_ = make_plan(NITS)
        self.assertEqual((plan_["agent"], plan_["branch"]),
                         ("auto-fix", "auto/nits-2026-12-14-42"))
        line = coordinator.log_line(dict(plan_, loop="review"), "success",
                                    run={"run": 1}, report={},
                                    after="opened #9")
        self.assertEqual((line["nits"], line["nits_left"]),
                         ([4, 5, 6], True))
        self.assertEqual(coordinator.pr_kind(
            plan_["branch"], "", [{"filename": "server/a.cpp"}]), "nits")
        self.assertEqual(coordinator.KIND_LABELS["nits"][0],
                         "auto-fix: nits")

    def test_a_held_step_is_recorded(self):
        # Record writes a line for a step that no agent took, too.
        held = make_plan(NITS, log=[
            record(MONDAY_1500, action="fix", agent="auto-fix",
                   outcome="failure", pr=number)
            for number in range(coordinator.DAILY_FAILURE_CAP)])
        self.assertIsNone(held["agent"])
        line = coordinator.log_line(held, "none", run={"run": 1}, report={},
                                    after=None)
        self.assertEqual(line["nits"], [4, 5, 6])
        self.assertFalse(coordinator.nits.taken(line))
        coordinator.report_schema(held)

    def test_one_attempt_a_day(self):
        tried = record(MONDAY_1500, action="fix-nits", agent="auto-fix",
                       outcome="failure")
        held = make_plan(NITS, log=[tried])
        self.assertIsNone(held["agent"])
        self.assertIn("already ran today", held["why"])
        # A flaky test is another matter.
        self.assertEqual(make_plan(
            {"action": "fix-flake", "pr": None, "reason": "x",
             "fix_branch": "auto/fix-flake-1"}, log=[tried])["agent"],
            "auto-fix")

    def test_what_its_pull_request_may_change(self):
        rest = unittest.mock.Mock()
        rest.get.return_value = {"head": {
            "sha": "b" * 40, "ref": "auto/nits-2026-12-14-42"}}
        for name, protected in (
                ("server/a.cpp", []), ("autoloop/engine/nits.md", []),
                (".claude/agents/auto-fix.md", []),
                (".github/workflows/ci.yml", [".github/"]),
                ("scripts/measure/judge.py", ["scripts/measure/"]),
                (coordinator.improve_step.OWN,
                 [coordinator.improve_step.OWN])):
            rest.get_all.return_value = [{"filename": name,
                                          "status": "modified"}]
            self.assertEqual(coordinator.pull_facts(
                rest, coordinator.REPOSITORY, 9)[2], protected, name)

    def test_its_brief(self):
        plan_ = dict(make_plan(NITS), loop="review")
        text = coordinator.brief(plan_, NITS, "You fix.")
        self.assertIn("## This run: the week's nits", text)
        self.assertIn("`autoloop/engine/review-fix/nits.py` defines", text)
        self.assertIn("`auto/nits-2026-12-14-42`", text)
        for path in coordinator.improve_step.FORBIDDEN:
            self.assertIn(f"`{path}`", text)
        self.assertIn("owners_nits",
                      coordinator.report_schema(plan_)["required"])
        flake = {"action": "fix-flake", "pr": None, "reason": "x",
                 "fix_branch": "auto/fix-flake-1"}
        other = dict(make_plan(flake), loop="review")
        self.assertNotIn("## This run: the week's nits",
                         coordinator.brief(other, flake, "You fix."))
        self.assertEqual(coordinator.report_schema(other),
                         coordinator.REPORT_SCHEMA)

    def test_the_owner_gets_one_list_of_the_nits_only_they_may_fix(self):
        plan_, done = make_plan(NITS), {"outcome": "success"}
        two = {"owners_nits": ["#5 `ci.yml`: a", " ", "#6 `ci.yml`: b"]}
        (label, title, body), = coordinator.proposals(plan_, two, done)
        self.assertEqual((label[0], title), (
            "auto-fix: owner's nits", "[auto-fix: owner's nits] 2026-12-14"))
        self.assertTrue(body.endswith(
            "\n\n- [ ] #5 `ci.yml`: a\n- [ ] #6 `ci.yml`: b"))
        for nothing in ({}, {"owners_nits": []}, {"owners_nits": None},
                        {"owners_nits": [" "]}):
            self.assertEqual(list(coordinator.proposals(plan_, nothing,
                                                        done)), [])
        # Until the turn went through its list, all of it comes again, and
        # its issue would be a second one.
        for outcome, after, issues in (
                ("rejected", None, 1), ("usage-limit", "opened #9", 1),
                ("usage-limit", plan_["key"], 0), ("unfinished", None, 0),
                ("failure", None, 0), ("no-progress", None, 0)):
            self.assertEqual(len(list(coordinator.proposals(
                plan_, two, {"outcome": outcome, "next": after}))), issues,
                             outcome)

    def test_a_long_list_reaches_the_owner_whole(self):
        # One merged pull request can have left more than MAX_NITS.
        many = [{"pr": 5, "nit": str(number)} for number in range(30)]
        plan_ = make_plan(dict(NITS, nits=many))
        self.assertEqual(coordinator.report_schema(plan_)["properties"][
            "owners_nits"]["maxItems"], 30)
        (_, _, body), = coordinator.proposals(
            plan_, {"owners_nits": ["x" * 4000] * 31},
            {"outcome": "success"})
        self.assertEqual(body.count("- [ ] "), 30)
        self.assertLess(len(body), 65536)


class CommandsTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = self.folder.name
        self.output = os.path.join(self.root, "github_output")
        self.summary = os.path.join(self.root, "summary")
        environment = {"AUTO_RESEARCH_MODE": "live", "EVENT": "workflow_run",
                       "KIND": "auto", "RUN_ID": "99", "RUN_ATTEMPT": "1",
                       "RUN_NUMBER": "42", "RUN_URL": "https://run",
                       "GITHUB_OUTPUT": self.output,
                       "GITHUB_STEP_SUMMARY": self.summary}
        patcher = unittest.mock.patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        facts = unittest.mock.patch.object(
            coordinator, "pull_facts",
            return_value=("b" * 40, "feature", []))
        facts.start()
        self.addCleanup(facts.stop)
        # No test asks GitHub for a checkpoint.
        there = unittest.mock.patch.object(
            coordinator.unfinished_work, "there", return_value=False)
        there.start()
        self.addCleanup(there.stop)
        # Nor for the pull request that /code-review reads.
        beside = unittest.mock.patch.object(
            coordinator.second_review, "request", return_value=None)
        self.beside = beside.start()
        self.addCleanup(beside.stop)
        labeled = unittest.mock.patch.object(coordinator, "labeled_retry",
                                             return_value=None)
        self.labeled = labeled.start()
        self.addCleanup(labeled.stop)
        # Decide gathers finds from GitHub for every implementation turn;
        # the tests stay offline, and one that needs finds patches its own.
        self.gather_finds = coordinator.gather_finds
        finds = unittest.mock.patch.object(coordinator, "gather_finds",
                                           return_value=[])
        finds.start()
        self.addCleanup(finds.stop)
        # So does the reading of the week's quota, before an agent starts.
        weekly = unittest.mock.patch.object(coordinator, "weekly_reading",
                                            return_value=None)
        self.weekly = weekly.start()
        self.addCleanup(weekly.stop)
        # And the model judge's look at the open pull requests, on the
        # review loop's runs.
        judge = unittest.mock.patch.object(
            coordinator.change_judge, "pending",
            return_value=(None, "no ungraded change to the agents", None))
        self.judge = judge.start()
        self.addCleanup(judge.stop)
        evals = unittest.mock.patch.object(
            coordinator.improve_evals, "pending",
            return_value=([], "no improve pull request is open"))
        self.evals = evals.start()
        self.addCleanup(evals.stop)
        rules = unittest.mock.patch.object(
            coordinator.rule_evals, "pending",
            return_value=(None, "no rules that no small set has run on"))
        self.rules = rules.start()
        self.addCleanup(rules.stop)
        # And the week's improvement, which a self-improve run looks for on
        # GitHub; a test that needs one patches its own answer.
        improve = unittest.mock.patch.object(
            coordinator.improve_step, "pending",
            return_value=(None, "not Sunday in Asia/Tokyo"))
        self.improve = improve.start()
        self.addCleanup(improve.stop)
        # And the nits of merged pull requests, when nothing else is due.
        found = unittest.mock.patch.object(
            coordinator.nits, "pending",
            return_value=(None, "no merged pull request left a nit"))
        self.nits = found.start()
        self.addCleanup(found.stop)
        # And the designs, on a feature turn: none is due, unless a test
        # says so.
        self.design_turn = coordinator.design_turn
        # And what a run that nobody dispatched looks for (owed.py).
        for module, name, nothing in ((coordinator, "design_state", {}),
                                      (coordinator.owed, "requests", [])):
            change = unittest.mock.patch.object(module, name,
                                                return_value=nothing)
            setattr(self, name, change.start())
            self.addCleanup(change.stop)
        turn = unittest.mock.patch.object(
            coordinator, "design_turn", side_effect=lambda step, *_: [step])
        self.designs = turn.start()
        self.addCleanup(turn.stop)

    def write(self, name, data):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as file:
            file.write(data if isinstance(data, str) else json.dumps(data))
        return path

    def outputs(self):
        with open(self.output, encoding="utf-8") as file:
            return file.read()

    def decide(self, decision, now=MONDAY_1500):
        state = os.path.join(self.root, "state")
        os.makedirs(state, exist_ok=True)
        out = os.path.join(self.root, "plan")
        arguments = coordinator.main.__globals__["argparse"].Namespace(
            state=state, out=out, decision=self.write("d.json", decision))
        with unittest.mock.patch("sys.stdout"):
            coordinator.command_decide(arguments, now=now)
        with open(os.path.join(out, "plan.json"), encoding="utf-8") as file:
            return json.load(file), out

    def test_a_step_that_a_limit_stopped_gets_its_work_back(self):
        fix = dict(REVIEW, action="fix")
        plan_, _ = self.decide(fix)
        self.assertNotIn("unfinished", plan_)
        self.assertIn("unfinished=\nunfinished_from=\n", self.outputs())
        stopped = coordinator.log_line(
            plan_, "usage-limit", run={"run": 77, "attempt": 1}, report={},
            after=None)
        self.write("state/runs.jsonl", json.dumps(stopped) + "\n")
        plan_, _ = self.decide(fix, now=MONDAY_1500 +
                               datetime.timedelta(hours=6))
        self.assertEqual((plan_["agent"], plan_["unfinished"]),
                         ("auto-fix", 77))
        self.assertIn("unfinished=77\nunfinished_from=unfinished\n",
                      self.outputs())
        self.write("state/runs.jsonl", json.dumps(dict(stopped, slot=2)))
        self.decide(fix, now=MONDAY_1500 + datetime.timedelta(hours=6))
        self.assertIn("unfinished=77\nunfinished_from=unfinished-2\n",
                      self.outputs())
        self.assertEqual(coordinator.log_line(
            plan_, "success", run={}, report={}, after=None)["unfinished"],
                         77)

    def test_code_review_reads_the_head_beside_a_first_review(self):
        def second():
            """(the output, the brief for the job, the review agent's)."""
            texts = []
            for name in ("second-review.md", "brief.md"):
                path = os.path.join(self.root, "plan", name)
                texts.append(coordinator.read_text(path))
                if os.path.exists(path):
                    os.remove(path)
            [head] = [line for line in self.outputs().split("\n")
                      if line.startswith("second_review=")][-1:]
            return head.removeprefix("second_review="), *texts
        rule = coordinator.second_review.RULE
        self.beside.return_value = "Review it."
        plan_, _ = self.decide(REVIEW)
        self.assertEqual(plan_["second_review"], "b" * 40)
        head, asked, brief = second()
        self.assertEqual((head, asked), ("b" * 40, "Review it."))
        self.assertIn(rule, brief)
        self.assertIn('second_review_schema={"type":"object"',
                      self.outputs())
        # Not when GitHub gives no pull request, and only for that step.
        for step, says, switch in (
                (REVIEW, None, ""), (REVIEW, "Review it.", "off"),
                (dict(REVIEW, round=2), "Review it.", ""),
                (dict(REVIEW, action="final-check"), "Review it.", ""),
                (dict(REVIEW, action="fix"), "Review it.", ""),
                (dict(REVIEW, branch="cases/1"), "Review it.", "")):
            with self.subTest(step=step, says=says, switch=switch), \
                    unittest.mock.patch.dict(os.environ,
                                             {"SECOND_REVIEW": switch}):
                self.beside.return_value = says
                plan_, _ = self.decide(step)
                self.assertNotIn("second_review", plan_)
                head, asked, brief = second()
                self.assertEqual((head, asked), ("", ""))
                self.assertNotIn(rule, brief)

    def test_code_review_reads_what_the_second_agent_reviews(self):
        self.beside.return_value = "Review it."
        fix = dict(REVIEW, action="fix", pr=42)
        self.decide([fix, REVIEW])
        self.assertIn(f"second_review={'b' * 40}\n", self.outputs())
        for name, asked in (("brief.md", False), ("brief-2.md", True)):
            brief = coordinator.read_text(
                os.path.join(self.root, "plan", name))
            self.assertIs(coordinator.second_review.RULE in brief, asked)

    def test_a_push_hands_an_agents_step_to_a_dispatched_run(self):
        # claude-code-action refuses a push event, so the run takes no
        # agent's step and starts a run that can.
        with unittest.mock.patch.dict(os.environ, {"EVENT": "push"}):
            plan_, out = self.decide(REVIEW)
        self.assertIsNone(plan_["agent"])
        self.assertTrue(plan_["relayed"])
        self.assertIn("refuses the event", plan_["why"])
        self.assertIn("run=false\n", self.outputs())
        self.assertFalse(os.path.exists(os.path.join(out, "brief.md")))
        self.assertTrue(coordinator.should_chain(plan_, "none", None))
        self.assertEqual(coordinator.classify(plan_, "skipped", False, None),
                         "none")
        plan_["mode"] = "dry-run"
        self.assertFalse(coordinator.should_chain(plan_, "none", None))

    def test_a_push_relays_both_agents_steps(self):
        # The second slot is relayed too: Decide writes empty outputs for
        # it, so neither Agent job starts on the push.
        fix = {"action": "fix", "pr": 179, "reason": "round 1"}
        with unittest.mock.patch.dict(os.environ, {"EVENT": "push"}):
            plan_, out = self.decide([REVIEW, fix])
        with open(os.path.join(out, "plan-2.json"), encoding="utf-8") as file:
            plan_2 = json.load(file)
        self.assertIsNone(plan_["agent"])
        self.assertIsNone(plan_2["agent"])
        self.assertTrue(plan_2["relayed"])
        outputs = self.outputs()
        for line in ("run=false\n", "run_2=false\n", "agent_2=\n",
                     "branch_2=\n"):
            self.assertIn(line, outputs)
        for name in ("brief.md", "brief-2.md"):
            self.assertFalse(os.path.exists(os.path.join(out, name)))
        self.assertTrue(coordinator.should_chain(plan_, "none", None))

    def test_a_waiting_find_takes_the_next_implementation_run(self):
        find = {"id": "eval-7-candidate-t-1", "task": "t",
                "target": "instructions/collections", "measured_pct": 10.7,
                "change": "a digit table",
                "patch": "eval-7-candidate-t-1.diff"}
        with unittest.mock.patch.dict(os.environ, {"KIND": "scheduled"}), \
                unittest.mock.patch.object(coordinator, "gather_finds",
                                           return_value=[find]):
            plan_, out = self.decide(IMPLEMENT)
        # The first turn is a feature's; the find takes it.
        self.assertEqual(plan_["focus"], "performance")
        self.assertIn("a real gain an evaluation found", plan_["why"])
        self.assertEqual(plan_["finds"], [find])
        with open(os.path.join(out, "brief.md"), encoding="utf-8") as file:
            text = file.read()
        self.assertIn("## This run's focus: performance", text)
        self.assertIn("## Real gains the evaluations found", text)
        with unittest.mock.patch.dict(os.environ, {"KIND": "scheduled"}), \
                unittest.mock.patch.object(coordinator, "gather_finds",
                                           return_value=[]):
            plan_, _ = self.decide(IMPLEMENT)
        self.assertEqual(plan_["focus"], "feature")

    def test_a_find_tried_before_leaves_the_feature_turn(self):
        find = {"id": "eval-7-candidate-t-1", "task": "t",
                "target": "instructions/collections", "measured_pct": 10.7,
                "change": "a digit table",
                "patch": "eval-7-candidate-t-1.diff"}
        other = dict(find, id="eval-8-candidate-u-1", measured_pct=3.4,
                     patch="eval-8-candidate-u-1.diff")
        # Days back, so the day's scheduled run and caps stay out of it.
        older = MONDAY_1500 - datetime.timedelta(days=3)
        earlier = MONDAY_1500 - datetime.timedelta(days=2)
        tried = record(earlier, action="implement", agent="auto-implement",
                       focus="performance", attempted_finds=[find["id"]])
        os.makedirs(os.path.join(self.root, "state"), exist_ok=True)

        def decide(log, found, second=False):
            self.write("state/runs.jsonl",
                       "".join(json.dumps(line) + "\n" for line in log))
            # Exercise the real ranking and cutoff with a saved result list.
            rest = unittest.mock.Mock()
            rest.get.side_effect = [
                [], {"workflow_runs": [{"id": 1,
                                        "created_at": older.isoformat()}]},
                {"artifacts": [{"id": 2, "name": "finds"}]}]
            entries = [(item, "+++ b/server/reply.cpp\n") for item in found]
            with unittest.mock.patch.dict(os.environ, {"KIND": "scheduled"}), \
                    unittest.mock.patch.object(coordinator, "Rest",
                                               return_value=rest), \
                    unittest.mock.patch.object(coordinator, "gather_finds",
                                               self.gather_finds), \
                    unittest.mock.patch.object(coordinator.handoff,
                                               "read_artifact",
                                               return_value=entries):
                plan_, out = self.decide([REVIEW, IMPLEMENT] if second
                                         else IMPLEMENT)
            if second:
                self.assertEqual(plan_["agent"], "auto-review")
                with open(os.path.join(out, "plan-2.json"),
                          encoding="utf-8") as file:
                    plan_ = json.load(file)
                self.assertEqual(plan_["slot"], 2)
            brief = "brief-2.md" if second else "brief.md"
            with open(os.path.join(out, brief), encoding="utf-8") as file:
                return plan_, file.read()

        # A previously tried find leaves the next feature turn alone.
        plan_, text = decide([tried], [find])
        self.assertEqual(plan_["focus"], "feature")
        self.assertNotIn("a real gain", plan_["why"])
        self.assertNotIn("finds", plan_)
        self.assertNotIn("## Real gains the evaluations found", text)
        self.assertIn("## This run's focus: a Redis feature", text)
        # A new find takes the feature turn and is first in the brief.
        for second in (False, True):
            plan_, text = decide([tried], [find, other], second)
            self.assertEqual(plan_["focus"], "performance")
            self.assertEqual(plan_["finds"], [other, find])
            self.assertLess(text.index(other["id"]), text.index(find["id"]))
            self.assertIn("attempted_finds", text)
            self.assertIn("attempted_finds", coordinator.report_schema(plan_)["required"])
        # Untried results must rank before the three-patch cutoff, too.
        larger = [dict(find, id=f"eval-{i}-t", patch=f"eval-{i}-t.diff")
                  for i in range(coordinator.handoff.LIMIT)]
        previous = dict(tried, attempted_finds=[row["id"] for row in larger])
        plan_, _ = decide([previous], [*larger, other])
        self.assertEqual(plan_["finds"], [other, *larger[:-1]])
        # A missing report or a failed start cannot spend priority.
        for outcome in ("failure", "success"):
            before = dict(tried, outcome=outcome, finds=[find["id"]])
            del before["attempted_finds"]
            plan_, _ = decide([before], [find])
            self.assertEqual(plan_["focus"], "performance")
        # A performance turn still lists the one tried before.
        feature = record(earlier, action="implement", agent="auto-implement",
                         focus="feature")
        plan_, text = decide([dict(tried, time=older.isoformat()), feature],
                             [find, other])
        self.assertEqual(plan_["focus"], "performance")
        self.assertEqual(plan_["finds"], [find, other])
        self.assertIn(f"`{find['id']}`", text)

    def test_decide_writes_the_plan_brief_and_outputs(self):
        plan_, out = self.decide(REVIEW)
        self.assertEqual(plan_["agent"], "auto-review")
        self.assertEqual(plan_["branch"], "feature")
        with open(os.path.join(out, "brief.md"), encoding="utf-8") as file:
            self.assertIn("You are the review agent", file.read())
        outputs = self.outputs()
        self.assertIn("agent=auto-review\n", outputs)
        self.assertIn("branch=feature\n", outputs)
        self.assertIn('schema={"type":"object"', outputs)
        with open(self.summary, encoding="utf-8") as file:
            self.assertIn("auto-review", file.read())

    def test_decide_and_record_carry_the_owners_retry(self):
        key = coordinator.step_key("review", 175, "b" * 40, 1)
        state = os.path.join(self.root, "state")
        os.makedirs(state, exist_ok=True)
        # Two days back, so the day's cap on failed agents stays out of it.
        earlier = MONDAY_1500 - datetime.timedelta(days=2)
        self.write("state/runs.jsonl", "".join(
            json.dumps(record(earlier, key=key, pr=175, head="b" * 40,
                              outcome="no-progress",
                              needs_owner=index == 2)) + "\n"
            for index in range(3)))
        self.assertIsNone(self.decide(REVIEW)[0]["agent"])
        with unittest.mock.patch.dict(os.environ, {"RETRY": "#175"}):
            plan_, _ = self.decide(REVIEW)
        self.assertEqual((plan_["agent"], plan_["retry"]),
                         ("auto-review", 175))
        line = coordinator.log_line(plan_, "success", run={"run": 1},
                                    report={}, after=None)
        self.assertEqual(line["retry"], 175)

    def test_a_pull_request_at_its_cap_does_not_hold_up_the_others(self):
        cap = coordinator.DAILY_AGENT_CAP
        state = os.path.join(self.root, "state")
        os.makedirs(state, exist_ok=True)

        def spent(*prs):
            self.write("state/runs.jsonl", "".join(json.dumps(record(
                MONDAY_1500 - datetime.timedelta(hours=1), ref="main",
                agent="auto-fix", action="fix", pr=pr, key=f"{pr} {n}"))
                + "\n" for pr in prs for n in range(cap)))

        fix = {"action": "fix", "pr": 228, "reason": "round 1"}
        later = {"action": "review", "pr": 229, "round": 1, "reason": "r"}
        with unittest.mock.patch.object(
                coordinator, "pull_facts",
                return_value=("e" * 40, "feature", [])):
            spent(228)
            plan_, out = self.decide([fix, REVIEW, later])
            self.assertEqual((plan_["agent"], plan_["pr"], plan_["capped"]),
                             ("auto-review", REVIEW["pr"], [228]))
            self.assertFalse(os.path.exists(os.path.join(out,
                                                         "plan-2.json")))
            with open(self.summary, encoding="utf-8") as file:
                self.assertIn(f"| Waits for tomorrow | #228, at {cap} "
                              "agents today |", file.read())
            # A step that waits keeps its place.
            waits = {"action": "none", "pr": 230, "reason": "CI reruns"}
            plan_, _ = self.decide([fix, waits, later])
            self.assertEqual((plan_["agent"], plan_["pr"]), (None, 230))
            # With nothing else due, the run says why nothing starts.
            spent(228, 229)
            plan_, _ = self.decide([fix, later])
            self.assertEqual((plan_["agent"], plan_["pr"], plan_["capped"]),
                             (None, 228, []))
            self.assertIn("agents worked on #228 today", plan_["why"])
            # A benchmark run needs no agent, so it still starts.
            plan_, _ = self.decide([dict(fix, dispatch="benchmark"), later])
            self.assertEqual(plan_["dispatch"], 228)

    def test_the_retry_label_releases_a_held_pull_request(self):
        key = coordinator.step_key("review", 175, "b" * 40, 1)
        earlier = MONDAY_1500 - datetime.timedelta(days=2)
        os.makedirs(os.path.join(self.root, "state"), exist_ok=True)
        self.write("state/runs.jsonl", "".join(
            json.dumps(record(earlier, key=key, pr=175, head="b" * 40,
                              outcome="no-progress",
                              needs_owner=index == 2)) + "\n"
            for index in range(3)))
        self.assertIsNone(self.decide(REVIEW)[0]["agent"])
        self.labeled.return_value = 175
        plan_, _ = self.decide(REVIEW)
        self.assertEqual((plan_["agent"], plan_["retry"],
                          plan_["retry_label"]), ("auto-review", 175, 175))
        line, _ = self.record(plan_, REVIEW, AGENT_RESULT="success")
        self.assertEqual(line["retry"], 175)
        self.assertIn("retry_label=175\n", self.outputs())

    def test_the_released_pull_request_goes_first(self):
        # Behind another one's step, the release was used up for nothing:
        # that step met the week's pace, and the label came off (#230).
        first = {"action": "fix", "pr": 227, "reason": "round 1"}
        ahead = unittest.mock.patch.object(
            coordinator, "weekly_reading",
            return_value=(0.9, int((MONDAY_1500 + datetime.timedelta(
                days=6)).timestamp())))
        with ahead:
            plan_, _ = self.decide([first, REVIEW])
            self.assertEqual((plan_["agent"], plan_["pr"]), (None, 227))
            self.assertIn("weekly quota pace", plan_["why"])
            self.labeled.return_value = REVIEW["pr"]
            plan_, _ = self.decide([first, REVIEW])
            self.assertEqual((plan_["agent"], plan_["pr"]),
                             ("auto-review", REVIEW["pr"]))
            # With no step due on it, the queue keeps its order.
            idle = dict(REVIEW, action="none")
            plan_, _ = self.decide([first, idle])
            self.assertEqual((plan_["agent"], plan_["pr"]), (None, 227))

    def test_a_release_looks_past_the_first_steps(self):
        # Behind more steps than a run otherwise asks for, the released
        # one was never in the list.
        queue = [{"action": "fix", "pr": pr, "reason": "round 1"}
                 for pr in range(220, 225)] + [REVIEW]
        with unittest.mock.patch.object(
                coordinator, "next_decisions",
                side_effect=lambda *_, count, **__: (queue[:count], False)):
            self.assertEqual(self.decide(REVIEW)[0]["pr"], 220)
            self.labeled.return_value = REVIEW["pr"]
            self.assertEqual(self.decide(REVIEW)[0]["pr"], REVIEW["pr"])

    def test_a_released_merge_waits_for_mains_ci_fix(self):
        # Merging a red main would bring its failure into the branch.
        repair = {"action": "fix-ci", "pr": None, "reason": "main is red",
                  "fix_branch": "auto/fix-ci-aaaaaaa"}
        merge = {"action": "fix", "pr": 175, "reason": "conflicts",
                 "merge": {"branch": "main"}}
        self.labeled.return_value = 175
        plan_, _ = self.decide([repair, merge])
        self.assertEqual((plan_["agent"], plan_["action"], plan_["pr"]),
                         ("auto-fix", "fix-ci", None))
        # The label stays on for a later run, and nothing logs a release.
        self.assertEqual((plan_["retry"], plan_["retry_label"]),
                         (None, None))
        # The retry input cannot wait, so its hold is released now.
        with unittest.mock.patch.dict(os.environ, {"RETRY": "175"}):
            plan_, _ = self.decide([repair, merge])
        self.assertEqual((plan_["action"], plan_["retry"]), ("fix-ci", 175))
        # Any other step on it goes first, and so does its merge ahead of
        # another pull request's CI fix.
        for steps in ([repair, REVIEW], [dict(repair, pr=227), merge]):
            plan_, _ = self.decide(steps)
            self.assertEqual((plan_["pr"], plan_["retry_label"]), (175, 175))

    def test_a_hold_stays_while_the_release_waits(self):
        # The improvement's settle step counted as released, went ahead of
        # main's fix-ci, and was held again with the label still on: no
        # agent started, in that run or any later one.
        head = "b" * 40
        settle = {"action": "settle", "pr": 240, "reason": "", "draft": True,
                  "head": head}
        repair = {"action": "fix-ci", "pr": None, "reason": "main is red",
                  "fix_branch": "auto/fix-ci-aaaaaaa"}
        merge = {"action": "fix", "pr": 240, "reason": "conflicts",
                 "branch": "improve/2026-12-20-41",
                 "merge": {"branch": "main"}}
        tried = dict(action="settle", pr=240, head=head, agent="auto-fix",
                     key=coordinator.step_key("settle", 240, head))
        yesterday = MONDAY_1500 - datetime.timedelta(days=1)
        os.makedirs(os.path.join(self.root, "state"))
        self.write("state/runs.jsonl", "".join(
            json.dumps(line) + "\n" for line in
            [record(yesterday, outcome="no-progress", **tried)] *
            coordinator.STEP_ATTEMPTS +
            [record(yesterday, outcome="none",
                    **dict(tried, agent=None, needs_owner=True))]))
        self.labeled.return_value = 240
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            self.evals.return_value = (self.improvement(settle), "#240: x")
            plan_, _ = self.decide([repair, merge])
            self.assertEqual((plan_["agent"], plan_["action"], plan_["pr"]),
                             ("auto-fix", "fix-ci", None))
            self.assertIsNone(plan_["retry_label"])
            # With main repaired, the release goes to the merge.
            self.evals.return_value = (self.improvement(settle), "#240: x")
            plan_, _ = self.decide([merge])
        self.assertEqual((plan_["agent"], plan_["action"],
                          plan_["retry_label"]), ("auto-fix", "fix", 240))

    def test_a_push_leaves_the_release_to_the_run_it_dispatches(self):
        # The push run starts no agent, so taking the label off there
        # would leave the dispatched run at the week's pace.
        reset = int((MONDAY_1500 + datetime.timedelta(days=6)).timestamp())
        self.weekly.return_value = (0.9, reset)
        self.labeled.return_value = 175
        with unittest.mock.patch.dict(os.environ, {"EVENT": "push"}):
            plan_, _ = self.decide(REVIEW)
        self.assertTrue(plan_["relayed"])
        line, _ = self.record(plan_, REVIEW, AGENT_RESULT="skipped")
        self.assertNotIn("retry", line)
        self.assertIn("retry_label=\n", self.outputs())
        self.assertIn("chain=true\n", self.outputs())
        with unittest.mock.patch.dict(os.environ,
                                      {"EVENT": "workflow_dispatch"}):
            plan_, _ = self.decide(REVIEW)
        self.assertEqual((plan_["agent"], plan_["retry_label"]),
                         ("auto-review", 175))

    def test_the_label_waits_for_main_and_for_a_run_that_is_not_smoke(
            self):
        self.labeled.return_value = 175
        for environment in ({"KIND": "smoke"}, {"REF": "feature"},
                            {"AUTO_RESEARCH_MODE": "off"}):
            self.labeled.reset_mock()
            with unittest.mock.patch.dict(os.environ, environment):
                plan_, _ = self.decide(REVIEW)
            self.labeled.assert_not_called()
            self.assertIsNone(plan_["retry_label"], environment)
        # A retry input is honored first, and the label stays for later.
        self.labeled.reset_mock()
        with unittest.mock.patch.dict(os.environ, {"RETRY": "179"}):
            plan_, _ = self.decide(REVIEW)
        self.labeled.assert_not_called()
        self.assertEqual((plan_["retry"], plan_["retry_label"]), (179, None))

    def test_a_retry_that_is_not_a_number_or_comes_with_smoke_is_refused(
            self):
        key = coordinator.step_key("review", 175, "b" * 40, 1)
        hold = record(MONDAY_1500 - datetime.timedelta(days=2), key=key,
                      pr=175, head="b" * 40, needs_owner=True)
        os.makedirs(os.path.join(self.root, "state"), exist_ok=True)
        self.write("state/runs.jsonl", json.dumps(hold) + "\n")
        with unittest.mock.patch.dict(os.environ, {"RETRY": "175; rm"}):
            plan_, _ = self.decide(REVIEW)
        self.assertIsNone(plan_["agent"])
        self.assertIsNone(plan_["retry"])
        self.assertIn("must be a pull request number", plan_["why"])
        with unittest.mock.patch.dict(os.environ, {"RETRY": "175",
                                                   "KIND": "smoke"}):
            plan_, _ = self.decide(REVIEW)
        self.assertIsNone(plan_["agent"])
        self.assertIn("cannot release a hold", plan_["why"])
        # The refused run logs no retry, so the next run still skips #175.
        line = coordinator.log_line(plan_, "none", run={"run": 1},
                                    report={}, after=None)
        self.assertNotIn("retry", line)
        self.assertEqual(coordinator.held_prs([hold, line]),
                         ["175@bbbbbbbbbbbb"])

    def test_record_logs_whether_the_notice_was_delivered(self):
        with unittest.mock.patch.object(
                coordinator, "pull_facts",
                return_value=("b" * 40, "auto/x", ["scripts/measure/"])):
            plan_, _ = self.decide(REVIEW)
        line, out = self.record(plan_, REVIEW, AGENT_RESULT="skipped")
        self.assertEqual((line["notice_key"], line["notice_pr"]),
                         (plan_["key"], 175))
        into = os.path.join(self.root, "branch")
        os.makedirs(into)
        arguments = coordinator.main.__globals__["argparse"].Namespace(
            into=into, record=out)
        coordinator.command_append(arguments, now=MONDAY_1500)
        with open(os.path.join(out, "notice-sent"), "w",
                  encoding="utf-8"):
            pass
        coordinator.command_append(arguments, now=MONDAY_1500)
        with open(os.path.join(into, "runs.jsonl"), encoding="utf-8") as f:
            sent = [json.loads(entry).get("notice_sent") for entry in f]
        self.assertEqual(sent, [None, True])

    def test_a_run_sends_an_earlier_runs_undelivered_notice(self):
        key = coordinator.step_key("fix", 179, "d" * 40)
        hold = record(MONDAY_1500 - datetime.timedelta(days=2), key=key,
                      pr=179, head="d" * 40, action="fix", why="held",
                      needs_owner=True, notice_key=key, notice_pr=179)
        os.makedirs(os.path.join(self.root, "state"), exist_ok=True)
        self.write("state/runs.jsonl", json.dumps(hold) + "\n")
        plan_, _ = self.decide(REVIEW)
        self.assertEqual(plan_["agent"], "auto-review")
        self.assertEqual(plan_["notice_pending"]["pr"], 179)
        line, out = self.record(plan_, REVIEW, AGENT_RESULT="success")
        self.assertIn("notify_pr=179\n", self.outputs())
        self.assertEqual(line["notice_key"], key)
        with open(os.path.join(out, "notify.md"), encoding="utf-8") as file:
            self.assertIn("`auto-research-retry`", file.read())

    def test_a_feature_test_on_a_branch_is_logged_with_its_branch(self):
        with unittest.mock.patch.dict(os.environ, {"REF": "my-feature"}):
            plan_, _ = self.decide(REVIEW)
            self.assertEqual(plan_["ref"], "my-feature")
            line, _ = self.record(plan_, {"action": "fix", "pr": 175},
                                  AGENT_RESULT="success", REPORT="")
        self.assertEqual(line["ref"], "my-feature")

    def test_decide_asks_record_to_start_a_benchmark_run_only_when_live(
            self):
        step = {"action": "fix", "pr": 179, "dispatch": "benchmark",
                "reason": "dispatch a full run for the head"}
        self.decide(step)
        self.assertIn("dispatch_pr=179\n", self.outputs())
        self.assertIn("run=false\n", self.outputs())
        os.remove(self.output)
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTO_RESEARCH_MODE": "dry-run"}):
            self.decide(step)
        self.assertIn("dispatch_pr=\n", self.outputs())

    def test_an_agent_that_leaves_a_benchmark_run_moved_its_step_on(self):
        # Its head is the same, so the step's key was the same too, and
        # #298's fix agent, which had found no slowdown, "made no progress"
        # three times: no agent started for the rest of the day.
        fix = {"action": "fix", "pr": 175, "reason": "the benchmark verdict "
               "is regression: find out why"}
        again = dict(fix, dispatch="benchmark", no_slowdown=True)
        plan_, _ = self.decide(fix)
        self.assertEqual(plan_["agent"], "auto-fix")
        line, _ = self.record(plan_, again, AGENT_RESULT="success", REPORT="")
        self.assertEqual(line["outcome"], "success")
        # The next run starts at once, and it starts the benchmark.
        self.assertIn("chain=true\n", self.outputs())
        self.write("state/runs.jsonl", json.dumps(line) + "\n")
        plan_, _ = self.decide(again)
        self.assertEqual(plan_["dispatch"], 175)
        # Without the comment the same step is still due.
        plan_, _ = self.decide(fix)
        line, _ = self.record(plan_, fix, AGENT_RESULT="success", REPORT="")
        self.assertEqual(line["outcome"], "no-progress")

    def test_benchmark_behind_a_paused_review_keeps_scheduled_turn(self):
        reset = SUNDAY_0107 + datetime.timedelta(hours=4)
        limited = record(SUNDAY_0107, outcome="usage-limit",
                         usage_reset=int(reset.timestamp()))
        os.makedirs(os.path.join(self.root, "state"))
        self.write("state/runs.jsonl", limited)
        step = {"action": "fix", "pr": 179, "dispatch": "benchmark"}
        with unittest.mock.patch.dict(os.environ, {"EVENT": "schedule"}):
            for steps in ([REVIEW, step], [step, REVIEW]):
                plan_, _ = self.decide(steps, now=SUNDAY_0107)
                self.assertEqual(plan_["kind"], "scheduled")
                self.assertEqual(plan_["dispatch"], 179)
                self.assertIsNone(plan_["agent"])
                line, _ = self.record(plan_, {}, DISPATCHED="success")
                self.assertEqual(line["outcome"], "dispatched")
                self.assertTrue(line["paused"])
                self.assertTrue(coordinator.scheduled_due(reset, [limited, line]))
            plan_, _ = self.decide([REVIEW, step], now=reset)
            self.assertEqual(plan_["agent"], "auto-review")
            self.assertNotIn("dispatch", plan_)

    def test_decide_holds_an_agent_for_the_weeks_pace(self):
        opened = MONDAY_1500 - datetime.timedelta(hours=12)
        reset = int((opened + datetime.timedelta(days=7)).timestamp())
        self.weekly.return_value = (0.3, reset)
        # Nothing is due, the nits neither: no reading is fetched.
        with unittest.mock.patch.object(coordinator.nits, "due",
                                        return_value=False):
            self.decide({"action": "none", "reason": "waiting"})
        self.weekly.assert_not_called()
        plan_, out = self.decide(REVIEW)
        self.weekly.assert_called_once()
        self.assertIsNone(plan_["agent"])
        self.assertIn("weekly quota pace: 30%", plan_["why"])
        self.assertTrue(plan_["paused"])
        # 30% of the quota is an even pace after an eighth of the week.
        back = int((opened + datetime.timedelta(days=7) / 8).timestamp())
        self.assertEqual(plan_["quota_back"], back)
        self.assertIn("run=false\n", self.outputs())
        self.assertFalse(os.path.exists(os.path.join(out, "brief.md")))
        with open(self.summary, encoding="utf-8") as file:
            self.assertIn("| Week's quota | 30% used, resets 2026-12-21 "
                          "03:00 (Asia/Tokyo) |", file.read())
        line, _ = self.record(plan_, {})
        self.assertIn(f"quota_back={back}\n", self.outputs())
        self.assertEqual(line["outcome"], "quota-wait")
        self.assertEqual(line["weekly"], {"used": 0.3, "reset": reset})
        self.assertEqual(coordinator.alert(plan_, "quota-wait")[0], "")
        # Under the pace the agent starts, and its line keeps the reading.
        self.weekly.return_value = (0.25, reset)
        plan_, out = self.decide(REVIEW)
        self.assertEqual(plan_["agent"], "auto-review")
        self.assertIsNone(plan_["quota_back"])
        self.assertTrue(os.path.exists(os.path.join(out, "brief.md")))
        line, _ = self.record(
            plan_, {"action": "fix", "pr": 175, "reason": "round 1"},
            AGENT_RESULT="success", REPORT=json.dumps({"done": True}))
        self.assertEqual(line["outcome"], "success")
        self.assertEqual(line["weekly"], {"used": 0.25, "reset": reset})

    def test_a_step_that_was_refused_goes_on_ahead_of_the_pace(self):
        opened = MONDAY_1500 - datetime.timedelta(hours=12)
        self.weekly.return_value = (0.3, int((
            opened + datetime.timedelta(days=7)).timestamp()))
        os.makedirs(os.path.join(self.root, "state"))
        refused = record(MONDAY_1500, action="review", pr=175,
                         agent="auto-review", outcome="refused")
        for line, agent in (
                (refused, "auto-review"), (dict(refused, pr=179), None),
                (dict(refused, action="fix"), None),
                (dict(refused, outcome="success"), None)):
            self.write("state/runs.jsonl", line)
            self.assertEqual(self.decide(REVIEW)[0]["agent"], agent, line)
        # A run that only waited since does not end that.
        waited = dict(refused, agent=None, outcome="none")
        self.write("state/runs.jsonl", "".join(
            json.dumps(line) + "\n" for line in (refused, waited)))
        self.assertEqual(self.decide(REVIEW)[0]["agent"], "auto-review")

    def test_a_later_agent_on_the_pull_request_ends_a_refusal(self):
        fix = record(MONDAY_1500, action="fix", pr=179, agent="auto-fix",
                     outcome="refused", loop="review")
        review = dict(fix, action="review", agent="auto-review",
                      outcome="success")
        idea = dict(fix, action="implement", pr=None, agent="auto-research",
                    loop="research")
        for later, goes_on in (
                ([], True), ([dict(review, pr=175)], True), ([idea], True),
                ([dict(fix, agent=None, outcome="none")], True),
                ([review], False), ([dict(review, outcome="failure")], False),
                ([dict(fix, action="ready", outcome="success")], False),
                ([review, fix], True)):
            self.assertEqual(("fix", 179) in coordinator.refused_steps(
                [fix, *later]), goes_on, later)
        # The review loop's repair of main is not the research loop's turn.
        repair = dict(fix, action="fix-ci", pr=None, outcome="success")
        self.assertEqual(coordinator.refused_steps([idea, repair]),
                         {("implement", None)})

    def test_a_refused_step_goes_before_those_that_wait_for_the_pace(self):
        opened = MONDAY_1500 - datetime.timedelta(hours=12)
        reset = int((opened + datetime.timedelta(days=7)).timestamp())
        os.makedirs(os.path.join(self.root, "state"))
        self.write("state/runs.jsonl", record(
            MONDAY_1500, action="fix", pr=179, agent="auto-fix",
            outcome="refused"))
        fix = {"action": "fix", "pr": 179, "reason": "round 1"}
        merge = dict(fix, merge={"branch": "main"})
        main_ci = {"action": "fix-ci", "pr": None, "reason": "main fails"}
        self.weekly.return_value = (0.3, reset)
        for steps, pr, agent in (
                ([REVIEW, fix], 179, "auto-fix"),
                ([fix, REVIEW], 179, "auto-fix"),
                ([REVIEW, dict(fix, action="close")], 175, None),
                # main's own CI fix comes before a merge of main, and a
                # phase needs green CI on main.
                ([main_ci, merge], None, "auto-fix"),
                ([REVIEW, main_ci], None, "auto-fix")):
            plan_, _ = self.decide(steps)
            self.assertEqual((plan_["pr"], plan_["agent"]), (pr, agent))
        # Below the pace every step has its own turn.
        self.weekly.return_value = (0.25, reset)
        self.assertEqual(self.decide([REVIEW, fix])[0]["pr"], 175)

    def test_what_an_approved_design_needs_goes_ahead_of_the_pace(self):
        opened = MONDAY_1500 - datetime.timedelta(hours=12)
        reset = int((opened + datetime.timedelta(days=7)).timestamp())
        building = {**IMPLEMENT, "phase": PHASE}
        for step, branch, used, agent in (
                # Up to its share of the week, a phase is built.
                (building, None, 0.79, "auto-research"),
                (building, None, 0.8, None),
                # What it opened is reviewed and fixed with the rest.
                (REVIEW, "auto/phase-pub-sub-1-42", 0.99, "auto-review"),
                (dict(REVIEW, action="fix"), "auto/phase-pub-sub-1-42", 0.99,
                 "auto-fix"),
                (REVIEW, "auto/phase-pub-sub-1-42", 1, None),
                # No phase starts while main's CI fails.
                ({"action": "fix-ci", "pr": None}, None, 0.99, "auto-fix"),
                (REVIEW, "auto/fix-ci-abc1234", 0.99, "auto-review"),
                # All else waits for the pace, a design under review too.
                (IMPLEMENT, None, 0.3, None), (IMPROVE, None, 0.3, None),
                (REVIEW, "feature", 0.3, None),
                (dict(REVIEW, action="fix-ci"), "feature", 0.3, None),
                (dict(REVIEW, design=True), "auto/design-2026-12-14-7", 0.3,
                 None)):
            planned = make_plan(step, kind="scheduled", pr_branch=branch,
                                weekly=lambda used=used: (used, reset))
            self.assertEqual(planned["agent"], agent, (step, branch, used))
            self.assertEqual("quota_wait" in planned, agent is None)

    def test_a_phase_s_pull_request_goes_before_those_that_wait(self):
        opened = MONDAY_1500 - datetime.timedelta(hours=12)
        reset = int((opened + datetime.timedelta(days=7)).timestamp())
        phase = dict(REVIEW, pr=301, branch="auto/phase-pub-sub-1-42")
        fix = {"action": "fix", "pr": 179, "reason": "round 1"}
        facts = {175: "feature", 179: "other", 301: phase["branch"]}
        with unittest.mock.patch.object(
                coordinator, "pull_facts", side_effect=lambda rest, name, pr: (
                    "b" * 40, facts[pr], [])):
            self.weekly.return_value = (0.3, reset)
            plan_, _ = self.decide([REVIEW, fix, phase])
            self.assertEqual((plan_["pr"], plan_["agent"]),
                             (301, "auto-review"))
            # The one beside it waits, unless it is the phase's own.
            self.assertIn("run_2=false\n", self.outputs())
            os.remove(self.output)
            released = dict(fix, pr=179)
            self.labeled.return_value = 179
            plan_, _ = self.decide([released, phase])
            self.assertEqual((plan_["pr"], plan_["agent"]), (179, "auto-fix"))
            self.assertIn("run_2=true\n", self.outputs())
            os.remove(self.output)
            # Under the pace every step has its own turn.
            self.labeled.return_value = None
            self.weekly.return_value = (0.25, reset)
            self.assertEqual(self.decide([REVIEW, phase])[0]["pr"], 175)

    def test_a_phase_s_pull_request_is_looked_for_in_the_whole_queue(self):
        for left, count in ((True, coordinator.ALL_STEPS),
                            (False, coordinator.ALTERNATIVES)):
            with unittest.mock.patch.object(
                    coordinator.designs, "phases_left", return_value=left), \
                    unittest.mock.patch.object(
                        coordinator, "next_decisions",
                        return_value=([dict(REVIEW)], False)) as steps:
                self.decide(REVIEW)
            self.assertEqual(steps.call_args.kwargs["count"], count)

    @unittest.mock.patch.object(coordinator.designs, "phases_left",
                                unittest.mock.Mock(return_value=False))
    def test_a_refused_step_is_looked_for_in_the_whole_queue(self):
        for outcome, count in (("success", coordinator.ALTERNATIVES),
                               ("refused", coordinator.ALL_STEPS)):
            os.makedirs(os.path.join(self.root, "state"), exist_ok=True)
            self.write("state/runs.jsonl", record(
                MONDAY_1500, action="fix", pr=179, agent="auto-fix",
                outcome=outcome))
            with unittest.mock.patch.object(
                    coordinator, "next_decisions",
                    return_value=([dict(REVIEW)], False)) as steps:
                self.decide(REVIEW)
            self.assertEqual(steps.call_args.kwargs["count"], count)

    def test_the_label_stays_on_for_the_run_after_a_refusal(self):
        fix = {"action": "fix", "pr": 175, "reason": "round 1"}
        plan_ = dict(self.decide(fix)[0], retry_label=175)
        for refused, label in (("true", "\n"), ("", "175\n")):
            self.record(plan_, fix, AGENT_RESULT="success", REFUSED=refused)
            self.assertIn(f"retry_label={label}", self.outputs())
            os.remove(self.output)

    def test_a_released_pull_request_starts_alone_ahead_of_the_pace(self):
        opened = MONDAY_1500 - datetime.timedelta(hours=12)
        reset = int((opened + datetime.timedelta(days=7)).timestamp())
        fix = {"action": "fix", "pr": 179, "reason": "round 1"}
        second = os.path.join(self.root, "plan", "plan-2.json")
        self.weekly.return_value = (0.3, reset)
        with unittest.mock.patch.dict(os.environ, {"RETRY": "175"}):
            plan_, _ = self.decide([REVIEW, fix])
        self.assertEqual(plan_["agent"], "auto-review")
        self.assertNotIn("weekly", plan_)
        self.assertTrue(plan_["paused"])
        self.assertFalse(os.path.exists(second))
        self.assertIn("run_2=false\n", self.outputs())
        self.weekly.assert_called_once()
        # Under the pace the agent beside it starts too, on one reading.
        os.remove(self.output)
        self.weekly.reset_mock()
        self.weekly.return_value = (0.25, reset)
        self.decide([REVIEW, fix])
        with open(second, encoding="utf-8") as file:
            self.assertEqual(json.load(file)["pr"], 179)
        self.assertIn("run_2=true\n", self.outputs())
        self.weekly.assert_called_once()

    def test_benchmark_behind_a_review_held_for_the_pace_goes_out(self):
        opened = SUNDAY_0107 - datetime.timedelta(hours=1)
        reset = int((opened + datetime.timedelta(days=7)).timestamp())
        self.weekly.return_value = (0.5, reset)
        step = {"action": "fix", "pr": 179, "dispatch": "benchmark"}
        with unittest.mock.patch.dict(os.environ, {"EVENT": "schedule"}):
            plan_, _ = self.decide([REVIEW, step], now=SUNDAY_0107)
            self.assertEqual(plan_["kind"], "scheduled")
            self.assertEqual(plan_["dispatch"], 179)
            self.assertIsNone(plan_["agent"])
            # It needs no agent, and it does not spend the day's
            # scheduled run, which the held step still needs.
            line, _ = self.record(plan_, {}, DISPATCHED="success")
            self.assertEqual(line["outcome"], "dispatched")
            self.assertTrue(line["quota_wait"])
            # Its step went out, but Claude still waited.
            self.assertTrue(line["paused"])
            later = SUNDAY_0107 + datetime.timedelta(hours=1)
            self.assertTrue(coordinator.scheduled_due(later, [line]))

    def test_paused_review_cannot_dispatch_a_protected_alternative(self):
        limited = record(MONDAY_1500, outcome="usage-limit")
        os.makedirs(os.path.join(self.root, "state"))
        self.write("state/runs.jsonl", limited)
        step = {"action": "fix", "pr": 179, "dispatch": "benchmark"}
        facts = [("b" * 40, "review", []), ("a" * 40, "auto/x", ["judge"])]
        with unittest.mock.patch.object(coordinator, "pull_facts",
                                        side_effect=facts):
            plan_, _ = self.decide([REVIEW, step])
        self.assertTrue(plan_["quota_wait"])
        self.assertNotIn("dispatch", plan_)

    def test_decide_writes_no_brief_when_nothing_is_due(self):
        plan_, out = self.decide({"action": "none", "reason": "waiting"})
        self.assertIsNone(plan_["agent"])
        self.assertFalse(os.path.exists(os.path.join(out, "brief.md")))
        self.assertIn("agent=\n", self.outputs())

    def test_the_nits_wait_for_everything_else(self):
        none = {"action": "none", "pr": None, "reason": "nothing is due"}
        self.nits.return_value = (dict(NITS), NITS["reason"])
        for loop, step, action, asked in (
                ("review", none, "fix-nits", True),
                ("review", REVIEW, "review", False),
                ("research", none, "none", False)):
            with self.subTest(loop=loop, action=action), \
                    unittest.mock.patch.dict(os.environ,
                                             {"AUTOMATION_LOOP": loop}):
                self.nits.reset_mock()
                plan_, out = self.decide(step)
                self.assertEqual(plan_["action"], action)
                self.assertEqual(self.nits.called, asked)
        # Done this week, tried today, or while Claude waits for a limit or
        # the week's pace: GitHub is not asked.
        early = (0.9, int((MONDAY_1500 + datetime.timedelta(days=6)
                           ).timestamp()))
        for row in (record(MONDAY_1500 - datetime.timedelta(hours=1),
                           action="fix-nits", outcome="failure",
                           agent="auto-fix", nits=[5], nits_left=0),
                    record(MONDAY_1500 - datetime.timedelta(days=2),
                           action="review", outcome="success",
                           agent="auto-review"),
                    record(MONDAY_1500 - datetime.timedelta(days=2),
                           action="fix-nits", outcome="success",
                           agent="auto-fix", nits=[5], nits_left=0),
                    record(MONDAY_1500 - datetime.timedelta(hours=1),
                           action="review", outcome="usage-limit",
                           agent="auto-review", usage_reset=int(
                               (MONDAY_1500 + datetime.timedelta(
                                   hours=2)).timestamp()))):
            self.write("state/runs.jsonl", json.dumps(row) + "\n")
            self.weekly.return_value = (early if row["action"] == "review" and
                                        row["outcome"] == "success" else None)
            with self.subTest(row), unittest.mock.patch.dict(
                    os.environ, {"AUTOMATION_LOOP": "review"}):
                self.nits.reset_mock()
                self.assertEqual(self.decide(none)[0]["action"], "none")
                self.nits.assert_not_called()

    def test_why_there_are_no_nits_is_said(self):
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, _ = self.decide({"action": "none", "pr": None,
                                    "reason": "nothing is due"})
        self.assertIn("nothing is due; nits: no merged pull request left a "
                      "nit", plan_["why"])

    def test_how_a_turn_for_nits_ends(self):
        self.nits.return_value = (dict(NITS), NITS["reason"])
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, _ = self.decide({"action": "none", "pr": None,
                                    "reason": "nothing is due"})
        self.nits.return_value = (dict(NITS, nits=NITS["nits"] * 15),
                                  NITS["reason"])
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            long, _ = self.decide({"action": "none", "pr": None,
                                   "reason": "nothing is due"})
        report = {"done": True, "summary": "none holds", "left_for_owner": "",
                  "ledger": ["2026-12-14 · nits · #5 a · fixed since"],
                  "owners_nits": ["#6 `ci.yml`: b"]}
        for after, said, outcome in (
                ("opened #9", report, "success"),
                (plan_["key"], report, "rejected"),
                (plan_["key"], dict(report, ledger=[]), "no-progress")):
            with unittest.mock.patch.object(coordinator, "opened_key",
                                            return_value=after):
                line, out = self.record(plan_, REVIEW, AGENT_RESULT="success",
                                        REPORT=json.dumps(said))
            self.assertEqual((line["outcome"], line["nits"]),
                             (outcome, [4, 5, 6]))
            with open(os.path.join(out, "proposals.jsonl"),
                      encoding="utf-8") as file:
                issues = [json.loads(row) for row in file]
            self.assertEqual([(issue["label"], issue["color"])
                              for issue in issues],
                             [] if outcome == "no-progress" else
                             [("auto-fix: owner's nits", "fef2c0")])
        # Each nit that a long list's turn dropped keeps its ledger line.
        with unittest.mock.patch.object(coordinator, "opened_key",
                                        return_value=long["key"]):
            _, out = self.record(long, REVIEW, AGENT_RESULT="success",
                                 REPORT=json.dumps(dict(report, ledger=[
                                     f"line {n}" for n in range(40)])))
        with open(os.path.join(out, "ledger.txt"), encoding="utf-8") as file:
            self.assertEqual(len(file.readlines()), 30)

    def test_a_live_review_run_on_main_has_the_judge_grade_a_change(self):
        choice = {"pr": 226, "key": "0123456789ab", "head": "b" * 40,
                  "attempts": 2}
        self.judge.return_value = (choice, "a version no run has graded",
                                   None)
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, _ = self.decide(REVIEW)
        self.assertEqual(plan_["agent"], "auto-review")
        self.assertEqual(plan_["judge"], choice)
        _, options = self.judge.call_args
        self.assertIsNone(options.pop("pace")())
        self.assertEqual(options, {"limit": None,
                                   "max_auto": coordinator.MAX_AUTO})
        outputs = self.outputs()
        for line in ("judge_pr=226\n", "judge_key=0123456789ab\n",
                     "judge_attempts=2\n"):
            self.assertIn(line, outputs)
        with open(self.summary, encoding="utf-8") as file:
            self.assertIn("| Model judge | grades #226 (change "
                          "`0123456789ab`, 2 runs) |", file.read())
        line, _ = self.record(
            plan_, {"action": "fix", "pr": 175, "reason": "round 1"},
            AGENT_RESULT="success", REPORT=json.dumps({"done": True}))
        self.assertEqual(line["judge"], {"pr": 226, "key": "0123456789ab"})

    def test_a_grading_that_waits_for_a_limit_starts_the_loop_again(self):
        self.judge.return_value = (None, "#9 is due, but Claude waits",
                                   1798199400)
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, _ = self.decide({"action": "none", "reason": "no step"})
        self.assertEqual(plan_["quota_back"], 1798199400)
        self.record(plan_, {})
        self.assertIn("quota_back=1798199400\n", self.outputs())

    def test_a_lost_runners_checkpoint_counts_as_saved_work(self):
        fix = {"action": "fix", "pr": 175, "reason": "round 1"}
        plan_, _ = self.decide(fix)
        for result, saved, there, logged in (
                ("failure", "", True, "checkpoint"),
                ("cancelled", "", True, "checkpoint"),
                ("failure", "true", True, True),
                ("failure", "", False, None), ("success", "", True, None)):
            with unittest.mock.patch.object(
                    coordinator.unfinished_work, "there",
                    return_value=there) as look:
                line, _ = self.record(plan_, fix, AGENT_RESULT=result,
                                      SAVED=saved, REPORT="")
            self.assertEqual(line.get("saved"), logged, (result, saved))
            if logged == "checkpoint":
                self.assertEqual(look.call_args[0][0],
                                 "refs/checkpoints/99/unfinished")
                self.assertEqual(line["outcome"], result)
                lost = line
        self.assertRegex(self.outputs(), r"quota_back=\d+\n")
        self.write("state/runs.jsonl", lost)
        os.remove(self.output)
        plan_, _ = self.decide(fix)
        self.assertEqual((plan_["unfinished"], plan_["tried"]), (99, 1))

    def test_an_agent_cut_off_after_its_step_did_not_fail(self):
        # The action writes no transcript then, so the job says that none
        # ran. The work that was kept says that one did.
        fix = {"action": "fix", "pr": 175, "reason": "round 1"}
        plan_, _ = self.decide(fix)
        for result in ("failure", "cancelled"):
            for saved, there, after, outcome in (
                    ("true", False, REVIEW, "success"),
                    ("", True, REVIEW, "success"), ("true", False, fix, result),
                    # It never started: something else moved the step on.
                    ("", False, REVIEW, result)):
                with unittest.mock.patch.object(
                        coordinator.unfinished_work, "there",
                        return_value=there):
                    line, _ = self.record(
                        plan_, after, AGENT_RESULT=result, REPORT="",
                        AGENT_RAN="false", SAVED=saved)
                self.assertEqual((line["outcome"], line.get("no_report")), (
                    outcome, True if saved or there else None),
                                 (result, saved, there, after["action"]))

    def test_a_refused_run_is_logged_with_its_saved_work(self):
        fix = {"action": "fix", "pr": 175, "reason": "round 1"}
        plan_, _ = self.decide(fix)
        said = {"AGENT_RESULT": "success", "SAVED": "true",
                "REFUSED": "true", "REPORT": json.dumps({"done": False})}
        line, _ = self.record(plan_, fix, **said)
        self.assertEqual((line["outcome"], line["saved"]), ("refused", True))
        self.assertNotIn("stops", line)
        self.assertIn("chain=true\n", self.outputs())
        self.write("state/runs.jsonl", line)
        # The next run goes on from it, and the second one in a row counts.
        os.remove(self.output)
        plan_, _ = self.decide(fix)
        self.assertEqual(plan_["unfinished"], line["run"])
        self.assertTrue(plan_["refused_before"])
        line, _ = self.record(plan_, fix, **said)
        self.assertEqual(line["outcome"], "no-progress")
        self.assertTrue(line["saved"])
        # So does every later one, until the owner gets the step.
        rows = []
        for outcome in ("no-progress", "no-progress", "none"):
            rows.append(dict(line, time=(
                MONDAY_1500 - datetime.timedelta(days=1)).isoformat()))
            self.write("state/runs.jsonl",
                       "".join(json.dumps(row) + "\n" for row in rows))
            plan_, _ = self.decide(fix)
            line, _ = self.record(plan_, fix, **said)
            self.assertEqual(line["outcome"], outcome)
        self.assertTrue(plan_["needs_owner"])

    def test_a_released_push_that_is_never_taken_reaches_the_owner(self):
        # Record leaves the label on after a refusal, so the next run is
        # told of a release again.
        fix = {"action": "fix", "pr": 175, "reason": "round 1"}
        rows, self.labeled.return_value = [], 175
        os.makedirs(os.path.join(self.root, "state"))
        for number, (outcome, taken_off) in enumerate((
                ("refused", ""), ("no-progress", "175"), ("no-progress", ""),
                ("no-progress", ""), ("none", "")), 1):
            self.write("state/runs.jsonl",
                       "".join(json.dumps(row) + "\n" for row in rows))
            plan_, _ = self.decide(fix)
            os.remove(self.output)
            line, _ = self.record(plan_, fix, AGENT_RESULT="success",
                                  RUN_ID=str(number), REFUSED="true",
                                  REPORT=json.dumps({"done": False}))
            self.assertEqual(line["outcome"], outcome)
            self.assertIn(f"retry_label={taken_off}\n", self.outputs())
            if taken_off:
                self.labeled.return_value = None
            # On other days, so that no daily cap ends it.
            line["time"] = (MONDAY_1500 -
                            datetime.timedelta(days=9 - number)).isoformat()
            rows.append(line)
        self.assertTrue(plan_["needs_owner"])

    def test_a_fix_that_is_never_done_reaches_the_owner(self):
        fix = {"action": "fix", "pr": 175, "reason": "round 1"}
        rows = []
        for number, outcome in enumerate((
                "unfinished", "unfinished", "no-progress", "none"), 1):
            os.makedirs(os.path.join(self.root, "state"), exist_ok=True)
            self.write("state/runs.jsonl",
                       "".join(json.dumps(row) + "\n" for row in rows))
            plan_, _ = self.decide(fix)
            line, _ = self.record(plan_, fix, AGENT_RESULT="success",
                                  SAVED="true" if plan_["agent"] else "",
                                  RUN_ID=str(number),
                                  REPORT=json.dumps({"done": False}))
            self.assertEqual(line["outcome"], outcome)
            rows.append(line)
        self.assertTrue(plan_["needs_owner"])
        # The owner's release starts the count again, also when the run that
        # honors it only waits, and the run after it goes on from that.
        released = {"RETRY": "175"}
        waits = dict(rows[-1], retry=175, outcome="quota-wait",
                     needs_owner=False)
        for log, environment in ((rows, released), (rows + [waits], {})):
            log = list(log)
            for stops, outcome in ((1, "unfinished"), (2, "unfinished"),
                                   (3, "no-progress")):
                self.write("state/runs.jsonl",
                           "".join(json.dumps(row) + "\n" for row in log))
                with unittest.mock.patch.dict(os.environ, environment):
                    plan_, _ = self.decide(fix)
                environment = {}
                line, _ = self.record(plan_, fix, AGENT_RESULT="success",
                                      SAVED="true",
                                      REPORT=json.dumps({"done": False}))
                self.assertEqual((line["outcome"], line["stops"]),
                                 (outcome, stops))
                log.append(line)
        # What it had pushed moved the step on: the count starts again.
        self.write("state/runs.jsonl", json.dumps(rows[1]) + "\n")
        plan_, _ = self.decide(fix)
        line, _ = self.record(plan_, REVIEW, AGENT_RESULT="success",
                              SAVED="true")
        self.assertEqual(line["outcome"], "success")
        self.assertNotIn("stops", line)

    def test_the_judge_alone_reads_no_quota_until_it_has_a_change(self):
        opened = MONDAY_1500 - datetime.timedelta(hours=12)
        self.weekly.return_value = (0.3, int((
            opened + datetime.timedelta(days=7)).timestamp()))
        with unittest.mock.patch.dict(
                os.environ, {"AUTOMATION_LOOP": "review"}), \
                unittest.mock.patch.object(coordinator.nits, "due",
                                           return_value=False):
            plan_, _ = self.decide({"action": "none", "reason": "no step"})
        self.assertIsNone(plan_["agent"])
        self.weekly.assert_not_called()
        # change_judge.pending asks this only for a version to grade.
        _, options = self.judge.call_args
        self.assertEqual(options["pace"](),
                         "the week's quota runs ahead of an even pace")
        self.weekly.assert_called_once()

    def improvement(self, step=None):
        """What improve_evals.pending says of an improve pull request."""
        return [{"pr": 240, "head": "e" * 40, "step": step,
                 "start": [{"workflow": "review-eval.yml", "inputs": {},
                            "key": "proof-0123456789ab"}],
                 "comments": [{"id": None, "body": "said"}], "holds": True}]

    def test_a_live_review_run_starts_a_small_set(self):
        choice = {"pr": 7, "head": "e" * 40, "comments": [], "start": [
            {"workflow": "case-check-eval.yml", "inputs": {},
             "key": "small-0123456789ab"}]}
        self.rules.return_value = choice, "a small set for #7"
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, _ = self.decide(REVIEW)
            self.assertEqual(plan_["evals"], [choice])
            self.assertIn("evals=true\n", self.outputs())
            with open(self.summary, encoding="utf-8") as file:
                self.assertIn("a small set for #7; starts case-check-eval",
                              file.read())
            # An improve pull request's own are the self-improve loop's.
            self.evals.return_value = (self.improvement(), "#240: running")
            self.assertEqual(self.decide(REVIEW)[0]["evals"], [choice])
            self.rules.reset_mock()
            with unittest.mock.patch.dict(os.environ,
                                          {"IMPROVE_EVALS": "off"}):
                self.assertFalse(self.decide(REVIEW)[0].get("evals"))
            self.rules.assert_not_called()

    def test_a_live_review_run_reruns_a_small_set_that_failed(self):
        choice = {"pr": 7, "head": "e" * 40, "comments": [], "start": [],
                  "again": 52}
        self.rules.return_value = choice, ("the failed jobs of review-eval."
                                           "yml's run 52 for #7 run again")
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, _ = self.decide(REVIEW)
        # Without this output, the job that reruns it is skipped.
        self.assertIn("evals=true\n", self.outputs())
        with open(self.summary, encoding="utf-8") as file:
            self.assertIn("| Evaluations | the failed jobs of review-eval."
                          "yml's run 52 for #7 run again |", file.read())
        line, _ = self.record(plan_, REVIEW)
        self.assertEqual(line["evals"], [
            {"pr": 7, "head": "e" * 40, "runs": [], "again": 52}])

    def test_a_live_self_improve_run_starts_an_improvements_evaluations(self):
        self.evals.return_value = (self.improvement(), "#240: running")
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "self-improve"}):
            plan_, _ = self.decide(REVIEW)
        self.assertEqual((plan_["action"], plan_["agent"]), ("none", None))
        self.rules.assert_not_called()
        self.judge.assert_not_called()
        self.assertEqual(plan_["evals"][0]["comments"][0]["body"], "said")
        _, options = self.evals.call_args
        self.assertEqual(options["released"], {})
        self.assertIsNone(options["waits"]())
        self.assertIn("evals=true\n", self.outputs())
        for value, asked in (("", False), ("off", False), ("on", True)):
            with self.subTest(value), unittest.mock.patch.dict(
                    os.environ, {"AUTOMATION_LOOP": "self-improve",
                                 "HIDDEN_CHECK": value}):
                self.decide(REVIEW)
                self.assertIs(self.evals.call_args[1]["hidden"], asked)
        self.assertIn(f"model={coordinator.models.live()}\n", self.outputs())
        with open(self.summary, encoding="utf-8") as file:
            self.assertIn("| Evaluations | #240: running; starts review-eval "
                          "(`proof-0123456789ab`) |", file.read())
        line, _ = self.record(plan_, REVIEW)
        self.assertEqual(line["evals"], [
            {"pr": 240, "head": "e" * 40, "runs": [
                {"workflow": "review-eval.yml",
                 "key": "proof-0123456789ab"}]}])

    def test_each_loop_starts_the_other_when_it_is_that_ones_turn(self):
        step = {"action": "settle", "pr": 240, "reason": "", "draft": True,
                "head": "e" * 40}
        def wakes(loop, step, start):
            choice = self.improvement(step)
            if not start:
                choice[0]["start"] = []
            self.evals.return_value = choice, "#240: x"
            with unittest.mock.patch.dict(os.environ,
                                          {"AUTOMATION_LOOP": loop}):
                plan_, _ = self.decide({"action": "none", "reason": "none"})
            self.assertIn(f"wake={plan_.get('wake', '')}\n", self.outputs())
            return plan_.get("wake")
        for start in (True, False):
            for due in (step, None):
                found = {loop: wakes(loop, due, start)
                         for loop in ("review", "self-improve")}
                self.assertEqual(found, {
                    "review": "self-improve" if start else None,
                    "self-improve": "review" if due and not start else None})

    def test_the_fix_agent_settles_an_improvement_before_other_steps(self):
        step = {"action": "settle", "pr": 240, "reason": "revert them",
                "head": "e" * 40, "draft": True, "mark_ready": True,
                "drop": [{"sha": "a" * 40, "subject": "Useless",
                          "why": "main passed 3 of 3"}]}
        self.evals.return_value = (self.improvement(step), "#240: settled")
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, out = self.decide(REVIEW)
        self.assertEqual((plan_["action"], plan_["pr"], plan_["agent"],
                          plan_["draft"]), ("settle", 240, "auto-fix", True))
        self.assertIsNone(plan_["evals"])
        with open(os.path.join(out, "brief.md"), encoding="utf-8") as file:
            text = file.read()
        self.assertIn("## settle", text)
        self.assertIn("main passed 3 of 3", text)
        # The review of another pull request goes beside it.
        with open(os.path.join(out, "plan-2.json"), encoding="utf-8") as file:
            self.assertEqual(json.load(file)["action"], "review")
        # Record asks GitHub whether the pull request moved.
        for moved, outcome in ((True, "success"), (False, "no-progress")):
            with unittest.mock.patch.object(coordinator.improve_evals,
                                            "settled", return_value=moved):
                line, _ = self.record(plan_, REVIEW, AGENT_RESULT="success",
                                      REPORT=json.dumps({"done": True}))
            self.assertEqual(line["outcome"], outcome)

    def test_a_held_improvement_is_not_settled(self):
        step = {"action": "settle", "pr": 240, "reason": "", "draft": True,
                "head": "e" * 40}
        for held in ("240", "240@" + "e" * 12):
            self.evals.return_value = (self.improvement(step), "#240: settled")
            with unittest.mock.patch.dict(os.environ,
                                          {"AUTOMATION_LOOP": "review"}), \
                    unittest.mock.patch.object(coordinator, "held_prs",
                                               return_value=[held]):
                plan_, _ = self.decide(REVIEW)
            self.assertEqual(plan_["action"], "review", held)

    def test_a_missing_result_is_the_fix_agents_to_revert(self):
        step = {"action": "settle", "pr": 240, "reason": "", "draft": True,
                "head": "e" * 40, "missing": "no result, not judged: x",
                "drop": [{"sha": "a" * 40, "subject": "Lost",
                          "why": "no result, not judged: x"}]}
        self.evals.return_value = (self.improvement(step), "#240: settled")
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, out = self.decide(REVIEW)
        self.assertEqual((plan_["action"], plan_["agent"]),
                         ("settle", "auto-fix"))
        self.assertFalse(plan_["needs_owner"])
        with open(os.path.join(out, "brief.md"), encoding="utf-8") as file:
            self.assertIn("no result, not judged: x", file.read())

    def test_the_log_says_that_claude_waited_with_evaluations_to_start(self):
        for waits, paused in (("a usage limit, until 05:00", True),
                              ("the week's quota runs ahead of an even pace",
                               True), (None, False)):
            for loop in ("self-improve", "review"):
                self.evals.return_value = ([dict(self.improvement()[0],
                                                 waits=waits)],
                                           "#240: running")
                with unittest.mock.patch.dict(os.environ,
                                              {"AUTOMATION_LOOP": loop}):
                    plan_, _ = self.decide({"action": "none", "reason": "x"})
                self.assertFalse(any("waits" in choice for choice in
                                     plan_["evals"] or ()))
                line, _ = self.record(plan_, REVIEW)
                self.assertEqual(line.get("paused", False), paused, waits)

    def test_an_improvement_that_waits_for_claude_is_not_stuck(self):
        # The next line of any loop ends a wait, so every loop that finds
        # Claude waiting with its proofs to start has to say so.
        lines = {}
        for waits in ("the week's quota runs ahead of an even pace", None):
            for loop in ("review", "research", "self-improve"):
                self.evals.return_value = ([dict(self.improvement()[0],
                                                 waits=waits)],
                                           "#240: running")
                with unittest.mock.patch.dict(os.environ,
                                              {"AUTOMATION_LOOP": loop}):
                    plan_, _ = self.decide({"action": "none", "reason": "x"})
                lines[waits, loop], _ = self.record(plan_, {})
        start = MONDAY_1500 - datetime.timedelta(days=5)
        pull = {"number": 240, "head": {"sha": "e" * 40}, "draft": True,
                "created_at": start.isoformat()}
        rest = unittest.mock.Mock()
        rest.get_all.return_value = []
        rest.get.return_value = {"commit": {"committer": {
            "date": start.isoformat()}}}

        def stuck(waits):
            # Five quiet days, as the run log of 2026-12 has them: a loop
            # wakes a few times in six hours.
            log = [dict(lines[waits, loop], time=(
                start + datetime.timedelta(hours=6 * turn + hours)
            ).isoformat()) for turn in range(20) for hours, loop in (
                (0, "review"), (2, "review"), (3, "research"),
                (3.25, "self-improve"), (5, "review"))]
            return coordinator.improve_step.stuck(rest, pull, log,
                                                  MONDAY_1500)
        self.assertIsNone(stuck("the week's quota runs ahead of an even "
                                "pace"))
        # Without the wait, nothing moved it for as long.
        self.assertEqual(stuck(None), "nothing moved it for 120 hours")

    def test_the_review_of_an_improvement_waits_for_its_proofs(self):
        early = {"action": "review", "pr": 240, "round": 1, "reason": "r",
                 "branch": "improve/2026-12-20-41"}
        self.evals.return_value = (self.improvement(), "#240: running")
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, _ = self.decide([early, REVIEW])
            self.assertEqual(plan_["pr"], REVIEW["pr"])
            self.evals.return_value = (self.improvement(), "#240: running")
            plan_, _ = self.decide([early])
        self.assertIsNone(plan_["agent"])
        self.assertIn("#240: running", plan_["reason"])

    def test_each_of_two_improvements_goes_its_own_way(self):
        def settle(number):
            return {"action": "settle", "pr": number, "reason": "",
                    "draft": True, "head": "e" * 40}
        ready = {"action": "review", "pr": 241, "round": 1, "reason": "r",
                 "branch": "improve/ideas-2026-12-20-41"}
        waits, = self.improvement()
        passed = dict(waits, pr=241, start=[], holds=False)
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            # #240 waits for its proofs, #241 has them.
            self.evals.return_value = [waits, passed], "x"
            self.assertEqual(self.decide([dict(ready, pr=240), ready]
                                         )[0]["pr"], 241)
            # Both are to be settled: one after the other, also when the
            # first is the owner's.
            self.evals.return_value = [
                dict(waits, step=settle(240)),
                dict(passed, step=settle(241))], "x"
            self.assertEqual(self.decide(REVIEW)[0]["pr"], 240)
            with unittest.mock.patch.object(coordinator, "held_prs",
                                            return_value=["240"]):
                self.assertEqual(self.decide(REVIEW)[0]["pr"], 241)
        # The self-improve loop starts what either still needs.
        self.evals.return_value = [passed, waits], "x"
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "self-improve"}):
            plan_, _ = self.decide(REVIEW)
        self.assertEqual([len(choice["start"]) for choice in plan_["evals"]],
                         [0, 1])
        self.assertIn("evals=true\n", self.outputs())

    def test_one_improvements_evaluation_does_not_delay_the_others_settling(
            self):
        settle = {"action": "settle", "pr": 240, "reason": "", "draft": True,
                  "head": "e" * 40, "branch": "improve/fixes-2026-12-20-41"}
        waits, = self.improvement()
        ready = dict(waits, start=[], step=settle)
        proving = dict(waits, pr=241)

        def wakes(loop, *found):
            self.evals.return_value = list(found), "x"
            with unittest.mock.patch.dict(os.environ,
                                          {"AUTOMATION_LOOP": loop}):
                return self.decide({"action": "none", "reason": "none"}
                                   )[0].get("wake")
        for found in ((ready, proving), (proving, ready)):
            self.assertEqual(wakes("self-improve", *found), "review")
            self.assertEqual(wakes("review", *found), "self-improve")
        # Once #241's evaluation runs, the review loop wakes nothing.
        running = dict(proving, start=[])
        self.assertIsNone(wakes("review", ready, running))
        self.assertIsNone(wakes("self-improve", running))
        # Nor is it woken for a step it would not take, or the two would
        # start each other for as long as an evaluation does not start.
        with unittest.mock.patch.object(coordinator, "held_prs",
                                        return_value=["240@" + "e" * 12]):
            self.assertIsNone(wakes("self-improve", ready, proving))
        with unittest.mock.patch.object(
                coordinator, "capped",
                lambda step, log, now: step.get("pr") == 240):
            self.assertIsNone(wakes("self-improve", ready, proving))
        with unittest.mock.patch.object(coordinator, "tries",
                                        return_value=3):
            self.assertIsNone(wakes("self-improve", ready, proving))
        # A usage limit ends, and its Record then starts the loop again.
        with unittest.mock.patch.object(
                coordinator, "usage_wait",
                return_value=MONDAY_1500 + datetime.timedelta(hours=1)):
            self.assertEqual(wakes("self-improve", ready), "review")

    def test_a_merge_of_main_does_not_wait_for_the_proofs(self):
        # A conflict stops the CI that the scripts' proofs wait for.
        merge = {"action": "fix", "pr": 240, "reason": "conflicts",
                 "branch": "improve/2026-12-20-41",
                 "merge": {"branch": "main"}}
        lost = {"action": "settle", "pr": 240, "reason": "", "draft": True,
                "head": "e" * 40, "missing": "no Improve proofs result"}
        for step in (None, lost):
            self.evals.return_value = (self.improvement(step), "#240: x")
            with unittest.mock.patch.dict(os.environ,
                                          {"AUTOMATION_LOOP": "review"}):
                plan_, _ = self.decide([merge])
            self.assertEqual((plan_["action"], plan_["pr"]), ("fix", 240))
            self.assertFalse(plan_["needs_owner"])
        # With every result there, the settling waits for no merge.
        done = {key: value for key, value in lost.items() if key != "missing"}
        for step in (done, dict(done, missing="")):
            self.evals.return_value = (self.improvement(step), "#240: x")
            with unittest.mock.patch.dict(os.environ,
                                          {"AUTOMATION_LOOP": "review"}):
                plan_, _ = self.decide([merge])
            self.assertEqual((plan_["action"], plan_["pr"]), ("settle", 240))

    def test_an_unread_page_does_not_let_the_review_come_first(self):
        early = {"action": "review", "pr": 240, "round": 1, "reason": "r",
                 "branch": "improve/2026-12-20-41"}
        unread = {"pr": None, "head": None, "start": [], "step": None,
                  "holds": True, "comments": []}
        self.evals.return_value = ([unread], "GitHub could not say: HTTP 502")
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, _ = self.decide([early, REVIEW])
        self.assertEqual(plan_["pr"], REVIEW["pr"])
        self.assertFalse(plan_.get("evals"))

    def test_an_improvement_at_its_cap_does_not_hold_up_the_others(self):
        step = {"action": "settle", "pr": 240, "reason": "", "draft": True,
                "head": "e" * 40}
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}), \
                unittest.mock.patch.object(
                    coordinator, "capped",
                    lambda step, log, now: step.get("pr") == 240):
            self.evals.return_value = (self.improvement(step), "#240: x")
            plan_, _ = self.decide(REVIEW)
            self.assertEqual((plan_["pr"], plan_["capped"]),
                             (REVIEW["pr"], [240]))

    def test_only_mains_live_runs_of_two_loops_start_evaluations(self):
        for environment in ({"AUTOMATION_LOOP": "research",
                             "EVENT": "workflow_dispatch"},
                            {"AUTOMATION_LOOP": "review",
                             "AUTO_RESEARCH_MODE": "dry-run"},
                            {"AUTOMATION_LOOP": "review", "REF": "feature"},
                            {"AUTOMATION_LOOP": "self-improve",
                             "AUTO_RESEARCH_MODE": "dry-run"},
                            {"AUTOMATION_LOOP": "self-improve",
                             "REF": "feature"},
                            {"AUTOMATION_LOOP": "self-improve",
                             "IMPROVE_EVALS": "off"},
                            {"AUTOMATION_LOOP": "review", "KIND": "smoke",
                             "EVENT": "workflow_dispatch"},
                            {"AUTOMATION_LOOP": "review",
                             "IMPROVE_EVALS": "off"}):
            with self.subTest(**environment), \
                    unittest.mock.patch.dict(os.environ, environment):
                plan_, _ = self.decide(REVIEW)
                self.assertNotIn("evals", plan_)
                self.assertIn("evals=\n", self.outputs())
        self.evals.assert_not_called()
        # The owner's switch for one leaves the other on.
        self.judge.reset_mock()
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review",
                                       "CHANGE_JUDGE": "off"}):
            self.decide(REVIEW)
        self.judge.assert_not_called()
        self.evals.assert_called_once()

    def test_only_mains_live_review_runs_ask_for_the_judge(self):
        for environment in ({"AUTOMATION_LOOP": "research",
                             "EVENT": "workflow_dispatch"},
                            {"AUTOMATION_LOOP": "review",
                             "AUTO_RESEARCH_MODE": "dry-run"},
                            {"AUTOMATION_LOOP": "review", "REF": "feature"},
                            {"AUTOMATION_LOOP": "review", "KIND": "smoke",
                             "EVENT": "workflow_dispatch"},
                            {"AUTOMATION_LOOP": "review",
                             "CHANGE_JUDGE": "off"},
                            {}):
            with self.subTest(**environment), \
                    unittest.mock.patch.dict(os.environ, environment):
                plan_, _ = self.decide(REVIEW)
                self.assertNotIn("judge", plan_)
                self.assertIn("judge_pr=\n", self.outputs())
        self.judge.assert_not_called()

    def test_the_judge_waits_while_claude_does(self):
        state = os.path.join(self.root, "state")
        os.makedirs(state, exist_ok=True)
        reset = MONDAY_1500 + datetime.timedelta(hours=2)
        self.write("state/runs.jsonl", record(
            MONDAY_1500 - datetime.timedelta(minutes=5), agent="auto-fix",
            outcome="usage-limit", usage_reset=int(reset.timestamp())))
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "review"}):
            plan_, _ = self.decide(REVIEW)
        self.assertIsNone(plan_["agent"])
        _, options = self.judge.call_args
        self.assertEqual(options["limit"], "a usage limit, until "
                         "2026-12-14 17:00 (Asia/Tokyo)")
        _, options = self.evals.call_args
        self.assertEqual(options["waits"](), "a usage limit, until "
                         "2026-12-14 17:00 (Asia/Tokyo)")
        with open(self.summary, encoding="utf-8") as file:
            summary = file.read()
        self.assertIn("| Model judge | none: no ungraded change to the "
                      "agents |", summary)
        self.assertIn("| Evaluations | no improve pull request is open |",
                      summary)

    def test_a_self_improve_run_takes_a_due_improvement(self):
        self.improve.return_value = (dict(IMPROVE), IMPROVE["reason"])
        os.makedirs(os.path.join(self.root, "state"), exist_ok=True)
        self.write("state/ledger.md", LEDGER)
        with unittest.mock.patch.dict(os.environ,
                                      {"AUTOMATION_LOOP": "self-improve",
                                       "EVENT": "schedule"}), \
                unittest.mock.patch.object(coordinator,
                                           "next_decisions") as scan:
            plan_, out = self.decide(IMPLEMENT, now=SUNDAY_0107)
        scan.assert_not_called()
        self.assertEqual((plan_["action"], plan_["agent"], plan_["loop"]),
                         ("improve", "auto-improve", "self-improve"))
        self.assertEqual(plan_["reason"], IMPROVE["reason"])
        self.assertEqual([call.args[1:] for call in
                          self.improve.call_args_list], [
            ([], SUNDAY_0107, "fixes"), ([], SUNDAY_0107, "ideas")])
        self.assertIn("agent=auto-improve\n", self.outputs())
        with open(os.path.join(out, "brief.md"), encoding="utf-8") as file:
            text = file.read()
        self.assertIn("## This run: the week's fixes", text)
        self.assertIn("- 2026-12-06 · improve · retries · added a test", text)
        self.assertNotIn("a finding", text)
        with open(self.summary, encoding="utf-8") as file:
            self.assertTrue(file.read().startswith("### Self-improve\n"))
        # Record counts it by the pull request from its branch.
        report = {"done": True, "pr": 240, "summary": "a test and a fix",
                  "left_for_owner": "", "ledger": ["2026-12-13 · improve"]}
        with unittest.mock.patch.object(coordinator, "opened_key",
                                        return_value="opened #240") as opened:
            line, _ = self.record(plan_, IMPLEMENT, AGENT_RESULT="success",
                                  REPORT=json.dumps(report))
        opened.assert_called_once_with(unittest.mock.ANY, plan_, report)
        self.assertEqual((line["action"], line["outcome"]),
                         ("improve", "success"))
        with unittest.mock.patch.object(coordinator, "opened_key",
                                        return_value=plan_["key"]):
            line, _ = self.record(plan_, IMPLEMENT, AGENT_RESULT="success",
                                  REPORT=json.dumps(dict(report, pr=None)))
        self.assertEqual(line["outcome"], "rejected")

    def improving(self, now=SUNDAY_0107, **environment):
        with unittest.mock.patch.dict(os.environ, {
                "AUTOMATION_LOOP": "self-improve", "EVENT": "schedule",
                **environment}):
            return self.decide(IMPLEMENT, now=now)[0]

    def test_an_improvement_is_looked_for_until_an_agent_took_it(self):
        os.makedirs(os.path.join(self.root, "state"))
        self.improve.return_value = (dict(IMPROVE), IMPROVE["reason"])
        # A failed one is tried again, on any day, and another loop's turn
        # is none.
        self.write("state/runs.jsonl", "".join(json.dumps(record(
            SUNDAY_0107, action=action, agent=agent, loop=loop,
            kind="scheduled", outcome=outcome)) + "\n" for
            action, agent, loop, outcome in (
                ("improve", "auto-improve", "self-improve", "failure"),
                ("implement", "auto-research", "research", "success"))))
        self.assertEqual(self.improving(now=MONDAY_1500)["agent"],
                         "auto-improve")
        for loop in ("research", "self-improve"):
            self.write("state/runs.jsonl", json.dumps(record(
                SUNDAY_0107, action="improve", agent="auto-improve",
                loop=loop, kind="scheduled")) + "\n")
            self.improve.reset_mock()
            plan_ = self.improving(now=MONDAY_1500)
            self.assertEqual((plan_["agent"], plan_["kind"]),
                             ("auto-improve", "scheduled"))
            # The other track's turn is still to be done.
            self.assertEqual([call.args[-1] for call in
                              self.improve.call_args_list], ["ideas"])
            self.improve.reset_mock()
        self.write("state/runs.jsonl", "".join(json.dumps(record(
            SUNDAY_0107, action="improve", agent="auto-improve", track=track,
            loop="self-improve", kind="scheduled")) + "\n"
            for track in ("fixes", "ideas")))
        plan_ = self.improving(now=MONDAY_1500)
        self.assertEqual((plan_["agent"], plan_["kind"], plan_["reason"]), (
            None, "hourly", "fixes: done this week; ideas: done this week"))

    def test_its_proofs_are_the_next_run_and_nothing_runs_beside_it(self):
        self.improve.return_value = (dict(IMPROVE), IMPROVE["reason"])
        plan_ = self.improving()
        self.assertEqual(plan_["agent"], "auto-improve")
        for outcome, chain in (("success", True), ("rejected", True),
                               ("failure", False)):
            self.assertIs(coordinator.should_chain(plan_, outcome, None),
                          chain)
        # No other loop's step runs beside it.
        self.assertIsNone(coordinator.plan_second(
            [IMPROVE, REVIEW], dict(IMPROVE), plan_, kind="scheduled",
            env={"mode": "live", "run_number": 42, "ref": "main"}, log=[],
            now=SUNDAY_0107))

    def tracks(self, **whys):
        """pending() for both tracks: a step, or why there is none."""
        def pending(rest, log, now, track):
            why = whys.get(track)
            return (None, why) if why else (
                dict(IMPROVE, track=track), IMPROVE["reason"])
        self.improve.side_effect = pending

    def test_fixes_and_ideas_run_side_by_side(self):
        self.tracks()
        with unittest.mock.patch.dict(os.environ, {
                "AUTOMATION_LOOP": "self-improve", "EVENT": "schedule"}):
            plan_, out = self.decide(IMPLEMENT, now=SUNDAY_0107)
        with open(os.path.join(out, "plan-2.json"), encoding="utf-8") as file:
            second = json.load(file)
        with open(os.path.join(out, "brief-2.md"), encoding="utf-8") as file:
            self.assertIn("## This run: the week's ideas", file.read())
        self.assertEqual(
            [(one["track"], one["agent"], one["branch"]) for one in (
                plan_, second)],
            [("fixes", "auto-improve", "improve/fixes-2026-12-13-42"),
             ("ideas", "auto-improve", "improve/ideas-2026-12-13-42")])
        self.assertIn("run_2=true\n", self.outputs())
        self.assertEqual((second["loop"], second["slot"]),
                         ("self-improve", 2))
        with unittest.mock.patch.object(coordinator, "opened_key",
                                        return_value=second["key"]):
            line, _ = self.record(second, IMPLEMENT, AGENT_RESULT="failure")
        self.assertEqual((line["track"], line["slot"]), ("ideas", 2))

    def test_neither_track_waits_for_the_other(self):
        for there, gone in (("ideas", "fixes"), ("fixes", "ideas")):
            self.tracks(**{gone: "#240 is still open"})
            plan_ = self.improving()
            self.assertEqual((plan_["track"], plan_["agent"]),
                             (there, "auto-improve"))
            self.assertIn("run_2=false\n", self.outputs())
        # Three agents left the fixes where they were: the ideas go first.
        os.makedirs(os.path.join(self.root, "state"), exist_ok=True)
        self.tracks()
        self.write("state/runs.jsonl", "".join(json.dumps(record(
            SUNDAY_0107 - datetime.timedelta(days=3), action="improve",
            agent="auto-improve", loop="self-improve", track="fixes",
            key=plan_["key"], kind="scheduled",
            outcome="failure")) + "\n" for _ in range(3)))
        self.assertEqual(self.improving()["track"], "ideas")

    def test_the_owner_asks_for_one_any_day(self):
        os.makedirs(os.path.join(self.root, "state"))
        self.improve.return_value = (dict(IMPROVE), IMPROVE["reason"])
        self.write("state/runs.jsonl", "".join(json.dumps(record(
            SUNDAY_0107, action="improve", agent="auto-improve", track=track,
            loop="self-improve", kind="scheduled")) + "\n"
            for track in ("fixes", "ideas")))
        asked = {"EVENT": "workflow_dispatch", "KIND": "scheduled"}
        self.assertEqual(self.improving(now=MONDAY_1500, **asked)["agent"],
                         "auto-improve")
        # A run that could not take it leaves it to the next wake.
        requests = coordinator.owed.requests
        requests.return_value = [""]
        self.assertEqual(self.improving(now=MONDAY_1500)["agent"],
                         "auto-improve")
        self.assertEqual(requests.call_args.args[-2:],
                         ("self-improve", "ideas"))
        requests.side_effect = coordinator.RestError("502")
        self.assertIn("GitHub could not say",
                      self.improving(now=MONDAY_1500)["reason"])

    def test_the_variables_stop_it(self):
        for environment, why in (
                ({"AUTO_IMPROVE": "off"}, "off (the AUTO_IMPROVE variable)"),
                ({"AUTO_RESEARCH_MODE": "off"}, "the automation is off")):
            plan_ = self.improving(**environment)
            self.assertEqual((plan_["agent"], plan_["reason"]), (None, why))
        self.improve.assert_not_called()

    def test_only_its_own_loop_looks_for_one(self):
        for loop in ("review", "research"):
            with unittest.mock.patch.dict(os.environ, {
                    "AUTOMATION_LOOP": loop, "EVENT": "schedule"}):
                self.decide(IMPLEMENT, now=SUNDAY_0107)
        self.improve.assert_not_called()

    def test_the_loops_logs_do_not_stand_in_for_each_other(self):
        # An improvement is no turn of the research schedule.
        improve = record(SUNDAY_0107, action="improve", agent="auto-improve",
                         loop="self-improve", kind="scheduled")
        self.assertTrue(coordinator.scheduled_due(MONDAY_1500, [improve]))
        line = record(SUNDAY_0107, action="implement", agent="auto-research",
                      loop="research", kind="scheduled")
        self.assertFalse(coordinator.scheduled_due(MONDAY_1500, [line]))
        for rows, due in (([line], True), ([improve], False)):
            self.assertIs(coordinator.improve_step.due(
                rows, MONDAY_1500, "fixes"), due)

    def record(self, plan_, after, **environment):
        out = os.path.join(self.root, "record")
        arguments = coordinator.main.__globals__["argparse"].Namespace(
            plan=self.write("plan.json", plan_), out=out,
            decision=self.write("after.json", after))
        with unittest.mock.patch.dict(os.environ, environment), \
                unittest.mock.patch("sys.stdout"):
            coordinator.command_record(arguments)
        with open(os.path.join(out, "line.json"), encoding="utf-8") as file:
            return json.loads(file.read()), out

    def test_record_a_step_that_moved_on_and_chain(self):
        plan_, _ = self.decide(REVIEW)
        report = {"done": True, "summary": "round 1: 2 should-fix",
                  "left_for_owner": "", "ledger": ["2026-12-14 · #175 · x"]}
        line, out = self.record(
            plan_, {"action": "fix", "pr": 175, "reason": "round 1"},
            AGENT_RESULT="success", REPORT=json.dumps(report))
        self.assertEqual(line["outcome"], "success")
        self.assertEqual(line["run"], 99)
        self.assertEqual(line["summary"], "round 1: 2 should-fix")
        self.assertIn("chain=true\n", self.outputs())
        with open(os.path.join(out, "ledger.txt"), encoding="utf-8") as file:
            self.assertEqual(file.read(), "2026-12-14 · #175 · x\n")

    def test_record_goes_on_with_another_pull_request(self):
        # An LGTM leaves #175 no step, and the run that was to review #176
        # may have lost its place in line.
        plan_, _ = self.decide(REVIEW)
        plan_["loop"] = "review"
        none, fix = {"action": "none", "pr": None}, {"action": "fix",
                                                     "pr": 175}
        other = {"action": "review", "pr": 176}
        for own, queue, result, chain, asked in (
                (none, (other, False), "success", "true", 2),
                (none, (none, False), "success", "false", 2),
                (none, (other, True), "success", "false", 2),
                ({"action": "implement", "pr": None}, (other, False),
                 "success", "true", 2),
                (fix, (other, False), "success", "true", 1),
                # The agent's job failed, but its step moved on.
                (none, (other, False), "failure", "true", 2),
                (REVIEW, (other, False), "success", "false", 1)):
            with self.subTest(own=own, queue=queue, result=result), \
                    unittest.mock.patch.object(
                        coordinator, "next_decision",
                        side_effect=[(own, False), queue]) as ask:
                self.record(plan_, own, AGENT_RESULT=result, REPORT="")
                self.assertEqual(ask.call_count, asked)
                self.assertEqual(ask.call_args_list[0].kwargs["pr"], 175)
                if asked == 2:
                    self.assertNotIn("pr", ask.call_args.kwargs)
                    self.assertEqual(ask.call_args.kwargs["loop"], "review")
                self.assertEqual(self.outputs().split("chain=")[-1]
                                 .split("\n")[0], chain)

    def test_only_the_review_loops_agents_look_for_another(self):
        for fields, outcome in (
                ({"loop": "research"}, "success"),
                ({"loop": "self-improve"}, "success"),
                ({"loop": "review", "agent": "smoke"}, "success"),
                ({"loop": "review"}, "failure"), ({}, "success")):
            with unittest.mock.patch.object(
                    coordinator, "next_decision") as ask:
                self.assertIsNone(coordinator.waiting(
                    dict({"agent": "auto-review"}, **fields), outcome, None))
                ask.assert_not_called()

    def test_record_a_step_still_due_as_no_progress(self):
        plan_, _ = self.decide(REVIEW)
        line, _ = self.record(plan_, REVIEW, AGENT_RESULT="success",
                              REPORT="")
        self.assertEqual(line["outcome"], "no-progress")
        self.assertIn("chain=false\n", self.outputs())

    def test_a_scorecard_does_not_show_that_the_review_was_posted(self):
        # Its flags come before whatever the pull request's step is, so the
        # step behind them tells whether the review moved it on.
        plan_, _ = self.decide(REVIEW)
        flagged = {"action": "fix", "pr": 175, "reason": "flagged",
                   "flags": {"head": "bbbbbbb", "names": ["honesty"]}}
        lost = dict(flagged, then={key: REVIEW[key] for key in (
            "action", "round", "reason")})
        for after, outcome in ((lost, "no-progress"), (flagged, "success")):
            line, _ = self.record(plan_, after, AGENT_RESULT="success",
                                  REPORT="")
            self.assertEqual(line["outcome"], outcome)

    def test_record_raises_the_alert_on_the_third_failure(self):
        plan_, _ = self.decide(REVIEW)
        plan_["streak"] = [{"time": "t", "action": "review", "pr": 175,
                            "outcome": "failure", "run": n} for n in (1, 2)]
        _, out = self.record(plan_, REVIEW, AGENT_RESULT="failure",
                             REPORT="")
        self.assertIn("alert=raise\n", self.outputs())
        with open(os.path.join(out, "alert.md"), encoding="utf-8") as file:
            self.assertIn("last 3 runs failed", file.read())
        os.remove(self.output)
        self.record(plan_, {"action": "fix", "pr": 175, "reason": "r"},
                    AGENT_RESULT="success", REPORT="")
        self.assertIn("alert=clear\n", self.outputs())

    def test_record_progress_without_the_report(self):
        # The agent moved the step on, then its job failed for want of the
        # structured report: progress, marked, and the next run chained.
        plan_, _ = self.decide(REVIEW)
        line, _ = self.record(
            plan_, {"action": "fix", "pr": 175, "reason": "round 1"},
            AGENT_RESULT="failure", REPORT="")
        self.assertEqual(line["outcome"], "success")
        self.assertTrue(line["no_report"])
        self.assertIn("chain=true\n", self.outputs())
        # Without progress it stays a failure, still marked.
        line, _ = self.record(plan_, REVIEW, AGENT_RESULT="failure",
                              REPORT="")
        self.assertEqual(line["outcome"], "failure")
        self.assertTrue(line["no_report"])
        # A run whose agent never started has no report to miss.
        line, _ = self.record(plan_, REVIEW, AGENT_RESULT="success",
                              AGENT_RAN="false", REPORT="")
        self.assertNotIn("no_report", line)

    def test_failed_head_lookup_cannot_clear_an_alert(self):
        plan_, _ = self.decide(REVIEW)
        with unittest.mock.patch.object(coordinator, "pull_facts",
                                        side_effect=KeyError("head")):
            line, _ = self.record(plan_, REVIEW, AGENT_RESULT="success", REPORT="")
        self.assertEqual(line["outcome"], "unverified")
        self.assertNotIn("alert=clear", self.outputs())
        self.assertNotIn("chain=true", self.outputs())

    def test_record_a_usage_limit(self):
        plan_, _ = self.decide(REVIEW)
        line, _ = self.record(plan_, REVIEW, AGENT_RESULT="failure",
                              USAGE_LIMIT="true", REPORT="")
        self.assertEqual(line["outcome"], "usage-limit")

    def test_long_quota_pause_is_logged_and_alerted_once(self):
        plan_, _ = self.decide(REVIEW)
        reset = int(MONDAY_1500.timestamp()) + 86400
        line, out = self.record(plan_, REVIEW, AGENT_RESULT="failure",
                                USAGE_LIMIT="true", USAGE_RESET=str(reset), REPORT="")
        self.assertEqual(line["usage_reset"], reset)
        self.assertIn("alert=quota", self.outputs())
        self.assertIn(f"alert_reset={reset}\n", self.outputs())
        with open(os.path.join(out, "alert.md"), encoding="utf-8") as file:
            self.assertIn("2026-12-15 15:00", file.read())
        held = make_plan(REVIEW, now=MONDAY_1500 + datetime.timedelta(hours=1),
                         log=[line])
        self.assertEqual(coordinator.alert(held, "quota-wait")[0], "")

    def test_record_tells_the_owner_about_a_held_pull_request(self):
        with unittest.mock.patch.object(
                coordinator, "pull_facts",
                return_value=("b" * 40, "auto/x", ["scripts/measure/"])):
            plan_, _ = self.decide(REVIEW)
        _, out = self.record(plan_, REVIEW, AGENT_RESULT="skipped")
        self.assertIn("notify_pr=175\n", self.outputs())
        with open(os.path.join(out, "notify.md"), encoding="utf-8") as file:
            self.assertIn("scripts/measure/", file.read())

    def read_outputs(self):
        """The step outputs, parsed as GitHub parses $GITHUB_OUTPUT."""
        values, lines = {}, iter(self.outputs().split("\n"))
        for line in lines:
            if "<<" in line:
                name, marker = line.split("<<", 1)
                value = []
                for body in lines:
                    if body == marker:
                        break
                    value.append(body)
                else:
                    raise AssertionError(f"no end marker for {name}")
                values[name] = "\n".join(value)
            elif "=" in line:
                name, value = line.split("=", 1)
                values[name] = value
        return values

    def test_output_passes_a_brief_with_or_without_a_final_newline(self):
        for text in ("line one\nline two", "line one\nline two\n",
                     "\n\nspaced\n\n"):
            os.remove(self.output) if os.path.exists(self.output) else None
            path = self.write("brief.md", text)
            coordinator.main(["output", "--name", "text", "--file", path])
            self.assertEqual(self.read_outputs()["text"], text, repr(text))

    def test_append_prunes_old_lines_and_keeps_the_ledger(self):
        into = os.path.join(self.root, "branch")
        record_dir = os.path.join(self.root, "rec")
        os.makedirs(into)
        os.makedirs(record_dir)
        old = record(MONDAY_1500 - datetime.timedelta(days=91), run=1)
        recent = record(MONDAY_1500 - datetime.timedelta(days=3), run=2)
        self.write("branch/runs.jsonl",
                   json.dumps(old) + "\n" + json.dumps(recent) + "\nbad\n")
        self.write("rec/line.json", json.dumps(record(MONDAY_1500, run=3)))
        self.write("rec/ledger.txt", "learned one\n\nlearned two\n")
        arguments = coordinator.main.__globals__["argparse"].Namespace(
            into=into, record=record_dir)
        coordinator.command_append(arguments, now=MONDAY_1500)
        coordinator.command_append(arguments, now=MONDAY_1500)
        with open(os.path.join(into, "runs.jsonl"), encoding="utf-8") as f:
            runs = [json.loads(line)["run"] for line in f]
        self.assertEqual(runs, [2, 3, 3])
        with open(os.path.join(into, "ledger.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "# Ledger\n\n- learned one\n"
                             "- learned two\n- learned one\n"
                             "- learned two\n")
        with open(os.path.join(into, "README.md"), encoding="utf-8") as f:
            self.assertIn("auto-research-state", f.read())



PHASE = {"design": "pub-sub", "path": "docs/designs/pub-sub.md", "of": 3,
         "number": 2, "title": "Patterns", "status": "planned", "needs": "1",
         "adds": "PSUBSCRIBE", "checks": "a test"}


class OwedTest(unittest.TestCase):
    """A run of the research loop that nobody dispatched does what is owed,
    whatever ended the runs that were to do it."""

    RED = {"action": "none", "pr": None,
           "reason": "waiting for green CI on main"}

    def setUp(self):
        self.cmd = CommandsTest()
        self.cmd.setUp()
        self.addCleanup(self.cmd.doCleanups)
        os.makedirs(os.path.join(self.cmd.root, "state"))
        # The turn of the last scheduled day is done, unless a test says
        # otherwise.
        self.done = [record(SUNDAY_0107, loop="research", kind="scheduled",
                            action="implement", agent="auto-research")]
        self.phase = {"phase": PHASE}
        self.cmd.designs.side_effect = lambda step, log, now, asked: [
            dict(step, phase=PHASE) if asked else step]

    def wake(self, step=IMPLEMENT, log=None, now=MONDAY_1500, **environment):
        self.cmd.write("state/runs.jsonl", "".join(
            json.dumps(line) + "\n"
            for line in (self.done if log is None else log)))
        with unittest.mock.patch.dict(os.environ, {
                "AUTOMATION_LOOP": "research", "EVENT": "workflow_run",
                **environment}):
            plan_, _ = self.cmd.decide(step, now=now)
        return plan_

    def line(self, plan_, outcome):
        return coordinator.log_line(plan_, outcome, run={
            "run": 1, "attempt": 1}, report={}, after=None)

    def test_a_request_outlasts_the_quota_and_a_red_main(self):
        # What happened on 2026-12-28 (runs 52262098219 and 52316366907).
        coordinator.owed.requests.return_value = ["design:pub/sub"]
        red = self.wake(self.RED)
        self.assertIsNone(red["agent"])
        line = self.line(red, "none")
        self.assertEqual((line["asked"], line["research_wait"]),
                         ("design:pub/sub", True))
        for environment in ({}, {"EVENT": "schedule"},
                            {"EVENT": "workflow_dispatch",
                             "KIND": "resume"}):
            plan_ = self.wake(log=[*self.done, line], **environment)
            self.assertEqual((plan_["agent"], plan_["phase"]),
                             ("auto-research", "pub-sub/2"))
            self.assertEqual(self.line(plan_, "success")["asked"],
                             "design:pub/sub")

    def test_a_design_the_owner_asks_for_does_not_wait_for_the_pace(self):
        reset = MONDAY_1500 + datetime.timedelta(days=6, hours=12)
        self.cmd.weekly.return_value = (0.3, int(reset.timestamp()))
        # The quota is past the share that approved phases may use.
        self.cmd.weekly.return_value = (0.9, int(reset.timestamp()))
        coordinator.design_state.return_value = self.phase
        by_hand = {"EVENT": "workflow_dispatch", "KIND": "scheduled"}
        asked = coordinator.owed.requests
        # A request that no agent answered, whatever run finds it, and the
        # owner's dispatch itself.
        asked.return_value = ["design:Pub/Sub"]
        for environment in ({}, {"EVENT": "schedule"},
                            {"EVENT": "workflow_dispatch", "KIND": "resume"}):
            plan_ = self.wake(**environment)
            self.assertEqual((plan_["agent"], plan_["phase"]),
                             ("auto-research", "pub-sub/2"), environment)
        asked.return_value = []
        plan_ = self.wake(**by_hand, HINT="design:pub/sub")
        self.assertEqual(plan_["agent"], "auto-research")
        # What the loop finds by itself waits, and so does a plain turn or an
        # improvement that the owner asked for.
        self.cmd.improve.return_value = (IMPROVE, IMPROVE["reason"])
        for requests, environment in (
                ([], {}), ([""], {}), (["improve"], {}), ([], by_hand),
                ([], dict(by_hand, HINT="improve"))):
            asked.return_value = requests
            with unittest.mock.patch.dict(os.environ, {"AUTO_IMPROVE": ""}):
                plan_ = self.wake(**environment)
            self.assertIsNone(plan_["agent"], (requests, environment))
            self.assertIn("weekly quota pace: 90%", plan_["why"])
        # Nor does a request go past what else holds an agent.
        asked.return_value = ["design:pub/sub"]
        failures = [record(MONDAY_1500 - datetime.timedelta(minutes=minutes),
                           loop="review", action="fix", pr=300 + minutes,
                           agent="auto-fix", outcome="failure")
                    for minutes in (50, 40, 30)]
        plan_ = self.wake(log=[*self.done, *failures])
        self.assertIsNone(plan_["agent"])
        self.assertIn("3 agents failed or made no progress", plan_["why"])

    def test_the_next_phase_needs_no_request(self):
        self.assertIsNone(self.wake()["agent"])
        coordinator.design_state.return_value = self.phase
        plan_ = self.wake()
        self.assertEqual((plan_["kind"], plan_["phase"]),
                         ("scheduled", "pub-sub/2"))
        # It takes no turn of the schedule.
        self.assertTrue(coordinator.scheduled_due(MONDAY_1500, [
            self.line(plan_, "success")]))

    def test_approving_a_design_asks_for_each_of_its_phases(self):
        reset = int((MONDAY_1500 + datetime.timedelta(
            days=6, hours=12)).timestamp())
        self.cmd.weekly.return_value = (0.3, reset)
        self.cmd.improve.return_value = (IMPROVE, IMPROVE["reason"])
        coordinator.design_state.return_value = self.phase
        # Nobody asked, the improvement and a turn are due, and the week's
        # quota runs ahead of its pace.
        with unittest.mock.patch.dict(os.environ, {"AUTO_IMPROVE": ""}):
            plan_ = self.wake(log=[])
            self.assertEqual((plan_["agent"], plan_["phase"]),
                             ("auto-research", "pub-sub/2"))
            # While its pull request is open the others are next, and they
            # wait for the pace.
            coordinator.design_state.return_value = {"waits": "one is open"}
            plan_ = self.wake(log=[])
        self.assertEqual((plan_["agent"], plan_["quota_wait"]), (None, True))

    def test_the_most_urgent_goes_first(self):
        stopped = record(MONDAY_1500, loop="research", action="implement",
                         agent="auto-research", outcome="unfinished",
                         phase="cluster/1")
        coordinator.owed.requests.return_value = ["design:pub/sub", ""]
        coordinator.design_state.return_value = self.phase
        def turns(log):
            return coordinator.research_turns(
                {"event": "schedule", "requested": "auto", "hint": ""},
                log, MONDAY_1500)[0]
        # The phase that is next is the one asked for by another name.
        self.assertEqual(turns([stopped]), [
            "design:cluster", "design:pub/sub", ""])
        coordinator.owed.requests.return_value = [""]
        self.assertEqual(turns([stopped]), [
            "design:cluster", "", "design:pub-sub"])
        self.assertEqual(turns(self.done), ["", "design:pub-sub"])
        # What the owner approved is next before what the loop chooses.
        coordinator.owed.requests.return_value = []
        self.assertEqual(turns([]), ["design:pub-sub", ""])

    def test_a_turn_that_a_limit_held_back_is_taken_the_next_day(self):
        # Three agents of the review loop failed early on Tuesday, so no
        # agent starts again that day.
        tuesday = MONDAY_1500.replace(hour=17)     # Tuesday 02:00 in Tokyo
        log = [*self.done, *[record(
            tuesday - datetime.timedelta(minutes=minutes), loop="review",
            action="fix", pr=number, agent="auto-fix", outcome="failure")
            for number, minutes in ((301, 50), (302, 40), (303, 30))]]
        held = self.wake(log=log, now=tuesday)
        self.assertIsNone(held["agent"])
        self.assertIn("3 agents failed or made no progress today",
                      held["why"])
        plan_ = self.wake(log=[*log, self.line(held, "none")],
                          now=tuesday + datetime.timedelta(days=1))
        self.assertEqual((plan_["kind"], plan_["action"], plan_["agent"]),
                         ("scheduled", "implement", "auto-research"))

    def test_one_that_three_agents_left_holds_up_no_other(self):
        coordinator.owed.requests.return_value = ["design:cluster"]
        design = {"action": "design", "pr": None, "reason": "cluster"}
        self.cmd.designs.side_effect = lambda step, log, now, asked: [
            design if asked else step]
        lost = self.line(self.wake(), "failure")
        self.assertEqual(lost["action"], "design")
        days = [dict(lost, time=(MONDAY_1500 - datetime.timedelta(
            days=number)).isoformat()) for number in (3, 2, 1)]
        # Two tries leave it one.
        self.assertEqual(self.wake(log=[*self.done, *days[1:]])["agent"],
                         "auto-design")
        plan_ = self.wake(log=days)
        self.assertEqual((plan_["agent"], plan_["hint"]),
                         ("auto-research", ""))
        # With nothing else to do, it goes to the owner as any step does.
        plan_ = self.wake(log=[*days, *self.done])
        self.assertEqual((plan_["agent"], plan_["needs_owner"]),
                         (None, True))
        self.assertIn("3 agents left this step where it was", plan_["why"])

    def test_one_that_three_agents_left_is_reported_behind_one_that_waits(
            self):
        # The owner asked for a design by name, and it waits.
        lost = self.line(self.wake(log=[]), "failure")
        self.assertEqual((lost["action"], lost["asked"]), ("implement", ""))
        # One since the turn became due, so the turn is still owed.
        days = [dict(lost, time=(MONDAY_1500 - datetime.timedelta(
            days=number)).isoformat()) for number in (3, 2, 1)]
        coordinator.owed.requests.return_value = ["design:pub/sub"]
        self.cmd.designs.side_effect = lambda step, log, now, asked: [
            {"action": "none", "reason": "#240 is open"} if asked else step]
        plan_ = self.wake(log=days)
        self.assertEqual((plan_["agent"], plan_["action"]),
                         (None, "implement"))
        self.assertEqual((plan_["needs_owner"], plan_["notify"]),
                         (True, True))
        self.assertIn("3 agents left this step where it was", plan_["why"])
        self.assertIn("a turn: 3 agents left it where it was",
                      plan_["reason"])
        # The log says so too, and what the step was asked for.
        line = self.line(plan_, "none")
        self.assertEqual((line["needs_owner"], line["asked"]), (True, ""))

    def test_a_pull_request_s_tries_count_whatever_the_run_s_hint(self):
        # Only the research loop's hints name work.
        lines = [record(MONDAY_1500 - datetime.timedelta(days=number),
                        loop="review", action="review", pr=175,
                        agent="auto-review", outcome="failure",
                        key=self.cmd.decide(REVIEW)[0]["key"])
                 for number in (3, 2, 1)]
        for hint in ("", "after run 5"):
            plan_ = self.wake(REVIEW, log=lines, AUTOMATION_LOOP="review",
                              HINT=hint)
            self.assertEqual((plan_["agent"], plan_["needs_owner"]),
                             (None, True))

    def test_a_phase_s_failures_are_not_the_turn_s(self):
        # Both start from main's head, so their steps have one key.
        def lost(plan_, *days):
            line = self.line(plan_, "failure")
            return [dict(line, time=(MONDAY_1500 - datetime.timedelta(
                days=number)).isoformat()) for number in days]
        turn = lost(self.wake(log=[]), 1)
        coordinator.design_state.return_value = self.phase
        built = self.wake()
        self.assertEqual((built["hint"], built["phase"]),
                         ("design:pub-sub", "pub-sub/2"))
        phase = lost(built, 4, 3, 2)
        self.assertEqual(turn[0]["key"], phase[0]["key"])
        # Three failures of the phase leave the turn its three tries, and a
        # failure of the turn takes none of the phase's.
        for log, hint in ((phase, ""), ([*phase[1:], *turn],
                                        "design:pub-sub")):
            plan_ = self.wake(log=log)
            self.assertEqual((plan_["agent"], plan_["hint"]),
                             ("auto-research", hint))
        # Also when the owner asked for the phase, so that it comes first.
        # Another name of its design is no way around its failures.
        coordinator.owed.requests.return_value = ["design:Pub/Sub"]
        plan_ = self.wake(log=phase)
        self.assertEqual((plan_["agent"], plan_["hint"]),
                         ("auto-research", ""))
        # The turn is done, and the phase alone is stalled.
        held = self.wake(log=[*self.done, *phase])
        self.assertEqual((held["agent"], held["needs_owner"]), (None, True))
        self.assertIn("3 agents left this step where it was", held["why"])
        # A phase that was built does not clear the turn's failures.
        completed = dict(phase[-1], outcome="success", time=(
            MONDAY_1500 - datetime.timedelta(hours=1)).isoformat())
        self.assertEqual(coordinator.tries(
            [*turn * 3, completed], completed["key"], "implement", ""), 3)
        self.assertEqual(coordinator.tries(
            [*phase, completed], completed["key"], "implement",
            "design:pub/sub"), 0)

    def test_a_run_that_starts_nothing_says_why_for_each(self):
        coordinator.owed.requests.return_value = ["design:pub/sub"]
        self.cmd.designs.side_effect = lambda step, log, now, asked: [
            {"action": "none", "reason": "#240 is open"} if asked else step]
        plan_ = self.wake(self.RED, log=[])
        self.assertIn("a turn: waiting for green CI on main",
                      plan_["reason"])
        self.assertIn(plan_["reason"], plan_["why"])
        # What the run is logged for is the most urgent one.
        self.assertEqual(self.line(plan_, "none")["asked"], "design:pub/sub")

    def test_one_that_cannot_start_holds_up_no_other(self):
        # A design was asked for while another one's pull request is open.
        coordinator.owed.requests.return_value = ["design:cluster"]
        self.cmd.designs.side_effect = lambda step, log, now, asked: [
            {"action": "none", "reason": "#240 is open"} if asked else step]
        plan_ = self.wake(log=[])
        self.assertEqual((plan_["action"], plan_["agent"]),
                         ("implement", "auto-research"))
        self.assertEqual(self.line(plan_, "success")["asked"], "")

    def test_only_a_turn_of_the_schedule_checks_upstream(self):
        coordinator.design_state.return_value = self.phase
        with unittest.mock.patch.object(
                coordinator, "upstream_check", return_value="u") as check, \
                unittest.mock.patch.object(
                    coordinator, "next_decisions",
                    return_value=([dict(self.RED)], False)) as decisions, \
                unittest.mock.patch("sys.stdout"):
            for log, checked in ((self.done, None), ([], "u")):
                self.cmd.write("state/runs.jsonl", "".join(
                    json.dumps(line) + "\n" for line in log))
                decisions.reset_mock()
                with unittest.mock.patch.dict(os.environ, {
                        "AUTOMATION_LOOP": "research"}):
                    coordinator.command_decide(unittest.mock.Mock(
                        state=os.path.join(self.cmd.root, "state"),
                        out=os.path.join(self.cmd.root, "plan"),
                        decision=None), now=MONDAY_1500)
                # One look at GitHub serves every candidate.
                decisions.assert_called_once_with(checked, None,
                                                  loop="research")
            check.assert_called_once()

    def test_github_s_silence_hides_no_turn_of_the_schedule(self):
        coordinator.owed.requests.side_effect = coordinator.RestError("502")
        self.assertEqual(self.wake(log=[])["agent"], "auto-research")
        self.assertIsNone(self.wake()["agent"])

    def test_the_owner_is_told_of_a_design_that_waits_for_them(self):
        held = ["pub-sub: its phase 2 was closed", "cluster: 2 runs"]
        coordinator.design_state.return_value = {
            "held": held, "waits": "; ".join(held)}
        plan_ = self.wake()
        self.assertIn("no research turn due; designs: pub-sub: its phase 2 "
                      "was closed; cluster: 2 runs", plan_["why"])
        # The Record job reads a line for each design.
        self.assertRegex(self.cmd.outputs(), "waits_for_owner<<(EOF_.*)\n"
                         + "\n".join(held) + "\n\\1\n")
        coordinator.design_state.return_value = {"waits": "one is open"}
        self.assertNotIn("waits_for_owner", self.wake())


class DesignTest(unittest.TestCase):
    """A large feature: a design first, then a pull request a phase."""

    BRANCH = "auto/design-2026-12-13-42"

    def setUp(self):
        self.design_state = coordinator.design_state
        self.cmd = CommandsTest()
        self.cmd.setUp()
        self.addCleanup(self.cmd.doCleanups)

    def turn(self, found, log="", hint="", step=None):
        """A scheduled research turn, with designs.state()'s answer."""
        os.makedirs(os.path.join(self.cmd.root, "state"), exist_ok=True)
        self.cmd.write("state/runs.jsonl", log)
        self.cmd.designs.side_effect = self.cmd.design_turn
        coordinator.design_state.side_effect = self.design_state
        with unittest.mock.patch.object(coordinator, "Rest"), \
                unittest.mock.patch.object(
                    coordinator.designs, "state",
                    side_effect=found if callable(found) or
                    isinstance(found, Exception)
                    else lambda *_: found) as state, \
                unittest.mock.patch.dict(os.environ, {
                    "AUTOMATION_LOOP": "research", "HINT": hint,
                    "EVENT": "workflow_dispatch"}):
            plan_, out = self.cmd.decide(step or IMPLEMENT, now=SUNDAY_0107)
        self.state = state
        return plan_, coordinator.read_text(os.path.join(out, "brief.md"))

    def test_a_feature_turn_proposes_a_design(self):
        plan_, brief = self.turn({"design": True})
        self.assertEqual((plan_["agent"], plan_["action"], plan_["branch"]),
                         ("auto-design", "design", self.BRANCH))
        self.assertIn("Choose the feature yourself", brief)
        self.assertIn(f"Push only to the branch `{self.BRANCH}`", brief)
        self.assertIn("agent=auto-design\n", self.cmd.outputs())

    def test_the_next_turn_is_a_performance_one(self):
        log = json.dumps({"time": "2026-12-10T00:00:00+00:00", "mode": "live",
                          "ref": "main", "action": "design", "agent":
                          "auto-design", "focus": "feature",
                          "outcome": "success"}) + "\n"
        plan_, _ = self.turn({"design": True}, log=log)
        self.assertEqual((plan_["action"], plan_["focus"]),
                         ("implement", "performance"))
        self.state.assert_not_called()

    def test_a_phase_of_an_approved_design_is_built(self):
        find = {"id": "f1"}
        with unittest.mock.patch.object(coordinator, "gather_finds",
                                        return_value=[find]), \
                unittest.mock.patch.object(coordinator, "finds_section",
                                           return_value="FINDS"):
            plan_, brief = self.turn({"phase": PHASE})
        self.assertEqual(
            (plan_["agent"], plan_["focus"], plan_["phase"], plan_["branch"]),
            ("auto-research", "feature", "pub-sub/2",
             "auto/phase-pub-sub-2-42"))
        self.assertIn('Build phase 2 of 3, "Patterns", of '
                      "`docs/designs/pub-sub.md`", brief)
        self.assertIn("`Design-Phase: pub-sub/2`", brief)
        # A target it cannot meet ends the tries, and has a way out.
        self.assertIn("measure again, at most twice. If it still misses, "
                      "stop: open step 4's pull request",
                      " ".join(brief.split()))
        self.assertNotIn("Take the first one that no open", brief)
        self.assertNotIn("FINDS", brief)
        line = coordinator.log_line(plan_, "success", run={}, report={},
                                    after=None)
        self.assertEqual(line["phase"], "pub-sub/2")

    def test_a_phase_that_a_limit_stopped_gets_its_work_back(self):
        plan_, _ = self.turn({"phase": PHASE})
        stopped = coordinator.log_line(
            plan_, "usage-limit", run={"run": 77, "attempt": 1}, report={},
            after=plan_["key"])
        stopped["time"] = "2026-12-12T06:00:00+00:00"
        log = json.dumps(stopped) + "\n"
        plan_, _ = self.turn({"phase": PHASE}, log=log)
        self.assertEqual((plan_["phase"], plan_["unfinished"]),
                         ("pub-sub/2", 77))
        # Other work is planned without it.
        for found, step in (({"phase": dict(PHASE, number=3)}, None),
                            ({"design": True}, None),
                            (coordinator.RestError("500"), None),
                            ({}, {"action": "upgrade", "pr": None,
                                  "reason": "behind"})):
            plan_, _ = self.turn(found, log=log, step=step)
            self.assertTrue(plan_["agent"], plan_)
            self.assertNotIn("unfinished", plan_)

    TURNS = (       # designs.state()'s answer, and the turn it makes
        ({"waits": "none"}, ("implement", "performance", None)),
        ({"waits": "none"}, ("implement", "feature", None)),
        ({"phase": PHASE}, ("implement", "feature", "pub-sub/2")),
        ({"design": True}, ("design", "feature", None)))

    def runs(self, found, kind, results):
        """The log lines of runs in a row that saved their work and opened
        no pull request, each of the turn `kind` and with the work of the
        last that saved any: one "lost" saved none. The days and main's
        commits differ, so that no cap for failures holds the next."""
        rows, last = [], None
        if kind[1] == "performance":
            rows.append(record(SUNDAY_0107 - datetime.timedelta(days=9),
                               loop="research", action="implement",
                               focus="feature", agent="auto-research"))
        for number, result in enumerate(results, 1):
            coordinator.write_text(self.cmd.output, "")
            plan_, _ = self.turn(found, log="".join(
                json.dumps(row) + "\n" for row in rows))
            self.assertEqual((plan_["action"], plan_["focus"],
                              plan_.get("phase")), kind)
            self.assertEqual(plan_.get("unfinished"), last)
            self.assertIn(f"unfinished={last or ''}\nunfinished_from="
                          f"{'unfinished' if last else ''}\n",
                          self.cmd.outputs())
            with unittest.mock.patch.object(coordinator, "opened_key",
                                            return_value=plan_["key"]):
                line, _ = self.cmd.record(
                    plan_, {}, SAVED="" if result == "lost" else "true",
                    AGENT_RESULT="failure" if result == "lost" else result,
                    RUN_ID=str(70 + number), REPORT=json.dumps(
                        {"done": False}) if result == "success" else "")
            if result != "lost":
                last = line["run"]
            rows.append(dict(line, key=f"k{number}", time=(
                SUNDAY_0107 - datetime.timedelta(days=8 - number)
                ).isoformat()))
            yield line, rows

    def test_an_agent_that_is_not_done_keeps_its_turn(self):
        for found, kind in self.TURNS:
            with self.subTest(kind=kind):
                said = []
                for line, rows in self.runs(found, kind, ["success"] * 3):
                    over = line["outcome"] == "no-progress"
                    said.append((line["outcome"], line["stops"]))
                    # Until then the next run starts at once, no design
                    # waits two weeks, and no phase is held.
                    self.assertIn(f"chain={'false' if over else 'true'}\n",
                                  self.cmd.outputs())
                    self.assertEqual(coordinator.designs.spent(
                        [line], SUNDAY_0107), over and kind[0] == "design")
                    self.assertEqual(coordinator.designs.fruitless([line]),
                                     {kind[2]: 1} if over and kind[2] else {})
                    self.assertEqual(coordinator.implement_focus(rows) !=
                                     kind[1], over)
                self.assertEqual(said, [("unfinished", 1), ("unfinished", 2),
                                        ("no-progress", 3)])

    def test_an_agent_that_failed_gets_its_work_back_too(self):
        for found, kind in self.TURNS:
            with self.subTest(kind=kind):
                said = [line["outcome"] for line, _ in self.runs(
                    found, kind, ["failure", "success"])]
                self.assertEqual(said, ["failure", "unfinished"])

    def test_a_lost_run_keeps_the_turn_whose_work_it_had(self):
        # The next one has the same focus, and the work of the run before
        # the lost one (runs() checks both), three times at most.
        for found, kind in self.TURNS:
            for results, expected in (
                    (["success", "lost", "success"],
                     [("unfinished", 1), ("failure", 2), ("no-progress", 3)]),
                    (["failure", "lost", "lost"],
                     [("failure", 1), ("failure", 2), ("failure", 3)])):
                if (kind[0] == "design" and results.count("success") <
                        coordinator.designs.FAILURES):
                    continue        # so many failures end a design's turn
                with self.subTest(kind=kind, results=results):
                    said = []
                    for line, rows in self.runs(found, kind, results):
                        said.append((line["outcome"], line["stops"]))
                        self.assertEqual(coordinator.implement_focus(rows) !=
                                         kind[1], line["stops"] == 3)
                    self.assertEqual(said, expected)
        # One that had no work to go on from took its turn, as before.
        found, kind = self.TURNS[1]
        (line, rows), = self.runs(found, kind, ["lost"])
        self.assertNotIn("stops", line)
        self.assertEqual(coordinator.implement_focus(rows), "performance")

    def test_a_limit_between_two_stops_does_not_start_the_count_again(self):
        def goes_on(line, **environment):
            log = json.dumps(dict(line, time=(
                SUNDAY_0107 - datetime.timedelta(days=1)).isoformat())
                ) + "\n" if line else ""
            plan_, _ = self.turn({"phase": PHASE}, log=log)
            with unittest.mock.patch.object(coordinator, "opened_key",
                                            return_value=plan_["key"]):
                return self.cmd.record(plan_, {}, AGENT_RESULT="success",
                                       SAVED="true", **environment)[0]
        line, said = None, []
        for environment in ({}, {"USAGE_LIMIT": "true"}, {},
                            {"REFUSED": "true"}, {}):
            line = goes_on(line, **environment)
            said.append((line["outcome"], line["stops"]))
        self.assertEqual(said, [
            ("unfinished", 1), ("usage-limit", 1), ("unfinished", 2),
            ("refused", 2), ("no-progress", 3)])

    def test_a_phase_that_runs_cannot_build_gives_the_turn_back(self):
        # Each from another main commit, so STEP_ATTEMPTS counts neither.
        log = "".join(json.dumps({
            "time": f"2026-12-0{day}T00:00:00+00:00", "mode": "live",
            "ref": "main", "action": "implement", "agent": "auto-research",
            "focus": "feature", "phase": "pub-sub/2", "key": f"k{day}",
            "outcome": "no-progress"}) + "\n" for day in (3, 5))
        log += json.dumps({
            "time": "2026-12-08T00:00:00+00:00", "mode": "live",
            "ref": "main", "action": "implement", "agent": "auto-research",
            "focus": "performance", "outcome": "success"}) + "\n"
        design = {"title": "Pub/sub", "problems": [],
                  "phases": [dict(PHASE, number=1, status="built",
                                  needs="none"), PHASE]}
        with unittest.mock.patch.object(coordinator.designs, "load",
                                        return_value={"pub-sub": design}):
            plan_, brief = self.turn(coordinator.designs.state, log=log)
            self.assertEqual((plan_["agent"], plan_["focus"]),
                             ("auto-research", "feature"))
            self.assertNotIn("phase", plan_)
            self.assertIn("pub-sub: 2 runs in a row opened no pull request "
                          "for its phase 2", plan_["reason"])
            self.assertNotIn("one phase of an approved design", brief)
            plan_, _ = self.turn(coordinator.designs.state, log=log,
                                 hint="design:pub/sub")
            self.assertEqual(plan_["phase"], "pub-sub/2")

    def test_the_owner_asks_for_one(self):
        plan_, brief = self.turn({"design": True}, hint="design:cluster mode",
                                 step={"action": "upgrade", "pr": None,
                                       "reason": "behind"})
        self.assertEqual(plan_["action"], "design")
        self.assertIn("The owner asks for: cluster mode.", brief)
        self.cmd.improve.assert_not_called()
        plan_, _ = self.turn({"waits": "one is open"}, hint="design:cluster")
        self.assertIsNone(plan_["agent"])
        self.assertIn("one is open", plan_["reason"])

    def test_without_github_it_stays_a_feature_turn(self):
        plan_, brief = self.turn(coordinator.RestError("500"))
        self.assertEqual((plan_["agent"], plan_["focus"]),
                         ("auto-research", "feature"))
        self.assertIn("designs: error: reading them", plan_["reason"])

    def test_who_takes_a_step_on_a_design(self):
        correction = {"branch": "auto/phase-a-2-7", "design": True}
        code = {"branch": "auto/phase-a-2-7", "design": False}
        for step, agent in (
                ({"action": "review", "branch": self.BRANCH},
                 "auto-design-review"),
                ({"action": "final-check", "branch": self.BRANCH},
                 "auto-design-review"),
                ({"action": "fix", "branch": self.BRANCH}, "auto-design"),
                ({"action": "ready", "branch": self.BRANCH}, "auto-design"),
                ({"action": "close", "branch": self.BRANCH}, "auto-design"),
                ({"action": "fix-ci", "branch": self.BRANCH}, "auto-fix"),
                (dict(correction, action="review"), "auto-design-review"),
                (dict(correction, action="fix"), "auto-design"),
                (dict(code, action="review"), "auto-review"),
                (dict(code, action="fix"), "auto-fix")):
            with self.subTest(step=step):
                step = dict({"design": True}, pr=250, reason="due", **step)
                plan_ = make_plan(step, head="b" * 40,
                                  pr_branch=step["branch"])
                self.assertEqual(plan_["agent"], agent)
                brief = coordinator.brief(
                    dict(plan_, loop="review"), step,
                    coordinator.agent_definition(agent))
                self.assertEqual("builds a phase of a design" in brief,
                                 step["branch"] != self.BRANCH and
                                 agent in ("auto-review", "auto-fix"))
                self.assertEqual(coordinator.REVIEW_MARKER in
                                 brief.split("# This run", 1)[1],
                                 agent in coordinator.REVIEW_AGENTS)
                self.assertEqual("Push nothing" in brief,
                                 agent in coordinator.REVIEW_AGENTS)

    def test_a_turn_that_finds_nothing_worth_it_is_complete(self):
        plan_ = {"loop": "research", "action": "design", "pr": None,
                 "agent": "auto-design", "mode": "live", "key": "k",
                 "why": "due"}
        report = {"done": True, "summary": "none", "pr": None,
                  "ledger": ["2026-12-13 · cluster · too early"]}
        for change, outcome in (({}, "rejected"), ({"ledger": []},
                                                   "no-progress"),
                                ({"done": False}, "no-progress")):
            self.assertEqual(coordinator.classify(
                plan_, "success", False, "k", report=dict(report, **change)),
                outcome)

    def test_its_pull_requests_labels(self):
        only = [{"filename": "docs/designs/a.md"}]
        for branch, files, kind in (
                (self.BRANCH, only, "design"),
                ("auto/phase-a-2-7", only, "design"),
                ("auto/phase-a-2-7", only + [{"filename": "server/x.cpp"}],
                 "feature")):
            self.assertEqual(coordinator.pr_kind(branch, "", files), kind)
        self.assertIn("design", coordinator.KIND_LABELS)


class AlertTest(unittest.TestCase):
    def test_the_streak_runs_back_to_the_last_progress(self):
        log = [record(MONDAY_1500, action="review", pr=1, run=1),
               record(MONDAY_1500, action="fix", pr=1, run=2,
                      outcome="failure"),
               record(MONDAY_1500, action="fix", pr=1, run=3,
                      outcome="usage-limit"),
               record(MONDAY_1500, action="none", run=4, outcome="none"),
               record(MONDAY_1500, action="review", pr=2, run=5,
                      outcome="decide-error"),
               record(MONDAY_1500, action="fix", pr=1, run=6,
                      outcome="no-progress")]
        self.assertEqual([r["run"] for r in coordinator.failure_streak(log)],
                         [2, 5, 6])
        self.assertEqual(coordinator.failure_streak(log[:1]), [])

    def test_the_third_failure_raises_and_progress_clears(self):
        streak = [{"time": "t", "action": "fix", "pr": 1,
                   "outcome": "failure", "run": n} for n in (1, 2)]
        plan_ = dict(make_plan(REVIEW), streak=streak)
        action, rows = coordinator.alert(plan_, "failure")
        self.assertEqual((action, len(rows)), ("raise", 3))
        self.assertEqual(coordinator.alert(dict(plan_, streak=streak[:1]),
                                           "failure")[0], "")
        self.assertEqual(coordinator.alert(plan_, "success"), ("clear", []))
        # A usage limit or a run with nothing to do changes nothing.
        for outcome in ("usage-limit", "none", "skipped"):
            self.assertEqual(coordinator.alert(plan_, outcome)[0], "")
        # Only main's live runs raise one.
        for other in ({"mode": "dry-run"}, {"ref": "feature"},
                      {"kind": "smoke"}):
            self.assertEqual(coordinator.alert(dict(plan_, **other),
                                               "failure"), ("", []))
        body = coordinator.alert_body(rows, "https://x/runs/9")
        self.assertIn("last 3 runs failed", body)
        self.assertIn("| review | #175 | failure | [this run](https://x/runs/9) |",
                      body)


class FocusTest(unittest.TestCase):
    def test_implementation_runs_take_turns_a_feature_first(self):
        self.assertEqual(coordinator.implement_focus([]), "feature")
        done = record(MONDAY_1500, action="implement", focus="feature",
                      agent="auto-implement")
        self.assertEqual(coordinator.implement_focus([done]), "performance")
        # A run that did nothing still took its turn.
        stuck = dict(done, focus="performance", outcome="no-progress")
        self.assertEqual(coordinator.implement_focus([done, stuck]),
                         "feature")
        # One a limit or a cancel cut short keeps it.
        for outcome in ("usage-limit", "cancelled", "skipped", "none"):
            cut = dict(done, focus="performance", outcome=outcome)
            self.assertEqual(coordinator.implement_focus([done, cut]),
                             "performance", outcome)
        # And so does one whose work is saved, a few times in a row.
        for outcome in ("failure", "no-progress"):
            for stops, focus in ((0, "feature"), (1, "performance"),
                                 (2, "performance"), (3, "feature")):
                cut = dict(done, focus="performance", outcome=outcome,
                           stops=stops)
                self.assertEqual(coordinator.implement_focus([done, cut]),
                                 focus, (outcome, stops))
        # Other steps do not count.
        other = record(MONDAY_1500, action="review", focus="feature")
        self.assertEqual(coordinator.implement_focus([other]), "feature")

    def test_only_attempts_on_completed_turns_use_priority(self):
        done = record(MONDAY_1500, action="implement", agent="auto-implement",
                      focus="performance", attempted_finds=["eval-1-a-t-1"])
        self.assertEqual(coordinator.attempted_finds([done]), {"eval-1-a-t-1"})
        stuck = dict(done, outcome="no-progress", attempted_finds=["eval-2-a-t-1"])
        self.assertEqual(coordinator.attempted_finds([done, stuck]),
                         {"eval-1-a-t-1", "eval-2-a-t-1"})
        # One a limit or a cancel cut short never started on them.
        for outcome in ("usage-limit", "cancelled", "skipped", "none"):
            cut = dict(done, outcome=outcome)
            self.assertEqual(coordinator.attempted_finds([cut]), set(), outcome)
        # Other steps, and a damaged line, offer none.
        review = dict(done, action="review")
        damaged = [dict(done, attempted_finds="eval-1-a-t-1"),
                   dict(done, attempted_finds=[{"id": "eval-1-a-t-1"}])]
        self.assertEqual(coordinator.attempted_finds([review] + damaged), set())

    def test_the_plan_the_log_and_the_brief_carry_it(self):
        log = [record(MONDAY_1500, action="implement", focus="feature",
                      agent="auto-implement")]
        plan_ = make_plan(IMPLEMENT, kind="scheduled", log=log)
        self.assertEqual(plan_["focus"], "performance")
        line = coordinator.log_line(plan_, "success", run={}, report={},
                                    after=None)
        self.assertEqual(line["focus"], "performance")
        text = coordinator.brief(plan_, IMPLEMENT, "You implement.")
        self.assertIn("## This run's focus: performance", text)
        feature = make_plan(IMPLEMENT, kind="scheduled")
        text = coordinator.brief(feature, IMPLEMENT, "You implement.")
        self.assertIn("## This run's focus: a Redis feature", text)
        self.assertIn("redis_gaps.py --limit 20", text)
        # Only an implementation run that may start has one.
        for held in (make_plan(IMPLEMENT), make_plan(REVIEW)):
            self.assertNotIn("focus", held)
            self.assertNotIn("focus", coordinator.log_line(
                held, "none", run={}, report={}, after=None))
        self.assertNotIn("This run's focus",
                         coordinator.brief(make_plan(REVIEW), REVIEW,
                                           "Review."))



class ParallelTest(unittest.TestCase):
    FIX = {"action": "fix", "pr": 179, "reason": "round 1"}
    REVIEW_2 = {"action": "review", "pr": 191, "round": 1, "reason": "r"}

    def test_the_other_agent_takes_the_next_step_on_another_pr(self):
        steps = [REVIEW, {"action": "review", "pr": 191}, self.FIX,
                 IMPLEMENT]
        self.assertEqual(coordinator.second_step(steps, REVIEW), self.FIX)
        # Never the same pull request, never a bare benchmark run.
        self.assertIsNone(coordinator.second_step(
            [REVIEW, {"action": "fix", "pr": 175}], REVIEW))
        self.assertIsNone(coordinator.second_step(
            [REVIEW, {"action": "fix", "pr": 179,
                      "dispatch": "benchmark"}], REVIEW))
        # New work beside a review: the pipeline.
        self.assertEqual(coordinator.second_step([REVIEW, IMPLEMENT], REVIEW),
                         IMPLEMENT)
        self.assertIsNone(coordinator.second_step(
            [{"action": "none"}, IMPLEMENT], {"action": "none"}))

    def test_the_second_plan_keeps_its_pull_requests_cap(self):
        env = {"mode": "live", "run_number": 42, "ref": "main"}
        first = make_plan(REVIEW)
        with unittest.mock.patch.object(
                coordinator, "pull_facts",
                return_value=("e" * 40, "auto/x", [])), \
                unittest.mock.patch.object(coordinator, "Rest"):
            second, step = coordinator.plan_second(
                [REVIEW, self.FIX], REVIEW, first, kind="event", env=env,
                log=[], now=MONDAY_1500)
            self.assertEqual((second["agent"], second["pr"], step),
                             ("auto-fix", 179, self.FIX))
            today = [record(MONDAY_1500, agent="auto-fix", action="fix",
                            pr=self.FIX["pr"])
                     for _ in range(coordinator.DAILY_AGENT_CAP)]
            self.assertIsNone(coordinator.plan_second(
                [REVIEW, self.FIX], REVIEW, make_plan(REVIEW, log=today),
                kind="event", env=env, log=today, now=MONDAY_1500))
            # New work waits for a scheduled run even beside a review.
            self.assertIsNone(coordinator.plan_second(
                [REVIEW, IMPLEMENT], REVIEW, first, kind="event", env=env,
                log=[], now=MONDAY_1500))
            second, _ = coordinator.plan_second(
                [REVIEW, IMPLEMENT], REVIEW,
                make_plan(REVIEW, kind="scheduled"), kind="scheduled",
                env=env, log=[], now=MONDAY_1500)
            self.assertEqual(second["action"], "implement")

    def test_new_work_made_progress_once_its_pr_exists(self):
        plan_ = make_plan(IMPLEMENT, kind="scheduled")
        rest = unittest.mock.Mock()
        rest.get.return_value = [{"number": 205}]
        self.assertEqual(coordinator.opened_key(rest, plan_), "opened #205")
        self.assertIn(f"head=Amadeus-cyf:{plan_['branch']}",
                      rest.get.call_args.args[0])
        rest.get.return_value = []
        self.assertEqual(coordinator.opened_key(rest, plan_), plan_["key"])
        rest.get.side_effect = coordinator.RestError("down")
        self.assertIsNone(coordinator.opened_key(rest, plan_))


class WeeklyReadingTest(unittest.TestCase):
    RESET = 1798516800  # 2026-12-29 04:00 UTC
    NOW = datetime.datetime(2026, 12, 22, 9, 0, tzinfo=UTC)

    def archive(self, used):
        """A transcript's archive whose last turn read `used` of the week."""
        events = [{"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour",
            "unifiedWindows": {"seven_day": {
                "utilization": share, "resetsAt": self.RESET}}}}
                  for share in (0.01, used)]
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as file:
            file.writestr("claude-execution-output.json", json.dumps(
                events + [{"type": "result", "is_error": False}]))
        return data.getvalue()

    def rest(self, artifacts, archives):
        rest = unittest.mock.Mock()
        rest.get_all.side_effect = lambda path, key: artifacts[
            int(path.split("/")[-2])]
        rest.download.side_effect = lambda path: archives[
            int(path.split("/")[-2])]
        return rest

    def agent(self, hours, run, **fields):
        return record(self.NOW - datetime.timedelta(hours=hours),
                      **dict({"agent": "auto-review", "run": run}, **fields))

    def test_the_newest_agents_transcript_gives_the_reading(self):
        log = [self.agent(3, 6), self.agent(2, 7),
               self.agent(1, 7, agent="auto-implement", slot=2),
               # None of these wrote a Claude transcript.
               self.agent(0.5, 8, agent=None, outcome="quota-wait"),
               self.agent(0.4, 9, outcome="dry-run"),
               self.agent(0.3, 10, provider="other"),
               {"time": "long ago", "agent": "auto-review", "run": 11}]
        rest = self.rest(
            {7: [{"id": 70, "name": "transcript"},
                 {"id": 71, "name": "transcript-2"}]},
            {70: self.archive(0.12), 71: self.archive(0.13)})
        self.assertEqual(coordinator.weekly_reading(rest, log, self.NOW),
                         (0.13, self.RESET))
        rest.get_all.assert_called_once_with(
            f"repos/{coordinator.REPOSITORY}/actions/runs/7/artifacts",
            key="artifacts")
        rest.download.assert_called_once_with(
            f"repos/{coordinator.REPOSITORY}/actions/artifacts/71/zip")

    def test_a_transcript_that_cannot_be_read_leaves_it_to_an_older(self):
        log = [self.agent(n, n) for n in (5, 4, 3, 2, 1)]
        one = [{"id": 10, "name": "transcript"}]
        artifacts = {
            1: [],                                           # none kept
            2: [dict(one[0], expired=True)],                 # expired
            3: one, 4: one, 5: one}
        rest = self.rest(artifacts, {10: self.archive(0.4)})
        self.assertEqual(coordinator.weekly_reading(rest, log, self.NOW),
                         (0.4, self.RESET))
        self.assertEqual(rest.get_all.call_count, 3)
        # Two attempts' transcripts, one too large, a broken archive, an
        # API error: after READING_TRIES agents there is no reading.
        artifacts[3] = one + one
        artifacts[4] = [dict(one[0], size_in_bytes=10**9)]
        rest = self.rest(artifacts, {10: b"not a zip"})
        for agents in (log[2:], log[1:2], log[:1]):
            self.assertIsNone(
                coordinator.weekly_reading(rest, agents, self.NOW))
        self.assertEqual(rest.get_all.call_count, 3 + 1 + 1)
        rest.get_all.side_effect = coordinator.RestError("down")
        self.assertIsNone(coordinator.weekly_reading(rest, log, self.NOW))
        self.assertEqual(rest.get_all.call_count, 5 + 3)
        # An answer of another shape is no reading either.
        rest.get_all.side_effect = lambda path, key: ["artifact"]
        self.assertIsNone(coordinator.weekly_reading(rest, log, self.NOW))

    def test_agents_of_more_than_a_week_ago_are_not_read(self):
        rest = self.rest({}, {})
        log = [self.agent(169, 1), self.agent(170, 2)]
        self.assertIsNone(coordinator.weekly_reading(rest, log, self.NOW))
        rest.get_all.assert_not_called()


class FindsTest(unittest.TestCase):
    FIND = {"id": "eval-7-candidate-bulk-reply-copy-1", "task": "t",
            "target": "instructions/collections", "measured_pct": 10.7,
            "change": "a digit table", "summary": "s",
            "patch": "eval-7-candidate-bulk-reply-copy-1.diff"}

    def test_decide_saves_the_untaken_finds_for_the_agent(self):
        rest = unittest.mock.Mock()
        rest.get.return_value = [
            {"head": {"ref": "auto/x"}, "title": "t",
             "body": "from eval-1-candidate-old-1"},
            {"head": {"ref": "feature"}, "title": "", "body": None}]
        with tempfile.TemporaryDirectory() as out, \
                unittest.mock.patch.object(
                    coordinator.handoff, "gather",
                    return_value=[(self.FIND, "+++ b/a.cpp\n")]) as gather:
            listed = coordinator.gather_finds(rest, MONDAY_1500,
                                              "ledger text", out)
            taken = gather.call_args.args[3]
            self.assertIn("ledger text", taken)
            self.assertIn("eval-1-candidate-old-1", taken)
            with open(os.path.join(out, "finds", self.FIND["patch"]),
                      encoding="utf-8") as file:
                self.assertEqual(file.read(), "+++ b/a.cpp\n")
        self.assertEqual(listed[0]["id"], self.FIND["id"])
        self.assertNotIn("summary", listed[0])
        rest.get.side_effect = coordinator.RestError("down")
        self.assertEqual(coordinator.gather_finds(rest, MONDAY_1500, "",
                                                  "/nowhere"), [])

    def test_the_pull_requests_read_cover_as_long_as_a_find_lasts(self):
        def pull(days, body=""):
            opened = MONDAY_1500 - datetime.timedelta(days=days)
            return {"head": {"ref": "auto/x"}, "title": "t", "body": body,
                    "created_at": opened.strftime("%Y-%m-%dT%H:%M:%SZ")}

        # 100 pull requests in two weeks, as in 2026-12 (50 in 14 days,
        # #163 to #212): the pull request that names a 20-day-old find is
        # on the second page, which ends past the 30 days a find lasts.
        named = pull(20, "from eval-1-candidate-old-1")
        pages = {1: [pull(14 * n / 100) for n in range(100)],
                 2: ([pull(15)] * 40 + [named] + [pull(29)] * 40
                     + [pull(31)] * 19),
                 3: [pull(40, "eval-9-never-read")]}
        asked = []

        def get(path):
            asked.append(path)
            return pages[int(path.rsplit("page=", 1)[1])]

        rest = unittest.mock.Mock()
        rest.get.side_effect = get
        with tempfile.TemporaryDirectory() as out, \
                unittest.mock.patch.object(coordinator.handoff, "gather",
                                           return_value=[]) as gather:
            self.assertEqual(coordinator.gather_finds(
                rest, MONDAY_1500, "ledger text", out), [])
        taken = gather.call_args.args[3]
        self.assertIn("eval-1-candidate-old-1", taken)
        self.assertNotIn("eval-9-never-read", taken)
        self.assertEqual(asked, [
            f"repos/{coordinator.REPOSITORY}/pulls?state=all&sort=created"
            f"&direction=desc&per_page=100&page={page}" for page in (1, 2)])
        # A page without the date it is cut by offers no find, as any
        # other error does.
        pages[1] = [dict(pull(1), created_at="soon")] * 100
        with unittest.mock.patch.object(coordinator.handoff,
                                        "gather") as gather:
            self.assertEqual(coordinator.gather_finds(
                rest, MONDAY_1500, "", "/nowhere"), [])
        gather.assert_not_called()

    def test_only_reported_ids_from_the_plan_count_in_either_slot(self):
        names = ["eval-7-a-t-1", "eval-8-a-t-1"]
        for slot in (1, 2):
            plan = dict(make_plan(IMPLEMENT, kind="scheduled"), slot=slot,
                        finds=[dict(self.FIND, id=name) for name in names])
            self.assertIn("attempted_finds", coordinator.report_schema(plan)["properties"])
            for reported, expected in (([names[1], "unknown", names[1]], [names[1]]),
                                       ([], []), (None, []), (names[0], [])):
                line = coordinator.log_line(plan, "success", run={},
                    report={"attempted_finds": reported}, after=None)
                self.assertEqual(line["finds"], names)
                self.assertEqual(coordinator.attempted_finds([line]), set(expected))

    def test_the_brief_and_the_log_name_them(self):
        plan_ = dict(make_plan(IMPLEMENT, kind="scheduled"),
                     focus="performance", finds=[self.FIND])
        text = coordinator.brief(plan_, IMPLEMENT, "You implement.")
        self.assertIn("## Real gains the evaluations found", text)
        self.assertIn("+10.7% on `instructions/collections`", text)
        self.assertIn("$RUNNER_TEMP/plan/finds/" + self.FIND["patch"], text)
        line = coordinator.log_line(plan_, "success", run={}, report={},
                                    after=None)
        self.assertEqual(line["finds"], [self.FIND["id"]])
        plain = make_plan(IMPLEMENT, kind="scheduled")
        self.assertNotIn("Real gains", coordinator.brief(
            plain, IMPLEMENT, "You implement."))



class KindLabelTest(unittest.TestCase):
    TABLE = [{"filename": "server/commands/command.cpp",
              "patch": '@@ -1 +1,2 @@\n+    WriteCommand("HGETEX", h, VariableArity(3), OneKey()),\n'}]

    def test_each_kind_by_its_rule(self):
        kind = coordinator.pr_kind
        self.assertEqual(kind("auto/fix-ci-4a52f14", "", []), "ci fix")
        self.assertEqual(kind("auto/fix-flake-4a52f14", "", []), "ci fix")
        self.assertEqual(kind("auto/2026-12-17-upgrade-153", "", []),
                         "upgrade")
        self.assertEqual(kind("auto/2026-12-17-implement-9",
                              "x\nBenchmark-Targets: instructions/x\n", []),
                         "performance")
        self.assertEqual(kind("auto/2026-12-17-implement-9", "", self.TABLE),
                         "feature")
        # A command table edit that adds no command is not a feature.
        edit = [{"filename": "server/commands/command.cpp",
                 "patch": "+  // a comment\n"}]
        self.assertEqual(kind("auto/2026-12-17-implement-9", "", edit),
                         "other")

    def test_only_unlabeled_auto_prs_from_here_get_one(self):
        repo = {"full_name": coordinator.REPOSITORY}
        pulls = [
            {"number": 1, "head": {"ref": "auto/fix-ci-a", "repo": repo},
             "labels": []},
            {"number": 2, "head": {"ref": "auto/2026-12-17-implement-9",
                                   "repo": repo},
             "labels": [{"name": "autoresearch: feature"}]},
            {"number": 3, "head": {"ref": "feature", "repo": repo},
             "labels": []},
            {"number": 4, "head": {"ref": "auto/x", "repo": None},
             "labels": []},
            {"number": 5, "head": {"ref": "auto/2026-12-17-implement-9",
                                   "repo": repo}, "labels": [], "body": ""},
            # A label's former name still counts.
            {"number": 6, "head": {"ref": "auto/fix-ci-b", "repo": repo},
             "labels": [{"name": "autoresearch: ci fix"}]}]
        rest = unittest.mock.Mock()
        rest.get_all.side_effect = lambda path: (
            pulls if path.endswith("state=open") else self.TABLE)
        self.assertEqual(coordinator.unlabeled_kinds(rest),
                         [(1, "ci fix"), (5, "feature")])
        with tempfile.TemporaryDirectory() as folder, \
                unittest.mock.patch.object(coordinator, "Rest",
                                           return_value=rest):
            out = os.path.join(folder, "labels.tsv")
            coordinator.main(["labels", "--out", out])
            with open(out, encoding="utf-8") as file:
                lines = file.read().splitlines()
        self.assertEqual(lines[0].split("\t")[:4],
                         ["add", "1", "auto-fix: ci fix", "d73a4a"])
        self.assertEqual(len(lines), 2)

    def improvement(self, title, *labels, ref="improve/2026-12-20-41"):
        """GitHub with one improvement: a fix of a run issue, a practice
        since reverted, and a newer model."""
        commits = [
            {"sha": digit * 40, "parents": [{}], "files": [
                {"filename": file}], "commit": {"message": message}}
            for digit, file, message in (
                ("a", "x.py", "Fix\n\nKind: run issue"),
                ("b", "y.md", "Practice\n\nKind: agent knowledge"),
                ("c", "models.json", "Next"),
                ("d", "y.md", f"R\n\nThis reverts commit {'b' * 40}."))]
        commits[2]["files"][0]["filename"] = improve_evals.models.FILE
        base = f"repos/{coordinator.REPOSITORY}"
        rest = unittest.mock.Mock()
        rest.get_all.side_effect = lambda path: {
            f"{base}/pulls?state=open": [
                {"number": 240, "title": title, "head": {
                    "ref": ref, "repo": {
                        "full_name": coordinator.REPOSITORY}},
                 "labels": [{"name": name} for name in labels]}],
            f"{base}/pulls/240/commits": commits}[path]
        rest.get.side_effect = lambda path: next(
            entry for entry in commits if path.endswith(entry["sha"]))
        return rest

    def test_an_improvements_title_and_labels_follow_its_changes(self):
        rest = self.improvement(
            "[self-improve: run issue, agent knowledge] Automation: x",
            "auto-loop", "self-improve: run issue",
            "self-improve: agent knowledge")
        self.assertEqual(coordinator.improve_names(rest), [(
            240, [coordinator.IMPROVE_LABELS["model"]],
            ["self-improve: agent knowledge"],
            "[self-improve: run issue, model] Automation: x")])
        # In step, nothing changes, and other pull requests are left alone.
        rest = self.improvement(
            "[self-improve: run issue, model] Automation: x",
            "self-improve: run issue", "self-improve: model")
        self.assertEqual(coordinator.improve_names(rest),
                         [(240, [], [], None)])
        self.assertEqual(coordinator.improve_names(
            self.improvement("x", ref="feature")), [])

    def test_a_change_to_its_own_rules_gets_the_owners_label(self):
        ref = "improve-own/2026-12-20-41"
        self.assertEqual(
            coordinator.improve_names(self.improvement("x", ref=ref)),
            [(240, [coordinator.OWN_LABEL], [], None)])
        self.assertEqual(coordinator.improve_names(self.improvement(
            "x", coordinator.improve_step.OWN_LABEL, ref=ref)), [])

    @unittest.skipUnless(shutil.which("jq") and shutil.which("bash"),
                         "needs jq and bash")
    def test_record_sends_the_names(self):
        with open(os.path.join(coordinator.ROOT, ".github", "workflows",
                               "automation.yml"), encoding="utf-8") as file:
            step = file.read().split(
                "      - name: Name and label the automation's pull requests"
                " by kind\n")[1].split("\n      - name:")[0]
        script = textwrap.dedent(step.split("        run: |\n")[1])
        rest = self.improvement("[improve] It's `a` $(false) \\n",
                                "self-improve: agent knowledge")
        with tempfile.TemporaryDirectory() as folder:
            with unittest.mock.patch.object(coordinator, "Rest",
                                            return_value=rest):
                coordinator.main(["labels", "--out", os.path.join(
                    folder, "labels.tsv")])
            for name, text in (("gh", 'printf "%s|" "$@" >> calls\n'
                                      "echo >> calls\n"),
                               ("python3", "exit 0\n")):
                with open(os.path.join(folder, name), "w") as file:
                    file.write("#!/usr/bin/env bash\n" + text)
                os.chmod(os.path.join(folder, name), 0o755)
            subprocess.run(
                ["bash", "-e", "-c", script], cwd=folder, check=True,
                env={"PATH": folder + ":" + os.environ["PATH"],
                     "GITHUB_REPOSITORY": "o/r", "RUNNER_TEMP": folder})
            with open(os.path.join(folder, "calls")) as file:
                calls = file.read().splitlines()
        self.assertEqual(calls[0].split("|")[:3],
                         ["label", "create", "self-improve: run issue"])
        self.assertEqual(calls[1:], [
            "api|-X|POST|repos/o/r/issues/240/labels|-f|"
            "labels[]=self-improve: run issue|--silent|", calls[2],
            "api|-X|POST|repos/o/r/issues/240/labels|-f|"
            "labels[]=self-improve: model|--silent|",
            "api|-X|DELETE|repos/o/r/issues/240/labels/"
            "self-improve%3A%20agent%20knowledge|--silent|",
            "api|-X|PATCH|repos/o/r/pulls/240|-f|title=[self-improve: "
            "run issue, model] It's `a` $(false) \\n|--silent|"])

    def test_no_two_kinds_share_a_label(self):
        # The server's work, the agents' and the repairs stay apart.
        names = [name for table in (coordinator.KIND_LABELS,
                                    coordinator.IMPROVE_LABELS)
                 for name, _, _ in table.values()]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(tuple(coordinator.IMPROVE_LABELS),
                         improve_evals.KINDS)
        self.assertFalse([name for name in names if len(name) > 50])
        for _, _, description in [*coordinator.IMPROVE_LABELS.values(),
                                  coordinator.OWN_LABEL]:
            self.assertLessEqual(len(description), 100)    # GitHub's limit

    def test_the_definitions_name_the_kind_labels(self):
        # The agent that opens a pull request gives it the label Record
        # would: the fix agent its CI fixes', research the rest.
        agents = os.path.join(coordinator.ROOT, ".claude", "agents")

        def definition(name):
            path = os.path.join(agents, f"{name}.md")
            with open(path, encoding="utf-8") as file:
                return file.read()

        self.assertIn(f"`{coordinator.KIND_LABELS['ci fix'][0]}`",
                      definition("auto-fix"))
        research = definition("auto-research")
        for kind in ("performance", "feature", "upgrade"):
            self.assertIn(f"`{coordinator.KIND_LABELS[kind][0]}`", research)
        improve = definition("auto-improve")
        for kind in improve_evals.KINDS:
            self.assertIn(f"`Kind: {kind}`", improve)
            self.assertEqual(improve_evals.KIND.findall(f"Kind: {kind}"),
                             [kind])
        self.assertIn('"[self-improve: <kinds>]', improve)


if __name__ == "__main__":
    unittest.main()

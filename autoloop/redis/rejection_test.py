"""Offline replays for measured experiments which intentionally open no PR."""

import datetime
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

DIRECTORY = Path(__file__).resolve().parent
sys.path[:0] = [str(DIRECTORY), str(DIRECTORY.parent / "engine")]
import codex_implement
import coordinator as c
import coordinator_test as runs
import eval_agent
import eval_idea
from eval_idea_test import selection


class RejectionTest(unittest.TestCase):
    def setUp(self):
        self.cmd = runs.CommandsTest()
        self.addCleanup(self.cmd.doCleanups)
        self.cmd.setUp()
        self.plan = self.turn(0, [])
        self.idea = selection()
        self.measure = dict(target=self.idea["target"], baseline=1000, candidate=996)
        self.report = dict(done=True, pr=None, head=None, ideas=[self.idea],
                           rejection=self.measure, summary="0.4% measured gain",
                           ledger=["collections: 1000 to 996"], left_for_owner="")

    def turn(self, days, log):
        now = runs.SUNDAY_0107 + datetime.timedelta(days=days)
        return dict(runs.make_plan(runs.IMPLEMENT, kind="scheduled", log=log,
                                   now=now, run_number=42 + days), loop="research")

    def record(self, plan, report, opened=False):
        rest = Mock()
        rest.get.return_value = [{"number": 123}] if opened else []
        with patch.object(c, "Rest", return_value=rest):
            line, _ = self.cmd.record(plan, runs.IMPLEMENT, AGENT_RESULT="success",
                                      AGENT_RAN="true", REPORT=json.dumps(report))
        self.assertIn(plan["branch"], rest.get.call_args.args[0])
        return line

    def test_three_valid_rejections_leave_the_fourth_turn_available(self):
        log = []
        for days in (0, 2, 4):
            plan = self.turn(days, log)
            line = self.record(plan, self.report)
            self.assertEqual(line["outcome"], "rejected")
            self.assertEqual(line["rejection"], dict(self.measure, gain_pct=0.4, gate_pct=2))
            self.assertNotIn("opened", line)
            log.append(line)
            self.assertFalse(c.scheduled_due(c.parse_time(plan["time"]), log))
        self.assertEqual(self.turn(7, log)["agent"], "auto-research")
        self.assertEqual(c.failure_streak(log), [])
        self.assertEqual(c.alert(plan, "rejected"), ("clear", []))
        self.assertFalse(c.should_chain(plan, "rejected", runs.REVIEW))
        report = eval_agent.costs([], [dict(row, usage=None) for row in log], {})
        self.assertIn("| auto-research | 3/3 |", report)
        self.assertIn("| rejected | 3 | 0 |", report)

    def test_stalls_still_hold_and_a_completed_experiment_resets_tries(self):
        misses = [self.record(self.turn(d, []), {}) for d in (0, 2, 4)]
        self.assertTrue(all(row["outcome"] == "no-progress" for row in misses))
        self.assertTrue(self.turn(7, misses)["needs_owner"])
        misses.insert(2, self.record(self.turn(3, []), self.report))
        self.assertEqual(self.turn(7, misses)["agent"], "auto-research")
        self.assertEqual(len(c.failure_streak(misses)), 1)

    def test_no_report_or_inconsistent_evidence_never_counts_as_a_rejection(self):
        for change in (dict(rejection=None), dict(done=False), dict(pr=42),
                       dict(ledger=[" "]), dict(summary=""), dict(ideas=[]),
                       dict(ideas=[dict(self.idea, selected=False)]),
                       dict(ideas=[self.idea, dict(self.idea, change="second")]),
                       dict(ideas=[dict(self.idea, history="unchecked")]),
                       dict(ideas=[dict(self.idea, forecast_pct=0.1)]),
                       dict(rejection=dict(self.measure, target="memory/other")),
                       dict(rejection=dict(self.measure, candidate=980)),
                       dict(rejection=dict(self.measure, gate_pct=15))):
            with self.subTest(change=change):
                self.assertEqual(c.classify(self.plan, "success", False, self.plan["key"],
                                            report=dict(self.report, **change)), "no-progress")
        for value in (None, 0, -1, "996", False, float("nan"), float("inf"), 10**400):
            for field in ("candidate", "baseline"):
                bad = dict(self.measure, **{field: value})
                self.assertIsNone(eval_idea.measured_rejection([self.idea], bad))

    def test_bad_ledger_or_failed_lookup_does_not_complete_the_turn(self):
        for value in (None, 42, "missing list"):
            report = dict(self.report, ledger=value)
            self.assertEqual(self.record(self.plan, report)["outcome"], "no-progress")
        for response in (c.RestError("unavailable"), ValueError("bad JSON"),
                         None, {}, [{}], [{"number": False}]):
            with self.subTest(response=response), patch.object(c, "Rest") as rest:
                rest.return_value.get.side_effect = [response]
                line, _ = self.cmd.record(self.plan, runs.IMPLEMENT, AGENT_RESULT="success",
                                          AGENT_RAN="true", REPORT=json.dumps(self.report))
                self.assertEqual(line["outcome"], "unverified")
                self.assertNotIn("rejection", line)

    def test_github_and_job_status_take_precedence(self):
        self.assertEqual(self.record(self.plan, self.report, opened=True)["outcome"], "success")
        for result, limit, after, expected in (
                ("success", False, None, "unverified"),
                ("failure", False, self.plan["key"], "failure"),
                ("cancelled", False, self.plan["key"], "cancelled"),
                ("failure", True, self.plan["key"], "usage-limit")):
            self.assertEqual(c.classify(self.plan, result, limit, after, report=self.report),
                             expected)
        for change in (dict(agent="auto-fix"), dict(action="upgrade"),
                       dict(loop="review"), dict(pr=44)):
            plan = dict(self.plan, **change)
            self.assertIsNone(c.rejection_evidence(plan, self.report))
        self.assertNotIn("rejection", c.report_schema(dict(self.plan, action="fix"))
                         ["properties"])

    def test_gate_and_direction_come_from_the_judge(self):
        for target, missed, met in (("memory/hashes", 995, 990),
                                    ("throughput/get", 1015, 1020),
                                    ("instructions/collections", 985, 980)):
            idea = dict(self.idea, target=target, gate_pct=999)
            measure = dict(self.measure, target=target, candidate=missed)
            self.assertIsNotNone(eval_idea.measured_rejection([idea], measure))
            measure.update(candidate=met)
            self.assertIsNone(eval_idea.measured_rejection([idea], measure))

    def test_codex_rejection_uses_the_same_rules_and_cannot_publish(self):
        plan = dict(self.plan, provider="codex", claude_reset=1800000000)
        writer = Mock()
        answer = dict(result="rejected", title="", body=self.report["summary"],
                      checks="profile_server.sh", ledger=self.report["ledger"],
                      ideas=[self.idea], rejection=self.measure, attempted_finds=[])
        with patch.object(codex_implement, "stage") as stage:
            for change, expected in (({}, "rejected"), (dict(checks=""), "fallback-unavailable"),
                                     (dict(ideas=[]), "fallback-unavailable"),
                                     (dict(rejection=None), "fallback-unavailable")):
                report = codex_implement.publish(Mock(), writer, plan, runs.IMPLEMENT,
                                                 dict(answer, **change), None, b"patch")
                self.assertEqual(self.record(plan, report)["outcome"], expected)
            with self.assertRaises(ValueError):
                codex_implement.publish(Mock(), writer, plan, runs.IMPLEMENT,
                                        dict(answer, result="done", title="Ship"), None, b"patch")
            stage.assert_not_called()
        writer.send.assert_not_called()
        self.assertEqual(c.alert(plan, "rejected")[0], "")

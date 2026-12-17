"""Known-answer proposal checks and a coordinator-to-audit replay. Offline."""

import base64
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent_evidence
import coordinator
import eval_agent
import eval_idea
import hot_functions

DATA = Path(__file__).parent / "testdata"
PROPOSAL = {
    "target": "instructions/collections", "function": "Skiplist::Visit(...)",
    "cut_pct": 10, "history": "new", "change": "Avoid a second traversal",
    "evidence": "The same range is visited twice",
    "risk": "Equal scores may change order", "test": "Compare tied ZRANGE replies",
}


def estimate(**changes):
    profiles = hot_functions.load([str(DATA / "binary-collections.cg")])
    return eval_idea.estimate(dict(PROPOSAL, **changes), profiles)


def selection(selected=True, **changes):
    return dict(estimate(**changes), selected=selected)


class ScreenTest(unittest.TestCase):
    def test_estimate_uses_the_target_workload_and_feasible_cut(self):
        self.assertEqual(estimate()["forecast_pct"], 4.5)
        self.assertEqual(eval_idea.screen(estimate())[0], "try")
        for changes in ({"cut_pct": 4}, {"function": "Client::Touch()", "cut_pct": 100}):
            self.assertEqual(eval_idea.screen(estimate(**changes))[0], "skip")
        for changes in ({"target": "instructions/other"}, {"function": "Visit"},
                        {"risk": ""}, {"test": ""}, {"evidence": "  "},
                        {"history": "unchecked"}):
            self.assertEqual(eval_idea.screen(estimate(**changes))[0], "investigate")

    def test_untracked_calls_are_not_a_prediction(self):
        profiles = hot_functions.load([str(DATA / "aarch64-collections.cg")])
        idea = dict(PROPOSAL, target="instructions/aarch64-collections",
                    function="redis_simple::event_loop::Loop::Run()",
                    basis="inclusive", cut_pct=50)
        self.assertIsNone(eval_idea.estimate(idea, profiles)["forecast_pct"])
        idea["basis"] = "self"
        self.assertGreater(eval_idea.estimate(idea, profiles)["forecast_pct"], 2)

    def test_retry_needs_new_evidence(self):
        old = estimate(history="retry")
        self.assertEqual(eval_idea.screen(old)[0], "skip")
        self.assertEqual(eval_idea.screen(dict(old, new_evidence="New profile"))[0], "try")

    def test_direction_and_boundaries_follow_the_benchmark(self):
        for target, after, decision in (("memory/list", 99, "try"),
                                        ("cpu/get", 99, "skip"),
                                        ("throughput/get", 102, "try"),
                                        ("throughput/get", 98, "skip"),
                                        ("latency-p99/get", 102, "skip")):
            card = estimate(target=target, baseline=100, forecast=after)
            self.assertEqual(eval_idea.screen(card)[0], decision)
        self.assertIsNone(estimate(target="memory/list")["forecast_pct"])

    def test_bad_input_is_not_a_good_idea(self):
        for value in (-1, True, 101, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                estimate(cut_pct=value)
        for target in ("bogus/foo", "instructions/"):
            with self.assertRaises(ValueError):
                estimate(target=target)

    def test_cli_uses_a_real_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "idea.json"
            path.write_text(json.dumps(PROPOSAL), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(eval_idea.main(["check", str(path),
                                 "--profiles", str(DATA)]), 0)
            self.assertEqual(json.loads(stdout.getvalue())["decision"], "try")


class ChoiceTest(unittest.TestCase):
    plan = dict(action="implement", agent="auto-implement", mode="live",
                main="a" * 40, time="2026-12-17T00:00:00+00:00", ref="main")

    def log(self, ideas):
        return coordinator.log_line(self.plan, "no-progress", run={"run": 7, "attempt": 1},
                                    report={"ideas": ideas}, after=None)

    def test_only_implementation_asks_for_proposals(self):
        self.assertIn("ideas", coordinator.report_schema(self.plan)["properties"])
        plan = dict(self.plan, branch="auto/example")
        self.assertIn("eval_idea.py check", coordinator.brief(plan, {}, "agent"))
        for action in ("review", "upgrade", "fix-ci", "fix"):
            other = dict(plan, action=action)
            self.assertNotIn("ideas", coordinator.report_schema(other)["properties"])
            self.assertNotIn("eval_idea.py check", coordinator.brief(other, {}, "agent"))
            line = coordinator.log_line(other, "success", run={},
                                        report={"ideas": [selection()]}, after=None)
            self.assertNotIn("ideas", line)

    def test_log_bounds_and_does_not_accept_an_agents_gate_or_rating(self):
        item = dict(selection(), gate_pct=0, worthwhile=True)
        self.assertNotIn("ideas", self.log([item]))
        item["gate_pct"] = 0.1
        card = self.log([item])["ideas"][0]
        self.assertEqual(card["gate_pct"], 2)
        self.assertNotIn("worthwhile", card)
        for bad in (None, "x", [{}], [item, item], [item, selection(cut_pct=9)],
                    [dict(item, risk="x" * 301)], [dict(item, forecast_pct=True)],
                    [dict(item, calculation=" ")],
                    [selection(False, cut_pct=n) for n in range(4)]):
            self.assertNotIn("ideas", self.log(bad))

    def test_all_rejected_and_a_large_log(self):
        log = self.log([selection(False, cut_pct=2), selection(False, risk="")])
        rest = mock.Mock()
        rest.get.side_effect = [
            {"encoding": "none", "sha": "b" * 40},
            {"encoding": "base64", "content": base64.b64encode(json.dumps(log).encode())},
        ]
        rest.get_all.return_value = []
        rows = agent_evidence.activity(rest, 1)
        rest.get.assert_called_with(f"{agent_evidence.BASE}/git/blobs/" + "b" * 40)
        text = "\n".join(eval_agent.idea_quality(rows, {}))
        self.assertIn("Try / investigate / skip | 0 / 1 / 1", text)
        self.assertIn("Proposals selected for implementation | 0/2", text)
        self.assertIn("Selected proposals meeting the screen | n/a", text)

    def test_audits_require_a_reason_and_belong_to_the_run_attempt_and_base(self):
        row = self.log([selection()])
        key, = eval_idea.blind_sheet([row])
        for edited in (dict(row, attempt=2), dict(row, run=8), dict(row, main="c" * 40)):
            self.assertNotIn(key, eval_idea.blind_sheet([edited]))
        for label in ({"worthwhile": 1, "reason": "test"},
                      {"worthwhile": True, "reason": "  "}, {}):
            with self.assertRaises(ValueError):
                eval_agent.idea_quality([row], {key: label})

    def test_no_pr_and_retries_survive_as_one_choice_with_no_outcome_leak(self):
        before = self.log([selection()])
        after = dict(self.log([selection(), selection(False, cut_pct=1)]), attempt=2)
        log = "\n".join(map(json.dumps, (before, after, dict(after, mode="dry-run"))))
        rest = mock.Mock()
        rest.get.return_value = {"encoding": "base64",
                                 "content": base64.b64encode(log.encode())}
        rest.get_all.return_value = []
        activity = agent_evidence.activity(rest, 10)
        self.assertEqual(len(activity), 1)
        self.assertEqual(activity[0]["attempt"], 2)
        sheet = eval_idea.blind_sheet(activity)
        self.assertEqual(len(sheet), 2)
        for item in sheet.values():
            for k in ("selected", "pr", "outcome", "run", "usage"):
                self.assertNotIn(k, item)
        data = {"as_of": "now", "pulls": [], "activity": activity}
        report = eval_agent.report(data)
        self.assertIn("Selected proposals meeting the screen | 1/1", report)
        self.assertIn("Selected proposals judged worthwhile | n/a", report)
        self.assertIn("per published experiment | n/a", report)
        labels = {k: {"worthwhile": c["forecast_pct"] < 1, "reason": "test"}
                  for k, c in sheet.items()}
        one = {k: label for k, label in labels.items() if label["worthwhile"]}
        partial = eval_agent.report(data, idea_audit=one)
        self.assertIn("Independently assessed proposals | 1/2", partial)
        self.assertIn("Selected proposals judged worthwhile | n/a", partial)
        report = eval_agent.report(data, idea_audit=labels)
        self.assertIn("Selected proposals judged worthwhile | 0/1", report)
        self.assertIn("Unselected proposals judged worthwhile | 1/1", report)
        activity[0]["ideas"][0]["evidence"] = "a different proposal"
        with self.assertRaises(ValueError):
            eval_agent.report(data, idea_audit=labels)

    def test_old_snapshots_stay_unrated_and_stale_audits_fail(self):
        self.assertEqual(eval_agent.idea_quality([], {}), [])
        with self.assertRaises(ValueError):
            eval_agent.idea_quality([], {"stale": {"worthwhile": True, "reason": "x"}})

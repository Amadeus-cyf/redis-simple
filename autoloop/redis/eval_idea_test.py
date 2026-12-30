"""Known-answer proposal checks and a coordinator-to-audit replay. Offline."""

import base64
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

DIRECTORY = Path(__file__).resolve().parent
sys.path[:0] = [str(DIRECTORY), str(DIRECTORY.parent / "engine")]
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
                    function="erukv::event_loop::Loop::Run()",
                    basis="inclusive", cut_pct=50)
        self.assertIsNone(eval_idea.estimate(idea, profiles)["forecast_pct"])
        idea["basis"] = "self"
        self.assertGreater(eval_idea.estimate(idea, profiles)["forecast_pct"], 2)

    def test_a_trusted_inclusive_cost_predicts_beside_lost_returns(self):
        # The same profile: callgrind lost a return below Loop::Run(), not
        # below AppendBulkString, whose inclusive cost (500,000 of
        # 1,000,000, its memcpy included) is therefore a forecast.
        profiles = hot_functions.load([str(DATA / "aarch64-collections.cg")])
        name = next(n for n in profiles["aarch64-collections"].names()
                    if "AppendBulkString" in n)
        idea = dict(PROPOSAL, target="instructions/aarch64-collections",
                    function=name, basis="inclusive", cut_pct=4)
        self.assertEqual(eval_idea.estimate(idea, profiles)["forecast_pct"], 2.0)
        idea["basis"] = "self"
        self.assertEqual(eval_idea.estimate(idea, profiles)["forecast_pct"], 0.12)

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

    def test_long_template_names_keep_their_numbers(self):
        # callgrind names templated code in full: hot ones pass 400 characters.
        name = ("erukv::containers::Dict<" + ", ".join(
            ["std::__cxx11::basic_string<char, std::char_traits<char>, "
             "std::allocator<char> >"] * 6) + ">::Find() const")
        self.assertGreater(len(name), eval_idea.MAX_CALCULATION)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "binary-collections.cg").write_text(
                f"events: Ir\nsummary: 1000\nfn=(1) {name}\n0 450\n"
                "fn=(2) main\n0 550\n", encoding="utf-8")
            path = Path(tmp) / "idea.json"
            path.write_text(json.dumps(dict(PROPOSAL, function=name)), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(eval_idea.main(["check", str(path), "--profiles", tmp]), 0)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["decision"], "try")
        calculation = result["idea"]["calculation"]
        self.assertTrue(calculation.startswith("450/1000 × 10% (self): erukv::"))
        self.assertEqual(len(calculation), eval_idea.MAX_CALCULATION)
        line = coordinator.log_line(ChoiceTest.plan, "no-progress",
                                    run={"run": 7, "attempt": 1}, after=None,
                                    report={"ideas": [dict(result["idea"], selected=True)]})
        self.assertEqual(line["ideas"][0]["calculation"], " ".join(calculation.split()))
        with self.assertRaises(ValueError):
            estimate(function=1)


class ChoiceTest(unittest.TestCase):
    plan = dict(action="implement", agent="auto-research", mode="live",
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

    def test_schema_carries_the_logs_limits(self):
        # The structured output refuses what recorded() would drop.
        schema = coordinator.report_schema(self.plan)["properties"]["ideas"]
        self.assertEqual(schema["maxItems"], eval_idea.MAX_IDEAS)
        fields = schema["items"]["properties"]
        self.assertEqual({fields[k]["maxLength"] for k in eval_idea.TEXT},
                         {eval_idea.MAX_TEXT})
        self.assertEqual(fields["calculation"]["maxLength"], eval_idea.MAX_CALCULATION)
        longest = dict(selection(), risk="x" * eval_idea.MAX_TEXT,
                       calculation="x" * eval_idea.MAX_CALCULATION)
        self.assertIn("ideas", self.log([longest]))
        too_long = "x" * (eval_idea.MAX_CALCULATION + 1)
        self.assertNotIn("ideas", self.log([dict(longest, calculation=too_long)]))
        most = [selection(False, cut_pct=n) for n in range(eval_idea.MAX_IDEAS)]
        self.assertEqual(len(self.log(most)["ideas"]), eval_idea.MAX_IDEAS)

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


class ForecastTest(unittest.TestCase):
    TARGET = "instructions/collections"

    def run_row(self, run, opened=None, forecast=4.5, selected=True):
        row = {"run": run, "attempt": 1, "main": "a" * 40,
               "agent": "auto-implement", "outcome": "success",
               "started": True, "usage": None,
               "ideas": eval_idea.recorded([dict(selection(selected),
                                                 forecast_pct=forecast)])}
        if opened is not None:
            row["opened"] = opened
        return row

    def experiment(self, number, targets=(TARGET,), measured=None,
                   verdict="pass"):
        row = {"pr": number, "head": "b" * 40, "auto": True,
               "experiment": True, "targets": list(targets),
               "verdict": verdict, "state": "open", "ci": "success",
               "reviews": 0, "verified": 0, "findings": 0,
               "jobs": {"seconds": {}, "partial": True}}
        if measured is not None:
            row["measured"] = measured
        return row

    def test_the_log_keeps_the_pr_an_implementation_run_opened(self):
        line = ChoiceTest().log([selection()])
        self.assertNotIn("opened", line)
        for bad in (True, "193", 0, -1, None):
            line = coordinator.log_line(ChoiceTest.plan, "success", run={},
                                        report={"pr": bad}, after=None)
            self.assertNotIn("opened", line)
        line = coordinator.log_line(ChoiceTest.plan, "success", run={},
                                    report={"pr": 193}, after=None)
        self.assertEqual(line["opened"], 193)
        review = dict(ChoiceTest.plan, action="review", agent="auto-review")
        self.assertNotIn("opened", coordinator.log_line(
            review, "success", run={}, report={"pr": 193}, after=None))
        # The evaluator reads it back from the log.
        log = json.dumps(dict(line, run=9, attempt=1, ideas=[]))
        rest = mock.Mock()
        rest.get.return_value = {"encoding": "base64",
                                 "content": base64.b64encode(log.encode())}
        rest.get_all.return_value = []
        self.assertEqual(agent_evidence.activity(rest, 5)[0]["opened"], 193)

    def test_only_a_trusted_verdicts_changes_count(self):
        state = {"targets": [
            {"target": self.TARGET, "platforms": {
                "Linux x86_64": {"change": -4.0, "met": True},
                "Linux arm64": {"change": None, "met": False}}},
            {"target": "cpu/collections", "platforms": {}},
            {"target": "throughput/pipeline 16 / SET", "platforms": {
                "Linux x86_64": {"change": 9.0, "met": True},
                "Linux arm64": {"change": 90.0, "met": False,
                                "undecided": True}}}]}
        self.assertEqual(agent_evidence.measured_targets(state),
                         {self.TARGET: {"Linux x86_64": -4.0},
                          "throughput/pipeline 16 / SET": {
                              "Linux x86_64": 9.0}})
        self.assertEqual(agent_evidence.measured_targets({}), {})

    def test_each_forecast_beside_its_measurement(self):
        both = {"Linux x86_64": -4.0, "Linux arm64": -3.0}
        activity = [
            self.run_row(1, opened=200),
            self.run_row(2),
            self.run_row(3, opened=201),
            self.run_row(4, opened=202),
            self.run_row(5, opened=203),
            self.run_row(6, opened=204, selected=False),
            self.run_row(7, opened=205, forecast=1.0)]
        pulls = [self.experiment(200, measured={self.TARGET: both}),
                 dict(self.experiment(201), experiment=False),
                 self.experiment(202, targets=["cpu/collections"]),
                 self.experiment(203, verdict="pending"),
                 self.experiment(205, measured={self.TARGET: both},
                                 verdict="no-gain")]
        text = "\n".join(eval_agent.forecasts(activity, pulls))
        self.assertIn("| 1 | #200 | `instructions/collections` | +4.50% | "
                      "Linux arm64 +3.00%, Linux x86_64 +4.00% | pass |", text)
        self.assertIn("| 2 | — | `instructions/collections` | +4.50% | — | "
                      "no PR opened |", text)
        self.assertIn("#201 is not a published experiment", text)
        self.assertIn("#202 did not declare instructions/collections", text)
        self.assertIn("no trusted verdict yet (pending)", text)
        self.assertNotIn("| 6 |", text)  # nothing chosen
        self.assertIn("Chosen ideas with a measured gain | 2/6", text)
        # 4.5 against 3.5, and 1.0 against 3.5.
        self.assertIn("Forecast error | 1.75 points, -0.75 on average", text)
        # Only the forecast that reached the 2% target is checked.
        self.assertIn("met it on every platform | 1/1 (100.0%)", text)
        self.assertEqual(eval_agent.forecasts([self.run_row(1)][:0], pulls), [])
        report = eval_agent.report({"as_of": "now", "pulls": pulls,
                                    "activity": activity})
        self.assertIn("## Forecasts against measurements", report)

    def test_a_run_s_pr_is_observed_even_outside_the_sample(self):
        rest = mock.Mock()
        rest.get.return_value = {"workflow_runs": []}
        seen = []

        def observe(_rest, number, *_):
            seen.append(number)
            return {"pr": number}
        with mock.patch.object(agent_evidence, "recent", return_value=[10]), \
                mock.patch.object(agent_evidence, "activity",
                                  return_value=[self.run_row(1, opened=7),
                                                self.run_row(2, opened=10)]), \
                mock.patch.object(agent_evidence, "observe", side_effect=observe):
            agent_evidence.collect(rest, None, 1, 5)
        self.assertEqual(seen, [10, 7])

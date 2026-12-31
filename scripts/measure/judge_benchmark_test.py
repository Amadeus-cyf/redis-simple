#!/usr/bin/env python3
"""Tests of judge_benchmark.py's decisions, on made-up runs.

Run with: python3 -m unittest discover -s scripts/measure -p '*_test.py'
"""

import json
import math
import os
import random
import subprocess
import sys
import tempfile
import unittest

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import judge_benchmark  # noqa: E402
import latency_distribution  # noqa: E402

REQUESTS = ["pipeline 16 / SET", "AOF always, pipeline 16 / SET"]
LABELS = {"instructions": ["list-edits", "collections", "key-expiry",
                           "held-out"],
          "cpu": ["no pipeline"], "bytes-per-key": ["3", "36"],
          "memory": ["1M strings, 3-byte value",
                     "3,000 idle connections after PING"],
          "throughput": REQUESTS, "latency-p50": REQUESTS,
          "latency-p99": REQUESTS}


# How far, in units of jitter, each round's head moves from its round's
# share: a runner's noise that the rounds' pairing does not cancel.
JITTER = [1.0, -1.0, 0.0, 0.5, -0.5]


def row(tool, label, change=0.0, spread=0.05, aa=0.0, jitter=0.0):
    """A row whose head median is `change` percent from its base's. Every
    build moves by `spread` percent steps from round to round, as a drifting
    runner moves them all; `jitter` moves the head alone, by up to that many
    percent, so its per-round changes run from change - jitter to change +
    jitter."""
    def runs(center, moves=(0.0,) * 5):
        return [center * (1 + spread * step / 100) * (1 + move / 100)
                for step, move in zip(range(-2, 3), moves)]
    head_moves = [jitter * share for share in JITTER]
    return {"tool": tool, "label": label, "rounds": 5,
            "runs": {"base": runs(1e6),
                     "head": runs(1e6 * (1 + change / 100), head_moves),
                     "again": runs(1e6 * (1 + aa / 100))}}


def latency_row(tool, base, head, again):
    """A row from each build's distributions, one for each round."""
    distributions = {"base": base, "head": head, "again": again}
    percentile = judge_benchmark.PERCENTILES[tool]
    return {"tool": tool, "label": REQUESTS[0], "rounds": len(base),
            "distributions": distributions,
            "runs": {name: [latency_distribution.pooled_percentile(
                [one], percentile) for one in rounds]
                for name, rounds in distributions.items()}}


class JudgeTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(DIRECTORY, "noise_bands.json")) as file:
            self.bands = json.load(file)
        self.files = {
            key: {"rounds": 5, "incomplete": [],
                  "rows": [row(tool, label) for tool in sorted(tools)
                           for label in LABELS[tool]]}
            for key, tools in judge_benchmark.EXPECTED.items()}

    def set_row(self, platform, part, new_row):
        rows = self.files[(platform, part)]["rows"]
        for index, old in enumerate(rows):
            if (old["tool"], old["label"]) == (new_row["tool"],
                                               new_row["label"]):
                rows[index] = new_row
                return
        self.fail(f"no row {new_row['tool']}/{new_row['label']}")

    def set_instructions(self, label, change, **kwargs):
        for platform in judge_benchmark.INSTRUCTION_PLATFORMS:
            self.set_row(platform, "cpu",
                         row("instructions", label, change, **kwargs))

    def status(self, *targets, **kwargs):
        parsed = [judge_benchmark.parse_target(text) for text in targets]
        return judge_benchmark.judge(self.files, self.bands, parsed,
                                     **kwargs)["status"]

    def test_identical_builds_pass_without_a_target(self):
        self.assertEqual(self.status(), "pass")

    def test_identical_builds_have_no_gain(self):
        self.assertEqual(self.status("instructions/list-edits"), "no-gain")

    def test_confirmed_gain_on_both_linux_platforms(self):
        self.set_instructions("list-edits", -3.0)
        self.assertEqual(self.status("instructions/list-edits"), "pass")

    def test_gain_on_one_platform_only(self):
        self.set_row("Linux x86_64", "cpu",
                     row("instructions", "list-edits", -3.0))
        self.assertEqual(self.status("instructions/list-edits"), "no-gain")

    def test_gain_below_two_percent(self):
        self.set_instructions("list-edits", -1.9)
        self.assertEqual(self.status("instructions/list-edits"), "no-gain")

    def test_gain_in_another_workload_than_the_target(self):
        self.set_instructions("collections", -5.0)
        self.assertEqual(self.status("instructions/list-edits"), "no-gain")

    def test_overlapping_runs_are_not_confirmed(self):
        self.set_instructions("list-edits", -3.0, spread=2.0)
        self.assertEqual(self.status("instructions/list-edits"), "no-gain")

    def test_gain_smaller_than_the_aa_change(self):
        self.set_instructions("list-edits", -3.0, aa=-3.5)
        self.assertEqual(self.status("instructions/list-edits"), "no-gain")

    def test_every_target_must_show_its_gain(self):
        targets = ("instructions/collections", "instructions/list-edits")
        self.set_instructions("list-edits", -3.0)
        self.assertEqual(self.status(*targets), "no-gain")
        self.set_instructions("collections", -3.0)
        self.assertEqual(self.status(*targets), "pass")

    def test_instruction_regression(self):
        self.set_row("Linux arm64", "cpu",
                     row("instructions", "collections", 1.2))
        self.assertEqual(self.status(), "regression")

    def test_regression_outweighs_a_gain(self):
        self.set_instructions("list-edits", -10.0)
        self.set_row("Linux x86_64", "cpu",
                     row("instructions", "collections", 1.2))
        self.assertEqual(self.status("instructions/list-edits"), "regression")

    def test_held_out_regression(self):
        self.set_instructions("list-edits", -10.0)
        self.set_instructions("held-out", 1.5)
        self.assertEqual(self.status("instructions/list-edits"), "regression")

    def test_small_instruction_growth_is_allowed(self):
        self.set_row("Linux x86_64", "cpu",
                     row("instructions", "collections", 0.9))
        self.assertEqual(self.status(), "pass")

    def test_wide_band_of_key_expiry(self):
        self.set_instructions("key-expiry", 1.1, spread=0.01)
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual([r["platform"] for r in verdict["regressions"]],
                         ["Linux arm64"])

    def test_cpu_regression_beyond_the_band(self):
        self.set_row("macOS arm64", "cpu", row("cpu", "no pipeline", 40.0))
        self.assertEqual(self.status(), "regression")

    def test_cpu_change_within_half_the_band(self):
        self.set_row("macOS arm64", "cpu", row("cpu", "no pipeline", 15.0))
        self.assertEqual(self.status(), "pass")

    def test_cpu_change_past_half_the_band_is_unclear(self):
        self.set_row("macOS arm64", "cpu", row("cpu", "no pipeline", 30.0))
        self.assertEqual(self.status(), "unclear")

    def test_memory_regression_uses_the_idle_band(self):
        label = "3,000 idle connections after PING"
        self.set_row("macOS arm64", "memory", row("memory", label, 3.0))
        self.assertEqual(self.status(), "regression")

    def test_bytes_per_key_ignores_a_rounding_step(self):
        for change, status in ((0.11, "pass"), (0.24, "pass"),
                               (0.3, "regression")):
            self.set_row("Linux arm64", "memory",
                         row("bytes-per-key", "36", change, spread=0))
            self.assertEqual(self.status(), status, change)

    def test_memory_target_needs_every_platform(self):
        label = "1M strings, 3-byte value"
        for platform in ("Linux x86_64", "Linux arm64", "macOS arm64"):
            self.set_row(platform, "memory", row("memory", label, -9.0))
        self.assertEqual(self.status(f"memory/{label}"), "no-gain")
        self.set_row("macOS x86_64", "memory", row("memory", label, -9.0))
        self.assertEqual(self.status(f"memory/{label}"), "pass")

    def test_missing_job(self):
        del self.files[("macOS x86_64", "memory")]
        self.assertEqual(self.status(), "incomplete")

    def test_missing_tool(self):
        data = self.files[("Linux x86_64", "cpu")]
        data["rows"] = [r for r in data["rows"] if r["tool"] != "instructions"]
        self.assertEqual(self.status(), "incomplete")

    def test_row_the_time_limit_cut_short(self):
        self.files[("Linux x86_64", "cpu")]["incomplete"] = ["no pipeline"]
        self.assertEqual(self.status(), "incomplete")

    def test_changed_judge_never_passes(self):
        self.set_instructions("list-edits", -10.0)
        self.assertEqual(self.status("instructions/list-edits",
                                     judge_changed=True), "judge-changed")

    def test_linux_only_run_never_gives_a_full_pass(self):
        for key in list(self.files):
            if key[0].startswith("macOS"):
                del self.files[key]
        self.assertEqual(self.status(), "incomplete")
        self.assertEqual(self.status(linux_only=True), "pass-partial")
        self.assertEqual(self.status("memory/1M strings, 3-byte value",
                                     linux_only=True), "no-gain")
        del self.files[("Linux arm64", "cpu")]
        self.assertEqual(self.status(linux_only=True), "incomplete")

    def test_unknown_target(self):
        for text in ("latency/pipeline 16 / SET", "speed/no pipeline",
                     "instructions/", "throughput"):
            with self.assertRaises(ValueError):
                judge_benchmark.parse_target(text)

    def band(self, platform, tool, label):
        return judge_benchmark.band_for(self.bands, platform, tool, label)

    def tolerance(self, platform, tool, label):
        return judge_benchmark.tolerance_for(
            judge_benchmark.load_tolerances(), platform, tool, label)

    def test_every_metric_has_a_band_on_every_platform(self):
        for platform in self.bands:
            for tool in sorted(judge_benchmark.LATENCY_TOOLS - {"cpu"}):
                for label in REQUESTS:
                    self.assertIsNotNone(self.band(platform, tool, label),
                                         (platform, tool, label))

    def test_throughput_drop_beyond_its_band_is_a_regression(self):
        label = "pipeline 16 / SET"
        drop = self.band("Linux x86_64", "throughput", label) + 5
        self.set_row("Linux x86_64", "cpu", row("throughput", label, -drop))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "regression")
        self.assertEqual([(r["tool"], r["label"])
                          for r in verdict["regressions"]],
                         [("throughput", label)])

    def test_throughput_rise_is_a_gain(self):
        label = "pipeline 16 / SET"
        rise = self.band("Linux arm64", "throughput", label) + 5
        self.set_row("Linux arm64", "cpu", row("throughput", label, rise))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual([r["label"] for r in verdict["gains"]], [label])

    def test_throughput_drop_within_its_tolerance(self):
        label = "pipeline 16 / SET"
        tolerance = self.tolerance("Linux x86_64", "throughput", label)
        self.set_row("Linux x86_64", "cpu",
                     row("throughput", label, -tolerance / 2, jitter=1.0))
        self.assertEqual(self.status(), "pass")

    def test_steady_drop_inside_the_band_but_beyond_the_tolerance(self):
        # Inside its noise band, so no change that counts, but every round
        # shows it: the interval rules out none of the drop.
        label = "pipeline 16 / SET"
        tolerance = self.tolerance("Linux x86_64", "throughput", label)
        drop = tolerance + 1
        self.assertLess(drop, self.band("Linux x86_64", "throughput", label))
        self.set_row("Linux x86_64", "cpu",
                     row("throughput", label, -drop, spread=20.0))
        self.assertEqual(self.status(), "unclear")
        # Measured again the same: the whole interval is beyond it.
        self.confirm("Linux x86_64", "cpu",
                     row("throughput", label, -drop, spread=20.0))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "regression")
        self.assertTrue(verdict["regressions"][0]["repeated"])

    def test_large_drop_inside_the_band_is_unclear(self):
        # #167's macOS x86_64 HSET: a third less throughput, inside the
        # row's 44.9% band, with the base 25.2% off itself, and its rounds
        # a quarter apart. It passed before. Against both base runs around
        # each head run, half the base's own move is the runner's, so the
        # head's drop is about 22.5%, and the slowest round reaches past the
        # tolerance: one run cannot show the row within it.
        label = "collections, pipeline 16 / HSET"
        self.files[("macOS x86_64", "cpu")]["rows"].append(
            row("throughput", label, -33.0, spread=20.0, aa=-25.2,
                jitter=25.0))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "unclear")
        self.assertEqual([r["label"] for r in verdict["unclear"]], [label])
        self.assertIn("- Not shown within its tolerance: macOS x86_64, "
                      "throughput, " + label,
                      judge_benchmark.summary(verdict))
        self.assertNotIn("Guarantee, macOS x86_64",
                         judge_benchmark.summary(verdict))

    def test_latency_rise_beyond_its_band_is_a_regression(self):
        label = "pipeline 16 / SET"
        for tool in ("latency-p50", "latency-p99"):
            self.setUp()
            rise = self.band("Linux arm64", tool, label) + 5
            self.set_row("Linux arm64", "cpu", row(tool, label, rise))
            self.assertEqual(self.status(), "regression", tool)

    def test_latency_fall_is_a_gain(self):
        label = "pipeline 16 / SET"
        fall = self.band("Linux arm64", "latency-p99", label) + 5
        self.set_row("Linux arm64", "cpu", row("latency-p99", label, -fall))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual(len(verdict["gains"]), 1)

    def test_overlapping_throughput_drop_is_unclear(self):
        label = "pipeline 16 / SET"
        drop = self.band("Linux x86_64", "throughput", label) + 5
        self.set_row("Linux x86_64", "cpu",
                     row("throughput", label, -drop, spread=20.0))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "unclear")
        self.assertEqual([r["label"] for r in verdict["unclear"]], [label])

    def test_throughput_rise_is_never_unclear(self):
        label = "pipeline 16 / SET"
        rise = self.band("Linux x86_64", "throughput", label) + 5
        self.set_row("Linux x86_64", "cpu",
                     row("throughput", label, rise, spread=20.0))
        self.assertEqual(
            judge_benchmark.judge(self.files, self.bands)["unclear"], [])

    def confirm(self, platform, part, *rows):
        self.files[(platform, part + judge_benchmark.CONFIRM_SUFFIX)] = {
            "rounds": 5, "incomplete": [], "rows": list(rows)}

    def unclear_macos_drop(self):
        """A macOS arm64 throughput drop whose interval reaches past the
        tolerance, with no change that counts."""
        label = "pipeline 16 / SET"
        tolerance = self.tolerance("macOS arm64", "throughput", label)
        self.set_row("macOS arm64", "cpu",
                     row("throughput", label, -(tolerance - 10),
                         jitter=15.0))
        self.assertEqual(self.status(), "unclear")
        return label, tolerance

    def test_drop_whose_two_measurements_lie_beyond_is_a_regression(self):
        # Worse than the tolerance in every round, but inside the band, so
        # no change that counts: unclear at first, and on both
        # measurements' rounds the whole interval is beyond the tolerance.
        label = "pipeline 16 / SET"
        tolerance = self.tolerance("macOS arm64", "throughput", label)
        self.assertLess(tolerance + 10,
                        self.band("macOS arm64", "throughput", label))
        self.set_row("macOS arm64", "cpu",
                     row("throughput", label, -(tolerance + 10),
                         jitter=10.0))
        self.assertEqual(self.status(), "unclear")
        self.confirm("macOS arm64", "cpu",
                     row("throughput", label, -(tolerance + 15),
                         jitter=2.0))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "regression")
        [found] = verdict["regressions"]
        self.assertTrue(found["repeated"])
        self.assertGreater(-found["both"]["interval"][1], tolerance)
        self.assertEqual(verdict["unclear"], [])
        self.assertIn("both measurements -", judge_benchmark.summary(verdict))

    def test_drop_measured_again_and_within_the_tolerance_clears_it(self):
        label, tolerance = self.unclear_macos_drop()
        self.confirm("macOS arm64", "cpu",
                     row("throughput", label, -5.0, jitter=2.0))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        [cleared] = verdict["cleared"]
        self.assertEqual(cleared["label"], label)
        self.assertLessEqual(cleared["both"]["worse_bound"], tolerance)
        self.assertIn("- Within its tolerance when measured again: macOS "
                      "arm64", judge_benchmark.summary(verdict))
        self.assertIn("Guarantee, macOS arm64",
                      judge_benchmark.summary(verdict))

    def test_drop_measured_again_and_still_not_within_stays_unclear(self):
        label, tolerance = self.unclear_macos_drop()
        self.confirm("macOS arm64", "cpu",
                     row("throughput", label, -(tolerance - 5),
                         jitter=25.0))
        self.assertEqual(self.status(), "unclear")

    def test_drop_the_second_measurement_left_out_stays_unclear(self):
        self.unclear_macos_drop()
        self.confirm("macOS arm64", "cpu", row("cpu", "no pipeline"))
        self.assertEqual(self.status(), "unclear")

    def add_cpu_row(self, platform, new_row):
        """A server CPU row for a workload the fixture's timing rows use
        ("pipeline 16"), which it otherwise lacks."""
        self.files[(platform, "cpu")]["rows"].append(new_row)

    def still_unclear_macos_drop(self):
        label, tolerance = self.unclear_macos_drop()
        self.confirm("macOS arm64", "cpu",
                     row("throughput", label, -(tolerance - 5),
                         jitter=25.0))
        return label

    def test_unclear_after_both_with_its_workloads_cpu_within(self):
        # The server's CPU is bounded and nothing counts: corroborated.
        label = self.still_unclear_macos_drop()
        self.add_cpu_row("macOS arm64", row("cpu", "pipeline 16"))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        [found] = verdict["corroborated"]
        self.assertEqual((found["tool"], found["label"]),
                         ("throughput", label))
        self.assertEqual(verdict["unclear"], [])
        self.assertEqual(verdict["cleared"], [])
        summary = judge_benchmark.summary(verdict)
        self.assertIn("- Not shown within its tolerance, but its workload's "
                      "server CPU is: macOS arm64, throughput", summary)
        # Its bound is the CPU's, so the guarantee leaves throughput out.
        self.assertNotIn("throughput", verdict["guarantee"]["macOS arm64"])
        self.assertIn("cpu", verdict["guarantee"]["macOS arm64"])

    def test_its_workloads_cpu_not_within_does_not_corroborate(self):
        self.still_unclear_macos_drop()
        tolerance = self.tolerance("macOS arm64", "cpu", "pipeline 16")
        self.add_cpu_row("macOS arm64", row("cpu", "pipeline 16",
                                            tolerance - 5, jitter=25.0))
        self.assertEqual(self.status(), "unclear")

    def test_a_row_not_measured_again_is_not_corroborated(self):
        self.unclear_macos_drop()
        self.add_cpu_row("macOS arm64", row("cpu", "pipeline 16"))
        self.assertEqual(self.status(), "unclear")

    def test_corroboration_never_clears_a_regression(self):
        label = "pipeline 16 / SET"
        tolerance = self.tolerance("macOS arm64", "throughput", label)
        self.set_row("macOS arm64", "cpu",
                     row("throughput", label, -(tolerance + 10),
                         jitter=10.0))
        self.confirm("macOS arm64", "cpu",
                     row("throughput", label, -(tolerance + 15),
                         jitter=2.0))
        self.add_cpu_row("macOS arm64", row("cpu", "pipeline 16"))
        self.assertEqual(self.status(), "regression")
        band = self.band("macOS arm64", "throughput", label)
        self.set_row("macOS arm64", "cpu",
                     row("throughput", label, -(band + 10)))
        self.assertEqual(self.status(), "regression")

    def test_a_shift_common_to_the_metrics_rows_is_not_corroborated(self):
        # A stall the CPU does not show moves every row of the metric: each
        # throughput row drops by more than half its tolerance.
        confirms = []
        for label, workload in zip(REQUESTS, ("pipeline 16",
                                              "AOF always, pipeline 16")):
            tolerance = self.tolerance("macOS arm64", "throughput", label)
            self.set_row("macOS arm64", "cpu",
                         row("throughput", label, -(tolerance - 10),
                             jitter=15.0))
            confirms.append(row("throughput", label, -(tolerance - 5),
                                jitter=25.0))
            self.add_cpu_row("macOS arm64", row("cpu", workload))
        self.confirm("macOS arm64", "cpu", *confirms)
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "unclear")
        self.assertEqual(verdict["corroborated"], [])

    def one_workloads_p99(self, first, second):
        """Judges Linux x86_64's p99 of "pipeline 16 / SET" slower by
        `first` times its tolerance in its first measurement and `second`
        times in its second, with rounds too spread for a change that
        counts, as a stall in some rounds of one workload slows it. The
        metric's other rows do not move, and the workload's server CPU is
        within its tolerance."""
        platform, label = "Linux x86_64", "pipeline 16 / SET"
        tolerance = self.tolerance(platform, "latency-p99", label)
        self.set_row(platform, "cpu", row("latency-p99", label,
                                          first * tolerance, jitter=75.0))
        self.confirm(platform, "cpu", row("latency-p99", label,
                                          second * tolerance, jitter=75.0))
        for other in ("no pipeline / SET", "no pipeline / GET",
                      "pipeline 16 / GET"):
            self.files[(platform, "cpu")]["rows"].append(
                row("latency-p99", other))
        self.add_cpu_row(platform, row("cpu", "pipeline 16"))
        return judge_benchmark.judge(self.files, self.bands)

    def test_a_slowdown_both_measurements_repeat_is_not_corroborated(self):
        # A stall confined to one workload barely moves its metric's median
        # and costs no CPU, but shows again when measured again.
        limit = judge_benchmark.REPEAT_LIMIT
        verdict = self.one_workloads_p99(limit + 0.5, limit + 0.5)
        self.assertEqual(verdict["status"], "unclear")
        self.assertEqual(verdict["corroborated"], [])
        [found] = verdict["unclear"]
        self.assertEqual((found["tool"], found["label"]),
                         ("latency-p99", "pipeline 16 / SET"))

    def test_a_slowdown_within_the_repeat_limit_is_corroborated(self):
        limit = judge_benchmark.REPEAT_LIMIT
        for first, second in ((limit - 0.5, limit - 0.5),
                              (limit + 2, 0.0), (0.0, limit + 2)):
            with self.subTest(first=first, second=second):
                self.setUp()
                verdict = self.one_workloads_p99(first, second)
                self.assertEqual(verdict["status"], "pass")
                [found] = verdict["corroborated"]
                self.assertEqual(found["label"], "pipeline 16 / SET")

    P99 = ("Linux x86_64", "latency-p99", "pipeline 16 / SET")

    def slow_p99(self, times=3.0, jitter=1.0):
        """Linux x86_64's p99 of "pipeline 16 / SET" slower by `times` its
        tolerance on the platform's own runner. Returns the tolerance."""
        platform, tool, label = self.P99
        tolerance = self.tolerance(platform, tool, label)
        self.set_row(platform, "cpu",
                     row(tool, label, times * tolerance, jitter=jitter))
        return tolerance

    def fresh(self, *changes, key=P99, jitter=1.0, incomplete=(), also=()):
        """Adds one other machine for each change: its measurement of the
        row (None: the machine gave none), and the rows of `also`."""
        platform, tool, label = key
        for machine, change in enumerate(changes, 1):
            if change is not None:
                part = f"cpu{judge_benchmark.FRESH_SUFFIX}{machine}"
                self.files[(platform, part)] = {
                    "rounds": 5, "incomplete": list(incomplete),
                    "rows": [row("cpu", "pipeline 16", -9.0),
                             row(tool, "pipeline 16 / GET", 9.0),
                             row(tool, label, change, jitter=jitter),
                             *also]}

    def asked(self, *targets):
        return judge_benchmark.doubts(
            self.files, self.bands,
            targets=[judge_benchmark.parse_target(text) for text in targets])

    def judged_again(self, *targets):
        return judge_benchmark.judge(
            self.files, self.bands,
            [judge_benchmark.parse_target(text) for text in targets],
            asked=self.asked(*targets))

    def test_a_slowdown_two_other_machines_show_is_a_regression(self):
        tolerance = self.slow_p99()
        self.assertEqual(self.asked(), {"Linux x86_64": "=pipeline 16"})
        for other in (0.0, None, 3 * tolerance):
            with self.subTest(other=other):
                self.setUp()
                self.slow_p99()
                self.fresh(3 * tolerance, other, 1.2 * tolerance)
                verdict = self.judged_again()
                self.assertEqual(verdict["status"], "regression")
                [found] = verdict["regressions"]
                self.assertEqual(found["label"], self.P99[2])
                self.assertEqual(verdict["cleared"], [])
                self.assertNotIn("Linux x86_64", verdict["guarantee"])
        self.assertIn("on other machines +75.00%, +75.00%, +30.00%",
                      judge_benchmark.summary(verdict))

    def stall_machine_1(self):
        """Makes machine 1's p99 slow by a stall in one of its rounds."""
        calm = [[[1.0, 980], [3.0, 1000]]] * 5
        stalled = latency_row("latency-p99", calm,
                              calm[:4] + [[[1.0, 900], [90.0, 1000]]], calm)
        part = f"cpu{judge_benchmark.FRESH_SUFFIX}1"
        self.files[(self.P99[0], part)]["rows"] = [stalled]

    def test_a_slowdown_that_one_other_machine_shows_is_cleared(self):
        for others, stalled in (((0.0, 0.0, 0.0), 0), ((0.0, None, 0.0), 0),
                                ((0.0, 0.0, 0.0), 1)):
            for jitter in (1.0, 75.0):      # a regression, and unclear
                with self.subTest(others=others, stalled=stalled,
                                  jitter=jitter):
                    self.setUp()
                    self.slow_p99(jitter=jitter)
                    self.assertIn(self.status(), ("regression", "unclear"))
                    self.fresh(*others)
                    if stalled:
                        self.stall_machine_1()
                    verdict = self.judged_again()
                    self.assertEqual(verdict["status"], "pass")
                    [cleared] = verdict["cleared"]
                    self.assertEqual(cleared["label"], self.P99[2])
                    self.assertEqual(cleared["fresh"]["slower"], stalled)
                    self.assertIn("Linux x86_64", verdict["guarantee"])

    def test_a_machine_slow_in_every_round_leaves_it_unclear(self):
        # Neither a regression nor a hiccup, which stalls some rounds.
        self.slow_p99()
        self.fresh(75.0, 0.0, 0.0)
        verdict = self.judged_again()
        self.assertEqual(verdict["status"], "unclear")
        self.assertEqual(verdict["unclear"][0]["fresh"]["slower"], 1)

    def test_other_machines_that_bound_nothing_leave_it_unclear(self):
        # Each machine is within the tolerance by its median alone.
        tolerance = self.slow_p99()
        self.fresh(*[0.9 * tolerance] * 3, jitter=60.0)
        verdict = self.judged_again()
        self.assertEqual(verdict["status"], "unclear")
        self.assertEqual(verdict["regressions"], [])
        self.assertNotIn("Linux x86_64", verdict["guarantee"])

    def test_other_machines_without_a_result_say_nothing(self):
        for others in ((), (75.0, None, None), (75.0, 0.0, None)):
            with self.subTest(others=others):
                self.setUp()
                self.slow_p99()
                self.fresh(*others)
                verdict = self.judged_again()
                self.assertEqual(verdict["status"], "incomplete")
                self.assertEqual(verdict["missing"], [
                    "Linux x86_64 / cpu, other machines: latency-p99, "
                    "pipeline 16 / SET"])
                # Not asked for, the first machine's word stands.
                self.assertEqual(self.status(), "regression")

    def test_a_verdict_decided_elsewhere_outranks_an_undecided_row(self):
        # arm64's machines gave nothing, as when GitHub has none free.
        arm = ("Linux arm64", *self.P99[1:])
        left = "Linux arm64 / cpu, other machines: latency-p99, " + arm[2]
        for x86, status in (((75.0,) * 3, "regression"),
                            ((75.0, 0.0, 0.0), "unclear"),
                            ((0.0,) * 3, "incomplete")):
            with self.subTest(status=status):
                self.setUp()
                self.slow_p99()
                self.set_row(arm[0], "cpu", row(*arm[1:], 75.0))
                self.fresh(*x86)
                verdict = self.judged_again()
                self.assertEqual(verdict["status"], status)
                known = status != "incomplete"
                self.assertEqual(verdict["undecided"], [left] * known)
                self.assertEqual(verdict["missing"], [left] * (not known))
                self.assertIn(("Not decided, too few results: " if known else
                               "Missing: ") + left,
                              judge_benchmark.summary(verdict))
                # The undecided row is listed as nothing else.
                listed = verdict["regressions"] + verdict["unclear"] + (
                    verdict["cleared"])
                self.assertEqual([row["platform"] for row in listed],
                                 ["Linux x86_64"])

    def test_an_undecided_row_is_not_listed_by_its_first_machine(self):
        # Whatever two measurements on that machine said of it.
        for second, first in ((None, "unclear"), (True, "repeated")):
            with self.subTest(first=first):
                self.setUp()
                label, tolerance = self.unclear_macos_drop()
                if second:
                    drop = row("throughput", label, -(tolerance + 10),
                               jitter=2.0)
                    self.set_row("macOS arm64", "cpu", drop)
                    self.confirm("macOS arm64", "cpu", drop)
                verdict = self.judged_again()
                self.assertEqual(verdict["status"], "incomplete")
                self.assertEqual(verdict["missing"], [
                    "macOS arm64 / cpu, other machines: throughput, " + label])
                self.assertEqual([verdict[key] for key in (
                    "regressions", "unclear", "cleared", "corroborated")],
                    [[], [], [], []])

    def test_a_missed_target_outranks_an_undecided_row(self):
        self.slow_p99()
        verdict = self.judged_again("instructions/list-edits")
        self.assertEqual(verdict["status"], "no-gain")
        self.assertEqual(len(verdict["undecided"]), 1)

    def test_a_cleared_row_without_a_tolerance_is_not_said_to_be_within(self):
        key = ("macOS arm64", "latency-p99", "pipeline 16 / SET")
        self.assertIsNone(self.tolerance(*key))
        self.set_row(key[0], "cpu", row(*key[1:], 300.0))
        self.fresh(0.0, 300.0, 0.0, key=key)
        verdict = self.judged_again()
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual(len(verdict["cleared"]), 1)
        text = judge_benchmark.summary(verdict)
        self.assertIn("- Not shown by the other machines: macOS arm64, "
                      "latency-p99, pipeline 16 / SET: +300.00%", text)
        self.assertNotIn("Within its tolerance", text)

    def test_a_machine_far_better_than_the_base_shows_no_slowdown(self):
        tolerance = self.slow_p99()
        self.fresh(*[-2 * tolerance] * 3)
        verdict = self.judged_again()
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual(verdict["cleared"][0]["fresh"]["slower"], 0)

    def test_a_machine_that_lacks_a_rounds_requests_bounds_nothing(self):
        # What is missing might be the slow round.
        self.slow_p99()
        self.fresh(0.0, 0.0, 0.0)
        self.assertEqual(self.judged_again()["status"], "pass")
        calm = [[[1.0, 980], [3.0, 1000]]] * 5
        short = latency_row("latency-p99", calm, calm, calm)
        short["distributions"]["head"] = calm[:4]
        part = f"cpu{judge_benchmark.FRESH_SUFFIX}1"
        self.files[(self.P99[0], part)]["rows"] = [short]
        verdict = self.judged_again()
        self.assertEqual(verdict["status"], "unclear")
        self.assertEqual(len(verdict["unclear"][0]["fresh"]["changes"]), 3)

    def test_a_machine_that_ran_short_of_rounds_has_no_result(self):
        self.slow_p99()
        self.fresh(0.0, 0.0, 0.0, incomplete=["pipeline 16"])
        self.assertEqual(self.judged_again()["status"], "incomplete")
        self.fresh(0.0, 0.0, 0.0, incomplete=["no pipeline"])
        self.assertEqual(self.judged_again()["status"], "pass")

    def test_a_row_without_a_tolerance_needs_a_change_that_counts(self):
        key = ("macOS arm64", "latency-p99", "pipeline 16 / SET")
        self.assertIsNone(self.tolerance(*key))
        slow = self.band(*key) * 1.5
        self.set_row(key[0], "cpu", row(*key[1:], slow))
        self.assertEqual(self.status(), "regression")
        for others, status in (((0.0, slow, 0.0), "pass"),
                               ((slow, slow, 0.0), "regression")):
            with self.subTest(others=others):
                self.fresh(*others, key=key)
                self.assertEqual(self.judged_again()["status"], status)

    def test_other_machines_are_not_asked_in_vain(self):
        # What no machine's speed moves fails the verdict by itself.
        self.assertEqual(self.asked(), {})
        self.slow_p99()
        self.set_instructions("list-edits", 3.0)
        self.assertEqual(self.asked(), {})
        self.fresh(0.0, 0.0, 0.0)
        self.assertEqual(self.judged_again()["status"], "regression")
        # Nor before every job has a result.
        self.setUp()
        self.slow_p99()
        del self.files[("macOS arm64", "memory")]
        self.assertEqual(self.asked(), {})
        self.assertEqual(self.status(), "incomplete")

    def test_a_slowdown_of_many_workloads_is_no_machines_hiccup(self):
        slow = 1.5 * self.band("Linux arm64", "cpu", "a workload")
        for count, asked in ((judge_benchmark.FRESH_WORKLOADS, True),
                             (judge_benchmark.FRESH_WORKLOADS + 1, False)):
            with self.subTest(count=count):
                self.setUp()
                for number in range(count):
                    self.add_cpu_row("Linux arm64",
                                     row("cpu", f"workload {number}", slow))
                self.assertEqual(self.status(), "regression")
                self.assertEqual(self.asked(), {"Linux arm64": "; ".join(
                    f"=workload {number}" for number in range(count))}
                    if asked else {})

    LINUX = judge_benchmark.INSTRUCTION_PLATFORMS
    GAIN = "throughput/pipeline 16 / SET"

    def claim(self, change=20.0, target=GAIN):
        """The platforms' own runners show the target changed so."""
        tool, label = judge_benchmark.parse_target(target)
        for platform in self.LINUX:
            self.set_row(platform, "cpu", row(tool, label, change))

    def others(self, x86, arm, target=GAIN, **kwargs):
        """The target's changes on the other machines of each platform."""
        tool, label = judge_benchmark.parse_target(target)
        for platform, changes in zip(self.LINUX, (x86, arm)):
            self.fresh(*changes, key=(platform, tool, label), **kwargs)

    def test_a_claimed_gain_two_other_machines_show_counts(self):
        for target, gain, workload in (
                (self.GAIN, 20.0, "=pipeline 16"),
                ("latency-p50/pipeline 16 / SET", -20.0, "=pipeline 16"),
                ("latency-p99/pipeline 16 / SET", -20.0, "=pipeline 16"),
                ("cpu/no pipeline", -20.0, "=no pipeline")):
            for other in (0.0, None, gain):
                with self.subTest(target=target, other=other):
                    self.setUp()
                    self.claim(gain, target)
                    self.assertEqual(self.asked(target), {
                        platform: workload for platform in self.LINUX})
                    self.others((gain, other, gain), (other, gain, gain),
                                target)
                    verdict = self.judged_again(target)
                    self.assertEqual(verdict["status"], "pass")
                    self.assertTrue(verdict["targets"][0]["met"])
                    self.assertEqual(len(verdict["gains"]), 2)

    def test_a_claimed_gains_size_is_the_other_machines(self):
        # They alone decide the gain, so its size is theirs.
        self.claim(90.0)
        self.others((20.0, 40.0, 30.0), (0.0, 30.0, 50.0))
        verdict = self.judged_again(self.GAIN)
        self.assertEqual(verdict["status"], "pass")
        platforms = verdict["targets"][0]["platforms"]
        self.assertEqual([(entry["change"], entry["first"])
                          for entry in platforms.values()],
                         [(30.0, 90.0), (30.0, 90.0)])
        self.assertEqual([(row["platform"], row["change"], row["first"])
                          for row in verdict["gains"]],
                         [(platform, 30.0, 90.0) for platform in self.LINUX])
        self.assertNotIn("interval", verdict["gains"][0])
        self.assertIn("- Gain: Linux arm64, throughput, pipeline 16 / SET: "
                      "+30.00% (other machines: +0.00%, +30.00%, +50.00%; the "
                      "first: +90.00%)", judge_benchmark.summary(verdict))
        # None that they refute keeps the first machine's either.
        self.others((0.0, 1.0, 2.0), (20.0, 20.0, 20.0))
        entry = self.judged_again(self.GAIN)["targets"][0]["platforms"][
            "Linux x86_64"]
        self.assertEqual((entry["change"], entry["first"]), (1.0, 90.0))
        # Undecided, there is no other yet.
        self.setUp()
        self.claim(90.0)
        self.others((20.0, None, None), (20.0, 20.0, 20.0))
        entry = self.judged_again(self.GAIN)["targets"][0]["platforms"][
            "Linux x86_64"]
        self.assertEqual(entry["change"], 90.0)
        self.assertNotIn("first", entry)

    def test_a_claimed_gain_one_other_machine_shows_does_not_count(self):
        shown = (20.0, 20.0, 20.0)
        for x86, arm in (((0.0, 0.0, 0.0), shown), (shown, (20.0, 0.0, 0.0)),
                         ((0.0, None, 0.0), shown),
                         # Less than the noise band, and the wrong way.
                         ((5.0, 5.0, 20.0), shown),
                         (shown, (-20.0, -20.0, 20.0)),
                         # Known on one platform, whatever the other's give.
                         ((0.0, 0.0, 0.0), (20.0, None, None))):
            with self.subTest(x86=x86, arm=arm):
                self.setUp()
                self.claim()
                self.others(x86, arm)
                verdict = self.judged_again(self.GAIN)
                self.assertEqual(verdict["status"], "no-gain")
                self.assertFalse(verdict["targets"][0]["met"])
                self.assertEqual(verdict["missing"], [])
                self.assertIn(f"Target {self.GAIN} (needs +2%): not met",
                              judge_benchmark.summary(verdict))
                # Nor is it listed as a gain where they do not show it.
                refuted = self.LINUX[0 if x86 != shown else 1]
                self.assertNotIn(refuted, [found["platform"]
                                           for found in verdict["gains"]])

    def test_a_claimed_gain_too_few_machines_measured_is_incomplete(self):
        shown = (20.0, 20.0, 20.0)
        for arm in ((), (20.0, None, None), (20.0, 0.0, None)):
            with self.subTest(arm=arm):
                self.setUp()
                self.claim()
                self.others(shown, arm)
                verdict = self.judged_again(self.GAIN)
                self.assertEqual(verdict["status"], "incomplete")
                self.assertFalse(verdict["targets"][0]["met"])
                self.assertEqual(verdict["missing"], [
                    "Linux arm64 / cpu, other machines: throughput, "
                    "pipeline 16 / SET"])
                self.assertIn("): not decided: Linux x86_64 +20.00% (other "
                              "machines: +20.00%, +20.00%, +20.00%; the "
                              "first: +20.00%), "
                              "Linux arm64 +20.00% (other machines: " +
                              ("no result" if not arm else "+20.00%"),
                              judge_benchmark.summary(verdict))
                # Nor is it listed as a gain on the first machine's word.
                self.assertEqual([found["platform"]
                                  for found in verdict["gains"]],
                                 ["Linux x86_64"])
                # Also when the machines were never asked, as when the
                # Doubts job fails: one machine alone gives no pass.
                self.assertEqual(self.status(self.GAIN), "incomplete")

    def test_a_machine_short_of_rounds_shows_no_claimed_gain(self):
        self.claim()
        self.others((20.0,) * 3, (20.0,) * 3, incomplete=["pipeline 16"])
        self.assertEqual(self.judged_again(self.GAIN)["status"],
                         "incomplete")

    def test_a_claimed_gain_the_first_machine_misses_is_the_others(self):
        # A hiccup of the first machine can hide the gain, on one platform or
        # on both, and even look like a slowdown.
        tool, label = judge_benchmark.parse_target(self.GAIN)
        shown = (20.0, 40.0, 30.0)
        for first in ((0.0, 0.0), (20.0, 0.0), (0.0, 20.0), (-50.0, 5.0)):
            for arm, status in ((shown, "pass"),
                                ((20.0, 0.0, 20.0), "pass"),
                                ((20.0, 0.0, 0.0), "no-gain"),
                                ((20.0, 0.0, None), "incomplete"),
                                ((), "incomplete")):
                with self.subTest(first=first, arm=arm):
                    self.setUp()
                    for platform, change in zip(self.LINUX, first):
                        self.set_row(platform, "cpu",
                                     row(tool, label, change))
                    self.assertEqual(self.asked(self.GAIN), {
                        platform: "=pipeline 16" for platform in self.LINUX})
                    self.others(shown, arm)
                    verdict = self.judged_again(self.GAIN)
                    self.assertEqual(verdict["status"], status)
                    self.assertEqual(verdict["targets"][0]["met"],
                                     status == "pass")
                    # Listed with their size, and the first machine's beside.
                    entry = next(found for found in verdict["gains"]
                                 if found["platform"] == self.LINUX[0])
                    self.assertEqual((entry["change"], entry["first"]),
                                     (30.0, first[0]))
                    # With nothing else that the first machine measured.
                    self.assertEqual(set(entry), {
                        "platform", "tool", "label", "band", "tolerance",
                        "change", "first", "others"})
                    self.assertEqual(verdict["regressions"], [])

    def test_no_guarantee_of_what_the_other_machines_disprove(self):
        # The first machines measure no change.
        for target in (self.GAIN, "latency-p50/pipeline 16 / SET",
                       "cpu/no pipeline"):
            tool, label = judge_benchmark.parse_target(target)
            sign = -1 if tool in judge_benchmark.HIGHER_IS_BETTER else 1
            tolerance = self.tolerance("Linux x86_64", tool, label)
            slow = sign * 2 * tolerance
            for x86, guaranteed in (
                    ((slow, slow, slow), False), ((slow, 0.0, slow), False),
                    ((slow, None, slow), False), ((slow, 0.0, 0.0), True),
                    ((-slow, -slow, -slow), True),
                    ([sign * 0.9 * tolerance] * 3, True)):
                with self.subTest(target=target, x86=x86):
                    self.setUp()
                    self.others(x86, (0.0, 0.0, 0.0), target)
                    verdict = self.judged_again(target)
                    self.assertEqual(verdict["status"], "no-gain")
                    found = verdict["guarantee"]
                    self.assertEqual(tool in found["Linux x86_64"],
                                     guaranteed)
                    # The platform's other metrics keep theirs, and so does
                    # the other platform.
                    self.assertIn("instructions", found["Linux x86_64"])
                    self.assertIn(tool, found["Linux arm64"])

    def test_an_undecided_gain_leaves_the_guarantee(self):
        # One round of five moves the first machine's change past the
        # tolerance, but not the interval that the guarantee rests on.
        target = "latency-p50/pipeline 16 / SET"
        tool, label = judge_benchmark.parse_target(target)
        base = [100.0, 100.0, 100.0, 130.0, 130.0]
        first = {**row(tool, label), "runs": {
            "base": base, "head": [100.0, 100.0, 125.0, 130.0, 130.0],
            "again": base}}
        self.assertLess(self.tolerance("Linux x86_64", tool, label), 25.0)
        self.set_row("Linux x86_64", "cpu", first)
        self.others((0.0, None, None), (0.0, None, None), target)
        verdict = self.judged_again(target)
        self.assertEqual(verdict["status"], "incomplete")
        self.assertIn(tool, verdict["guarantee"]["Linux x86_64"])

    def test_a_target_that_asks_no_other_machines(self):
        self.assertEqual(self.asked("throughput/no such row"), {})
        self.assertEqual(
            self.judged_again("throughput/no such row")["status"], "no-gain")
        # Nor one that a platform did not measure.
        self.claim()
        data = self.files[("Linux arm64", "cpu")]
        data["rows"] = [found for found in data["rows"] if
                        (found["tool"], found["label"]) !=
                        judge_benchmark.parse_target(self.GAIN)]
        self.assertEqual(self.asked(self.GAIN), {})
        self.assertEqual(self.judged_again(self.GAIN)["status"], "no-gain")
        # Nor one in what no machine's speed moves, shown or not.
        self.assertEqual(self.asked("instructions/list-edits"), {})
        self.set_instructions("list-edits", -3.0)
        self.assertEqual(self.asked("instructions/list-edits"), {})
        self.assertEqual(
            self.judged_again("instructions/list-edits")["status"], "pass")

    def test_a_target_missed_for_certain_is_not_incomplete(self):
        self.claim()
        targets = (self.GAIN, "instructions/list-edits")
        self.assertEqual(self.asked(*targets), {
            platform: "=pipeline 16" for platform in self.LINUX})
        verdict = self.judged_again(*targets)
        self.assertEqual(verdict["status"], "no-gain")
        self.assertEqual(verdict["missing"], [])

    def test_slowdowns_and_claimed_gains_share_the_other_machines(self):
        slow = 1.5 * self.band("Linux arm64", "cpu", "a workload")
        cap = judge_benchmark.FRESH_WORKLOADS
        for count in (1, cap, cap + 1):
            with self.subTest(count=count):
                self.setUp()
                self.claim()
                rows = [row("cpu", f"workload {number}", slow)
                        for number in range(count)]
                for one in rows:
                    self.add_cpu_row("Linux arm64", one)
                slower = [f"=workload {number}" for number in range(count)]
                # Only slowdowns count towards the most a platform measures.
                self.assertEqual(self.asked(self.GAIN), {
                    "Linux arm64": "; ".join([*slower, "=pipeline 16"]),
                    "Linux x86_64": "=pipeline 16"} if count <= cap else {})
                if count > cap:
                    self.assertEqual(self.judged_again(self.GAIN)["status"],
                                     "regression")
                    continue
                self.others((20.0,) * 3, (20.0,) * 3, also=rows)
                self.assertEqual(self.judged_again(self.GAIN)["status"],
                                 "regression")
                self.others((20.0,) * 3, (20.0,) * 3, also=[
                    row("cpu", one["label"]) for one in rows])
                self.assertEqual(self.judged_again(self.GAIN)["status"],
                                 "pass")

    def test_one_workload_slower_and_claimed_is_measured_once(self):
        self.claim()
        self.slow_p99()
        self.assertEqual(self.asked(self.GAIN), {
            platform: "=pipeline 16" for platform in self.LINUX})

    def test_a_proven_regression_outranks_an_undecided_gain(self):
        self.claim()
        self.set_instructions("collections", 3.0)
        self.assertEqual(self.asked(self.GAIN), {})
        verdict = self.judged_again(self.GAIN)
        self.assertEqual(verdict["status"], "regression")
        self.assertEqual(verdict["missing"], [])

    def test_a_claimed_gain_on_linux_alone_is_a_partial_pass(self):
        self.claim()
        self.others((20.0,) * 3, (20.0,) * 3)
        self.assertEqual(self.status(self.GAIN, linux_only=True),
                         "pass-partial")

    def test_the_workflow_asks_and_answers_with_the_same_numbers(self):
        workflow = os.path.join(DIRECTORY, "..", "..", ".github",
                                "workflows", "benchmark.yml")
        with open(workflow, encoding="utf-8") as file:
            text = file.read()
        machines = list(range(1, judge_benchmark.FRESH_MACHINES + 1))
        self.assertIn(f"machine: {machines}\n", text)
        self.assertIn("--cpu" + judge_benchmark.FRESH_SUFFIX +
                      "${MACHINE}.json", text)
        # Both the job that asks and the one that judges get the claims.
        self.assertEqual(text.count('--targets "${TARGETS}"'), 2)
        self.assertEqual(
            text.count("TARGETS: ${{ needs.setup.outputs.targets }}"), 2)

    def run_judge(self, directory, *arguments):
        done = subprocess.run(
            [sys.executable, os.path.join(DIRECTORY, "judge_benchmark.py"),
             directory, "--output", os.path.join(directory, "verdict"),
             *arguments], capture_output=True, text=True, check=True)
        return done.stdout

    def test_the_answer_of_doubts_is_what_asked_takes(self):
        self.slow_p99()
        with tempfile.TemporaryDirectory() as directory:
            def save():
                for (platform, part), data in self.files.items():
                    with open(os.path.join(directory,
                                           f"{platform}--{part}.json"),
                              "w") as file:
                        json.dump(data, file)
            save()
            asked = self.run_judge(directory, "--doubts").strip()
            self.assertEqual(json.loads(asked),
                             {"Linux x86_64": "=pipeline 16"})
            self.assertIn("Verdict: regression",
                          self.run_judge(directory))
            self.assertIn("Verdict: incomplete",
                          self.run_judge(directory, "--asked", asked))
            self.fresh(0.0, 0.0, 0.0)
            save()
            self.assertIn("Verdict: pass",
                          self.run_judge(directory, "--asked", asked))

    def test_doubts_of_a_linux_run_miss_no_macos_job(self):
        self.slow_p99()
        with tempfile.TemporaryDirectory() as directory:
            for (platform, part), data in self.files.items():
                if platform in self.LINUX:
                    with open(os.path.join(
                            directory, f"{platform}--{part}.json"),
                            "w") as file:
                        json.dump(data, file)
            self.assertEqual(json.loads(self.run_judge(
                directory, "--doubts", "--platforms", "linux")),
                {"Linux x86_64": "=pipeline 16"})
            self.assertEqual(self.run_judge(directory, "--doubts").strip(),
                             "{}")

    def test_doubts_reads_the_claimed_gains(self):
        self.claim()
        with tempfile.TemporaryDirectory() as directory:
            for (platform, part), data in self.files.items():
                with open(os.path.join(directory, f"{platform}--{part}.json"),
                          "w") as file:
                    json.dump(data, file)
            self.assertEqual(self.run_judge(directory, "--doubts").strip(),
                             "{}")
            self.assertEqual(
                json.loads(self.run_judge(directory, "--doubts",
                                          "--targets", self.GAIN)),
                {platform: "=pipeline 16" for platform in self.LINUX})
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_judge(directory, "--doubts", "--targets", "speed/x")

    def test_second_measurement_of_another_platform_does_not_count(self):
        label, _ = self.unclear_macos_drop()
        self.confirm("macOS x86_64", "cpu", row("throughput", label))
        self.assertEqual(self.status(), "unclear")

    def test_a_row_without_a_tolerance_is_shown_not_judged(self):
        # macOS p99: its tails move too much to bound.
        label = "pipeline 16 / SET"
        self.assertIsNone(self.tolerance("macOS x86_64", "latency-p99",
                                         label))
        self.set_row("macOS x86_64", "cpu",
                     row("latency-p99", label, 30.0, jitter=40.0))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        self.assertIn("Guarantee, macOS x86_64",
                      judge_benchmark.summary(verdict))
        self.assertNotIn("p99", verdict["guarantee"]["macOS x86_64"])
        # A change past its band still counts.
        band = self.band("macOS x86_64", "latency-p99", label)
        self.set_row("macOS x86_64", "cpu",
                     row("latency-p99", label, band + 10))
        self.assertEqual(self.status(), "regression")

    def test_too_few_rounds_for_an_interval_is_unclear(self):
        short = row("cpu", "no pipeline")
        for values in short["runs"].values():
            del values[4:]
        self.set_row("Linux arm64", "cpu", short)
        self.assertEqual(self.status(), "unclear")

    def test_identical_builds_state_every_platforms_guarantee(self):
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(sorted(verdict["guarantee"]),
                         sorted({p for p, _ in judge_benchmark.EXPECTED}))
        self.assertEqual(verdict["guarantee"]["Linux arm64"]["instructions"],
                         1.0)
        self.assertIn("- Guarantee, Linux arm64: no slowdown beyond "
                      "instructions 1%", judge_benchmark.summary(verdict))

    def test_median_interval_by_order_statistics(self):
        # Five values: between the outer pair, which holds the median
        # 93.75% of the time, and the inner pair, 62.5%.
        low, high = judge_benchmark.median_interval([5, 1, 4, 2, 3])
        self.assertAlmostEqual(low, 1 + 6 / 17)
        self.assertAlmostEqual(high, 5 - 6 / 17)
        # Ten: just inside the third and eighth, which hold it 89%.
        low, high = judge_benchmark.median_interval(list(range(1, 11)))
        self.assertTrue(2 < low < 3 and 8 < high < 9, (low, high))
        self.assertIsNone(judge_benchmark.median_interval([1, 2, 3, 4]))
        # Equal values give no width.
        self.assertEqual(judge_benchmark.median_interval([2.0] * 6),
                         (2.0, 2.0))

    def test_median_interval_holds_the_median_90_percent_of_the_time(self):
        rng = random.Random(7)
        for count in (5, 10, 20):
            for draw in (lambda: rng.gauss(0, 1),
                         lambda: rng.expovariate(1) - math.log(2)):
                held = sum(
                    low <= 0 <= high for low, high in (
                        judge_benchmark.median_interval(
                            [draw() for _ in range(count)])
                        for _ in range(3000)))
                self.assertAlmostEqual(held / 3000, 0.90, delta=0.025,
                                       msg=count)

    def test_a_regression_comes_before_an_unclear_row(self):
        self.set_instructions("list-edits", 3.0)
        self.set_row("macOS arm64", "cpu", row("cpu", "no pipeline", 30.0))
        self.assertEqual(self.status(), "regression")

    def test_suspects_name_each_workload_once_exactly(self):
        # Ranges that overlap: none of these is a confirmed regression.
        data = {"rows": [
            row("throughput", "pipeline 16 / SET", -30.0, spread=40.0),
            row("throughput", "pipeline 16 / GET", -30.0, spread=40.0),
            row("latency-p99", "pipeline 16 / SET", 30.0, spread=40.0),
            row("throughput", "no pipeline / SET", 30.0, spread=40.0),
            row("cpu", "no pipeline", 1.0, spread=40.0),
            row("memory", "1M strings, 3-byte value", 5.0, spread=40.0)]}
        tolerances = judge_benchmark.load_tolerances()
        self.assertEqual(
            judge_benchmark.suspects(data, "Linux arm64", self.bands,
                                     tolerances),
            ["=pipeline 16", "=1M strings, 3-byte value"])
        bytes_rows = {"rows": [row("bytes-per-key", "3", 1.5, spread=4.0)]}
        self.assertEqual(
            judge_benchmark.suspects(bytes_rows, "Linux arm64", self.bands,
                                     tolerances),
            ["bytes-per-key"])

    def test_second_measurements_load_beside_their_part(self):
        with tempfile.TemporaryDirectory() as directory:
            for name in ("macOS arm64--cpu.json",
                         "macOS arm64--cpu--confirm.json"):
                with open(os.path.join(directory, name), "w") as file:
                    json.dump({"rounds": 5, "incomplete": [], "rows": []},
                              file)
            self.assertEqual(
                sorted(judge_benchmark.load_files(directory)),
                [("macOS arm64", "cpu"), ("macOS arm64", "cpu--confirm")])

    def test_latency_rows_compare_pooled_percentiles(self):
        # Each round's p99 says the head is 40% slower, but its rounds'
        # requests together are as fast as the base's: a stall in each of
        # the head's rounds held only a few requests.
        label = "pipeline 16 / SET"
        latency = row("latency-p99", label, 40.0, spread=1.0)

        def tail(slowest_ms):
            # 980 requests by 1 ms, the other 20 by slowest_ms: p99 is
            # halfway, (1 + slowest_ms) / 2.
            return [[1.0, 980], [slowest_ms, 1000]]
        latency["distributions"] = {
            name: [tail(3.0)] * 5 for name in ("base", "head", "again")}
        self.set_row("Linux arm64", "cpu", latency)
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        latency["distributions"]["head"] = [tail(4.0)] * 5
        verdict = judge_benchmark.judge(self.files, self.bands)
        # p99 from 2 ms to 2.5 ms.
        [found] = verdict["regressions"]
        self.assertEqual(found["change"], 25.0)
        self.assertEqual(found["interval"], [25.0, 25.0])

    def judged(self, data, platform="Linux arm64"):
        return judge_benchmark.judge_row(
            self.bands, judge_benchmark.load_tolerances(), platform, data)

    def test_one_stalled_round_keeps_the_p99_row_unclear(self):
        # The last round holds 20,000 of its 100,000 requests for about 3
        # ms, so the p99 of all rounds' requests goes from 1 to 2.95 ms,
        # while the median round does not move.
        normal = [[[1.0, 99000], [1.1, 100000]]] * 5
        stall = [[1.0, 80000], [2.9, 80000], [3.0, 100000]]
        platform = "Linux x86_64"
        self.set_row(platform, "cpu", latency_row(
            "latency-p99", normal, normal[:4] + [stall], normal))
        self.assertEqual(judge_benchmark.suspects(
            self.files[platform, "cpu"], platform, self.bands,
            judge_benchmark.load_tolerances()), ["=pipeline 16"])
        self.confirm(platform, "cpu",
                     latency_row("latency-p99", normal, normal, normal))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "unclear")
        [found] = verdict["unclear"]
        self.assertEqual(found["both"]["change"], 195.0)
        self.assertEqual(found["both"]["interval"], [0.0, 195.0])

    def test_a_stalled_base_round_does_not_hide_a_regression(self):
        # Every head round's p99 is at least twice the base's. One base round
        # of the first measurement stalls, so its pooled p99 is above the
        # head's: the interval holds that change, but most rounds are slower.
        # One head round is slower than the others, so that the two ends of
        # the median round's interval differ.
        platform = "Linux x86_64"
        fast, slow = [[[1.0, 1000]]] * 5, [[[1.0, 1], [2.0, 1000]]] * 5
        stall, slower = [[1.0, 800], [5.0, 1000]], [[1.0, 1], [3.0, 1000]]
        self.set_row(platform, "cpu", latency_row(
            "latency-p99", fast[:4] + [stall], slow[:4] + [slower], fast))
        self.confirm(platform, "cpu",
                     latency_row("latency-p99", fast, slow, fast))
        self.add_cpu_row(platform, row("cpu", "pipeline 16"))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "regression")
        self.assertEqual(verdict["corroborated"], [])
        [found] = verdict["regressions"]
        self.assertTrue(found["repeated"])
        both = found["both"]
        self.assertLess(both["interval"][0], 0)
        self.assertGreater(both["better_bound"], found["tolerance"])
        self.assertGreater(both["worse_bound"], both["better_bound"])
        # The widened interval alone would not say why.
        why = f", the median round at least {both['better_bound']:.2f}% worse"
        self.assertIn(why, judge_benchmark.summary(verdict))
        for changed in ({"repeated": False}, {"tolerance": 1000.0}):
            self.assertNotIn("the median round", judge_benchmark.describe(
                dict(found, **changed)))

    def test_a_percentile_of_zero_has_no_interval(self):
        # Half of the head's rounds are at 0, and so is the percentile of
        # all its requests; the other five would still give an interval.
        normal, zero = [[[1.0, 1000]]] * 10, [[[0.0, 9000]]] * 5
        found = self.judged(latency_row("latency-p50", normal,
                                        normal[:5] + zero, normal))
        self.assertIsNone(found["interval"])
        self.assertTrue(found["unclear"])

    def test_latency_interval_holds_the_change_against_both_bases(self):
        # The head is as fast as the first base run and half as fast as
        # the second: each round's change against both is only 41%.
        slow, fast = [[[2.0, 1000]]] * 5, [[[1.0, 1000]]] * 5
        for again, interval in ((fast, [0.0, 100.0]), (slow, [0.0, 0.0])):
            found = self.judged(latency_row("latency-p50", slow, slow, again))
            self.assertEqual(found["interval"], interval)
        found = self.judged(latency_row("latency-p50", fast, slow, slow))
        self.assertEqual(found["interval"], [0.0, 100.0])

    def test_only_a_record_without_distributions_is_read_by_its_runs(self):
        normal = [[[2.0, 1000]]] * 5
        whole = {"base": normal, "head": normal, "again": normal}
        for tool in judge_benchmark.PERCENTILES:
            old = row(tool, REQUESTS[0])
            self.assertTrue(self.judged(old)["within"])
            self.assertTrue(self.judged(dict(old, distributions=whole))[
                "within"])
            for part in (None, {}, [], {"base": normal},
                         dict(whole, again=None),
                         dict(whole, head=normal[:4]),
                         dict(whole, head=normal[:4] + [[]])):
                with self.subTest(tool=tool, distributions=part):
                    found = self.judged(dict(old, distributions=part))
                    self.assertIsNone(found["interval"])
                    self.assertTrue(found["unclear"])

    def test_measuring_again_never_hides_missing_distributions(self):
        platform, normal = "Linux arm64", [[[2.0, 1000]]] * 5
        good = latency_row("latency-p99", normal, normal, normal)
        old = row("latency-p99", REQUESTS[0])
        # Six and four rounds: together as many as the runs.
        more = dict(good, distributions=dict(
            good["distributions"], head=normal + normal[:1]))
        less = dict(good, distributions=dict(
            good["distributions"], head=normal[:4]))
        gone = dict(old, distributions=None)
        for first, second, settled in (
                (good, good, True), (old, old, True), (less, more, False),
                (good, less, False), (gone, good, False), (good, gone, False),
                (gone, old, False), (old, good, False)):
            with self.subTest(first=first, second=second):
                pending = {"platform": platform, "tool": "latency-p99",
                           "label": REQUESTS[0], "tolerance": 25,
                           "unclear": True}
                judge_benchmark.settle(
                    [pending], [("cpu", first)],
                    {(platform, "cpu"): {"rows": [second]}}, self.bands,
                    judge_benchmark.load_tolerances())
                self.assertEqual(pending["unclear"], not settled)
                # Without "both", its workload's CPU cannot clear it either.
                self.assertEqual("both" in pending, settled)

    def test_latency_rows_without_every_distribution_use_medians(self):
        label = "pipeline 16 / SET"
        latency = row("latency-p99", label, 40.0)
        latency["distributions"] = {"base": [[[1.0, 1000]]], "head": [],
                                    "again": [[[1.0, 1000]]]}
        self.set_row("Linux arm64", "cpu", latency)
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual([r["change"] for r in verdict["regressions"]],
                         [40.0])

    def test_throughput_target_needs_both_linux_platforms(self):
        label = "pipeline 16 / SET"
        target = f"throughput/{label}"
        self.claim()
        self.others((20.0, 20.0, 0.0), (20.0, 0.0, 0.0))
        self.assertEqual(self.status(target), "no-gain")
        self.others((20.0, 20.0, 0.0), (20.0, 20.0, 0.0))
        self.assertEqual(self.status(target), "pass")
        verdict = judge_benchmark.judge(
            self.files, self.bands, [judge_benchmark.parse_target(target)])
        self.assertEqual(verdict["targets"][0]["needed"], 2.0)
        self.assertIn(f"Target {target} (needs +2%): met: Linux x86_64 "
                      "+20.00% (other machines: +20.00%, +20.00%, +0.00%; "
                      "the first: +20.00%)",
                      judge_benchmark.summary(verdict))

    def test_latency_target_needs_a_fall(self):
        label = "pipeline 16 / SET"
        target = f"latency-p99/{label}"
        for platform in judge_benchmark.INSTRUCTION_PLATFORMS:
            self.set_row(platform, "cpu", row("latency-p99", label, 20.0))
        self.assertEqual(self.status(), "regression")
        for platform in judge_benchmark.INSTRUCTION_PLATFORMS:
            self.set_row(platform, "cpu", row("latency-p99", label, -20.0))
        self.others((-20.0,) * 3, (-20.0,) * 3, target)
        self.assertEqual(self.status(target), "pass")
        self.others((20.0,) * 3, (20.0,) * 3, target)
        self.assertEqual(self.status(target), "no-gain")

    def test_missing_latency_rows(self):
        data = self.files[("macOS arm64", "cpu")]
        data["rows"] = [r for r in data["rows"] if r["tool"] != "latency-p99"]
        self.assertEqual(self.status(), "incomplete")

    def test_server_instructions_count_once_they_have_a_band(self):
        self.files[("macOS arm64", "cpu")]["rows"].append(
            row("server-instructions", "no pipeline", 50.0))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        self.bands["macOS arm64"]["server-instructions"] = 5.0
        self.assertEqual(self.status(), "regression")

    def test_aa_change_past_the_band_asks_to_widen_it(self):
        label = "pipeline 16 / SET"
        aa = self.band("Linux arm64", "throughput", label) + 5
        self.set_row("Linux arm64", "cpu",
                     row("throughput", label, 0.0, aa=aa))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual([r["label"] for r in verdict["noisy"]], [label])
        self.assertIn("- Widen the band: Linux arm64, throughput, " + label,
                      judge_benchmark.summary(verdict))

    def test_target_that_no_row_matches(self):
        self.assertEqual(self.status("instructions/no-such-workload"),
                         "no-gain")

    def test_instruction_rise_under_the_floor_passes(self):
        self.set_instructions("collections", 0.8, spread=1.0)
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual(verdict["unclear"], [])

    def test_unconfirmed_instruction_rise_past_the_floor_is_unclear(self):
        self.set_instructions("collections", 1.5, spread=2.0)
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "unclear")
        self.assertEqual(len(verdict["unclear"]), 2)

    def test_readme_lists_the_same_bands(self):
        columns = ["instructions", "instructions/key-expiry", "cpu",
                   "throughput", "latency-p50", "latency-p99",
                   "bytes-per-key", "memory", "memory/idle"]
        listed = {}
        with open(os.path.join(DIRECTORY, "README.md")) as file:
            for line in file:
                cells = [cell.strip()
                         for cell in line.strip("|\n ").split("|")]
                if len(cells) == 10 and cells[0] in self.bands:
                    listed[cells[0]] = {
                        column: float(cell.removesuffix("%"))
                        for column, cell in zip(columns, cells[1:])
                        if column and cell != "n/a"}
        for platform in self.bands.values():
            # Not measured yet, so the table does not list it.
            platform.pop("instructions/held-out", None)
        # The table gives each platform's widest throughput and latency
        # band; each request row's own lies under the table's.
        rows = {platform: {key: band for key, band in table.items()
                           if key.split("/")[0] in self.ROW_TOOLS and
                           "/" in key}
                for platform, table in self.bands.items()}
        for platform, table in self.bands.items():
            for key, band in rows[platform].items():
                self.assertLessEqual(band, table[key.split("/")[0]], key)
                del table[key]
        self.assertEqual(listed, self.bands)

    ROW_TOOLS = ("throughput", "latency-p50", "latency-p99")

    def test_readme_lists_the_same_tolerances(self):
        columns = ["instructions", "cpu", "throughput", "latency-p50",
                   "latency-p99", "bytes-per-key", "memory"]
        tolerances = judge_benchmark.load_tolerances()
        listed = {}
        with open(os.path.join(DIRECTORY, "README.md")) as file:
            readme = file.read()
        for line in readme.splitlines():
            cells = [cell.strip() for cell in line.strip("| ").split("|")]
            if len(cells) == 8 and cells[0] in tolerances:
                listed[cells[0]] = {
                    column: (None if cell == "n/a"
                             else float(cell.removesuffix("%")))
                    for column, cell in zip(columns, cells[1:])}
        expected = {platform: {column: table.get(column)
                               for column in columns}
                    for platform, table in tolerances.items()}
        self.assertEqual(listed, expected)
        # A row's own tolerance is named under the table.
        for platform, table in tolerances.items():
            for key in table:
                if "/" in key:
                    self.assertIn(f"`{key}`", readme, (platform, key))

    def test_summary_stays_short(self):
        for label in LABELS["instructions"]:
            self.set_instructions(label, 9.0)
        verdict = judge_benchmark.judge(
            self.files, self.bands,
            [judge_benchmark.parse_target("instructions/list-edits")])
        self.assertLess(len(judge_benchmark.summary(verdict)), 2000)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests of judge_benchmark.py's decisions, on made-up runs.

Run with: python3 -m unittest discover -s scripts/measure -p '*_test.py'
"""

import json
import os
import sys
import tempfile
import unittest

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import judge_benchmark  # noqa: E402

REQUESTS = ["pipeline 16 / SET", "AOF always, pipeline 16 / SET"]
LABELS = {"instructions": ["list-edits", "collections", "key-expiry",
                           "held-out"],
          "cpu": ["no pipeline"], "bytes-per-key": ["3", "36"],
          "memory": ["1M strings, 3-byte value",
                     "3,000 idle connections after PING"],
          "throughput": REQUESTS, "latency-p50": REQUESTS,
          "latency-p99": REQUESTS}


def row(tool, label, change=0.0, spread=0.05, aa=0.0):
    """A row whose head median is `change` percent from its base's."""
    def runs(center):
        return [center * (1 + spread * step / 100) for step in range(-2, 3)]
    return {"tool": tool, "label": label, "rounds": 5,
            "runs": {"base": runs(1e6), "head": runs(1e6 * (1 + change / 100)),
                     "again": runs(1e6 * (1 + aa / 100))}}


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

    def test_throughput_drop_within_half_its_row_band(self):
        # AOF always is bound by the runner's disk syncs, which swing
        # further than any other row's.
        label = "AOF always, pipeline 16 / SET"
        self.assertGreater(self.band("Linux x86_64", "throughput", label),
                           self.band("Linux x86_64", "throughput",
                                     "pipeline 16 / SET"))
        self.set_row("Linux x86_64", "cpu", row("throughput", label, -20.0))
        self.assertEqual(self.status(), "pass")

    def test_large_drop_inside_the_band_is_unclear(self):
        # #167's macOS x86_64 HSET: a third less throughput, inside the
        # row's 44.9% band, with the base 25.2% off itself. It passed
        # before; one run cannot tell it from noise.
        label = "collections, pipeline 16 / HSET"
        self.files[("macOS x86_64", "cpu")]["rows"].append(
            row("throughput", label, -33.0, spread=20.0, aa=-25.2))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "unclear")
        self.assertEqual([r["label"] for r in verdict["unclear"]], [label])
        self.assertIn("- Unclear, not measured again: macOS x86_64, "
                      "throughput, " + label,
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

    def test_drop_measured_again_and_worse_again_is_a_regression(self):
        label = "pipeline 16 / SET"
        band = self.band("macOS arm64", "throughput", label)
        self.set_row("macOS arm64", "cpu",
                     row("throughput", label, -0.6 * band, spread=20.0))
        self.confirm("macOS arm64", "cpu",
                     row("throughput", label, -0.8 * band, spread=20.0))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "regression")
        [found] = verdict["regressions"]
        self.assertTrue(found["repeated"])
        self.assertAlmostEqual(found["second"], -0.8 * band, places=1)
        self.assertEqual(verdict["unclear"], [])
        self.assertIn("measured again: -", judge_benchmark.summary(verdict))

    def test_drop_measured_again_and_not_worse_again_clears_it(self):
        label = "pipeline 16 / SET"
        band = self.band("macOS arm64", "throughput", label)
        self.set_row("macOS arm64", "cpu",
                     row("throughput", label, -0.6 * band, spread=20.0))
        # Worse again, but by less than three quarters of the band.
        self.confirm("macOS arm64", "cpu",
                     row("throughput", label, -0.7 * band, spread=20.0))
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual([r["label"] for r in verdict["cleared"]], [label])
        self.assertIn("- Cleared when measured again: macOS arm64",
                      judge_benchmark.summary(verdict))

    def test_drop_the_second_measurement_left_out_stays_unclear(self):
        label = "pipeline 16 / SET"
        band = self.band("macOS arm64", "throughput", label)
        self.set_row("macOS arm64", "cpu",
                     row("throughput", label, -0.6 * band, spread=20.0))
        self.confirm("macOS arm64", "cpu", row("cpu", "no pipeline"))
        self.assertEqual(self.status(), "unclear")

    def test_second_measurement_of_another_platform_does_not_count(self):
        label = "pipeline 16 / SET"
        band = self.band("macOS arm64", "throughput", label)
        self.set_row("macOS arm64", "cpu",
                     row("throughput", label, -0.6 * band, spread=20.0))
        self.confirm("macOS x86_64", "cpu", row("throughput", label))
        self.assertEqual(self.status(), "unclear")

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
        self.assertEqual(
            judge_benchmark.suspects(data, "Linux arm64", self.bands),
            ["=pipeline 16", "=1M strings, 3-byte value"])
        bytes_rows = {"rows": [row("bytes-per-key", "3", 1.0, spread=4.0)]}
        self.assertEqual(
            judge_benchmark.suspects(bytes_rows, "Linux arm64", self.bands),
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
        self.set_row("Linux x86_64", "cpu", row("throughput", label, 20.0))
        self.assertEqual(self.status(target), "no-gain")
        self.set_row("Linux arm64", "cpu", row("throughput", label, 20.0))
        self.assertEqual(self.status(target), "pass")
        verdict = judge_benchmark.judge(
            self.files, self.bands, [judge_benchmark.parse_target(target)])
        self.assertEqual(verdict["targets"][0]["needed"], 2.0)
        self.assertIn(f"Target {target} (needs +2%): met",
                      judge_benchmark.summary(verdict))

    def test_latency_target_needs_a_fall(self):
        label = "pipeline 16 / SET"
        target = f"latency-p99/{label}"
        for platform in judge_benchmark.INSTRUCTION_PLATFORMS:
            self.set_row(platform, "cpu", row("latency-p99", label, 20.0))
        self.assertEqual(self.status(), "regression")
        for platform in judge_benchmark.INSTRUCTION_PLATFORMS:
            self.set_row(platform, "cpu", row("latency-p99", label, -20.0))
        self.assertEqual(self.status(target), "pass")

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

    def test_summary_stays_short(self):
        for label in LABELS["instructions"]:
            self.set_instructions(label, 9.0)
        verdict = judge_benchmark.judge(
            self.files, self.bands,
            [judge_benchmark.parse_target("instructions/list-edits")])
        self.assertLess(len(judge_benchmark.summary(verdict)), 2000)


if __name__ == "__main__":
    unittest.main()

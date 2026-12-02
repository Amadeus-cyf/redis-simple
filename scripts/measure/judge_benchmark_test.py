#!/usr/bin/env python3
"""Tests of judge_benchmark.py's decisions, on made-up runs.

Run with: python3 -m unittest discover -s scripts/measure -p '*_test.py'
"""

import json
import os
import sys
import unittest

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import judge_benchmark  # noqa: E402

LABELS = {"instructions": ["list-edits", "collections", "key-expiry",
                           "held-out"],
          "cpu": ["no pipeline"], "bytes-per-key": ["3", "36"],
          "memory": ["1M strings, 3-byte value",
                     "3,000 idle connections after PING"]}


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

    def test_cpu_change_within_the_band(self):
        self.set_row("macOS arm64", "cpu", row("cpu", "no pipeline", 30.0))
        self.assertEqual(self.status(), "pass")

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
        for text in ("throughput/GET", "cpu/no pipeline", "instructions/"):
            with self.assertRaises(ValueError):
                judge_benchmark.parse_target(text)

    def test_target_that_no_row_matches(self):
        self.assertEqual(self.status("instructions/no-such-workload"),
                         "no-gain")

    def test_unconfirmed_worse_row_is_listed_for_another_run(self):
        self.set_instructions("collections", 0.8, spread=1.0)
        verdict = judge_benchmark.judge(self.files, self.bands)
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual(len(verdict["recheck"]), 2)

    def test_readme_lists_the_same_bands(self):
        columns = ["instructions", "instructions/key-expiry", "cpu", None,
                   "bytes-per-key", "memory", "memory/idle"]
        listed = {}
        with open(os.path.join(DIRECTORY, "README.md")) as file:
            for line in file:
                cells = [cell.strip()
                         for cell in line.strip("|\n ").split("|")]
                if len(cells) == 8 and cells[0] in self.bands:
                    listed[cells[0]] = {
                        column: float(cell.removesuffix("%"))
                        for column, cell in zip(columns, cells[1:])
                        if column and cell != "n/a"}
        for platform in self.bands.values():
            # Not measured yet, so the table does not list it.
            platform.pop("instructions/held-out", None)
        self.assertEqual(listed, self.bands)

    def test_summary_stays_short(self):
        for label in LABELS["instructions"]:
            self.set_instructions(label, 9.0)
        verdict = judge_benchmark.judge(
            self.files, self.bands,
            [judge_benchmark.parse_target("instructions/list-edits")])
        self.assertLess(len(judge_benchmark.summary(verdict)), 2000)


if __name__ == "__main__":
    unittest.main()

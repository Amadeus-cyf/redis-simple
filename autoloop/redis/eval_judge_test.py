#!/usr/bin/env python3
"""Tests of eval_judge.py.

Run with: python3 -m unittest discover -s autoloop/redis -p '*_test.py'
"""

import json
import lzma
import os
import sys
import tempfile
import textwrap
import unittest
import unittest.mock

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import eval_judge  # noqa: E402

CORPUS = os.path.join(DIRECTORY, "eval")
NO_CHANGE = {"name": "same", "truth": "no-change", "platforms": "linux"}
PLANTED = {"name": "slow", "truth": "regression", "platforms": "linux",
           "controls": ["same"],
           "expect": {"tools": ["cpu"], "platforms": ["Linux x86_64"]}}
EXPLORATORY = {"name": "stall", "truth": "regression", "exploratory": True,
               "platforms": "linux", "expect": {"tools": ["latency-p99"]}}
GAIN = {"name": "fast", "truth": "gain", "platforms": "linux",
        "targets": "instructions/pipelined-get", "met": True}
SMALL = dict(GAIN, name="faster", targets="instructions/collections",
             met=False)


def row(tool, platform="Linux x86_64", label="SET"):
    return {"tool": tool, "platform": platform, "label": label}


def verdict(status, regressions=(), unclear=()):
    return {"status": status, "regressions": list(regressions),
            "unclear": list(unclear)}


def outcome(entry, given, controls=()):
    return eval_judge.score(entry, given, controls)["outcome"]


class ScoreTest(unittest.TestCase):
    def test_a_no_change_run_needs_a_clean_pass(self):
        for status in ("pass", "pass-partial"):
            self.assertEqual(outcome(NO_CHANGE, verdict(status)), "passed")
        # An incomplete verdict is counted apart, and not as right, even
        # when it flags nothing; one with a flagged row is a false alarm.
        self.assertEqual(outcome(NO_CHANGE, verdict("incomplete")),
                         "incomplete")
        self.assertFalse(eval_judge.score(NO_CHANGE,
                                          verdict("incomplete"))["right"])
        for given in (verdict("incomplete", regressions=[row("cpu")]),
                      verdict("incomplete", unclear=[row("cpu")]),
                      verdict("unclear", unclear=[row("cpu")]),
                      verdict("regression", regressions=[row("cpu")]),
                      verdict("no-gain")):
            self.assertEqual(outcome(NO_CHANGE, given), "false alarm")

    def test_a_verdict_no_judge_gives_is_invalid(self):
        for given in ({}, [], None, {"status": "error"},
                      {"status": "none"}, {"status": "judge-changed"},
                      {"status": "pass", "unclear": "cpu"},
                      {"status": "pass", "regressions": ["cpu"]}):
            for entry in (NO_CHANGE, PLANTED):
                self.assertEqual(outcome(entry, given), "invalid", given)

    def test_a_planted_slowdown_needs_a_confirmed_row_of_its_own(self):
        cpu = row("cpu")
        self.assertEqual(outcome(PLANTED, verdict("regression",
                                                  regressions=[cpu])),
                         "caught")
        # Only unclear on its rows is inconclusive, not caught.
        self.assertEqual(outcome(PLANTED, verdict("unclear", unclear=[cpu])),
                         "inconclusive")
        # Rows of another tool or platform are not the slowdown's.
        for other in (row("latency-p99"), row("cpu", "Linux arm64")):
            self.assertEqual(outcome(PLANTED, verdict(
                "regression", regressions=[other])), "missed")
        self.assertEqual(outcome(PLANTED, verdict("pass")), "missed")
        self.assertEqual(outcome(PLANTED, verdict("incomplete",
                                                  regressions=[cpu])),
                         "missed")

    def test_expected_rows_are_counted_from_the_run(self):
        with tempfile.TemporaryDirectory() as runs:
            for platform, tools in (("Linux x86_64", ["cpu", "cpu", "x"]),
                                    ("Linux arm64", ["cpu"])):
                with open(os.path.join(runs, f"{platform}--cpu.json"), "w",
                          encoding="utf-8") as file:
                    json.dump({"rows": [{"tool": t} for t in tools]}, file)
            # PLANTED expects cpu on Linux x86_64 only.
            self.assertEqual(eval_judge.expected_rows(runs, PLANTED), 2)
            everywhere = dict(PLANTED, expect={"tools": ["cpu"]})
            self.assertEqual(eval_judge.expected_rows(runs, everywhere), 3)

    def test_a_row_its_control_flagged_too_is_noise(self):
        cpu = row("cpu")
        noisy = verdict("unclear", unclear=[cpu])
        self.assertEqual(outcome(PLANTED, verdict("regression",
                                                  regressions=[cpu]),
                                 [noisy]), "missed")
        other = row("cpu", label="GET")
        result = eval_judge.score(PLANTED, verdict(
            "regression", regressions=[cpu, other]), [noisy])
        self.assertEqual((result["outcome"], result["confirmed"]),
                         ("caught", 1))

    def test_a_gain_is_credited_only_when_it_meets_its_target(self):
        for status in ("pass", "pass-partial"):
            self.assertEqual(outcome(GAIN, verdict(status)), "credited")
            self.assertEqual(outcome(SMALL, verdict(status)),
                             "over-credited")
        self.assertEqual(outcome(GAIN, verdict("no-gain")), "missed")
        self.assertEqual(outcome(SMALL, verdict("no-gain")), "rejected")
        for task in (GAIN, SMALL):
            for given in (verdict("regression", regressions=[row("cpu")]),
                          verdict("unclear", unclear=[row("cpu")])):
                self.assertEqual(outcome(task, given), "false alarm")
            self.assertEqual(outcome(task, verdict("incomplete")),
                             "incomplete")
            self.assertEqual(outcome(task, {}), "invalid")
        self.assertTrue(eval_judge.score(SMALL, verdict("no-gain"))["right"])
        self.assertFalse(eval_judge.score(GAIN, verdict("no-gain"))["right"])

    def test_scorecard_totals(self):
        def score(entry, given):
            return eval_judge.score(entry, given)
        columns = {
            "baseline": {
                "same": score(NO_CHANGE, verdict("incomplete")),
                "slow": eval_judge.score(PLANTED, verdict(
                    "unclear", unclear=[row("cpu")]), expected=4),
                "stall": score(EXPLORATORY, verdict("pass"))},
            "candidate": {
                "same": score(NO_CHANGE, verdict("pass")),
                "slow": score(PLANTED, verdict("regression",
                                               regressions=[row("cpu")])),
                "stall": score(EXPLORATORY, {})}}
        text = eval_judge.scorecard([NO_CHANGE, PLANTED, EXPLORATORY],
                                    columns)
        self.assertIn("**baseline:** ⚠️ caught 0 of 1 planted slowdowns "
                      "(1 inconclusive, 0 missed; flagged 1 of their 4 "
                      "rows); passed 0 of 1 no-change runs (1 incomplete, "
                      "0 false regressions, 0 unclear rows).", text)
        self.assertIn("| ❔ inconclusive: unclear; flagged 1 of its 4 rows "
                      "(0 confirmed, 1 unclear) |", text)
        # The exploratory record is shown, but its invalid verdict is left
        # out of the totals with it.
        self.assertIn("**candidate:** caught 1 of 1 planted slowdowns "
                      "(0 inconclusive, 0 missed; flagged 1 rows); passed "
                      "1 of 1 no-change runs (0 incomplete, 0 false "
                      "regressions, 0 unclear rows).", text)
        self.assertIn("| stall | slowdown in latency-p99 (exploratory, not "
                      "counted) | ❌ missed: pass", text)
        self.assertIn("❌ invalid verdict (no status)", text)
        self.assertNotIn("No counted planted slowdown", text)
        # Records without a counted slowdown cannot tell a judge that
        # misses every regression from a good one, and the scorecard says
        # so.
        only = eval_judge.scorecard([NO_CHANGE, EXPLORATORY], {"candidate": {
            "same": score(NO_CHANGE, verdict("pass")),
            "stall": score(EXPLORATORY, verdict("pass"))}})
        self.assertIn("No counted planted slowdown among these records",
                      only)
        gains = eval_judge.scorecard([NO_CHANGE, GAIN, SMALL], {"candidate": {
            "same": score(NO_CHANGE, verdict("pass")),
            "fast": score(GAIN, verdict("pass")),
            "faster": score(SMALL, verdict("pass"))}})
        self.assertIn("| fast | gain on instructions/pipelined-get, meets "
                      "its target | ✅ credited: pass", gains)
        self.assertIn("| faster | gain on instructions/collections, below "
                      "its target | ❌ over-credited: pass", gains)
        self.assertIn("; credited 1 of 1 gains that meet their target and "
                      "rejected 0 of 1 that fall short (0 false alarms, 0 "
                      "missed, 1 over-credited).", gains)
        self.assertIn("**candidate:** ⚠️ caught 0 of 0", gains)


class CorpusTest(unittest.TestCase):
    def test_every_record_reads_and_holds_together(self):
        entries = eval_judge.load_corpus(CORPUS)
        self.assertTrue(entries)
        self.assertEqual(eval_judge.check_corpus(entries, CORPUS), [])

    def test_a_planted_slowdown_covers_every_metric_on_every_platform(self):
        # A judge blind to one that none covers would score perfectly.
        covered = {
            (platform, tool) for entry in eval_judge.load_corpus(CORPUS)
            if entry["truth"] == "regression" and
            not entry.get("exploratory")
            for platform in entry["expect"].get("platforms") or
            eval_judge.PLATFORMS[entry.get("platforms", "all")]
            for tool in entry["expect"]["tools"]}
        with open(os.path.join(eval_judge.ROOT, eval_judge.MEASURE,
                               "tolerances.json"), encoding="utf-8") as file:
            tolerances = json.load(file)
        # A tool's key; a row's own is TOOL/LABEL. macOS's p99 has none.
        judged = {(platform, tool) for platform in
                  eval_judge.PLATFORMS["all"]
                  for tool, value in tolerances[platform].items()
                  if "/" not in tool and value is not None}
        self.assertEqual(sorted(judged - covered), [])

    def write(self, folder, name, files):
        os.makedirs(os.path.join(folder, "runs", name), exist_ok=True)
        for file_name, text in files.items():
            with lzma.open(os.path.join(folder, "runs", name, file_name),
                           "wt") as file:
                file.write(text)

    def test_problems_are_named(self):
        linux = {f"{p}--{part}.json.xz": "{}" for p in
                 eval_judge.PLATFORMS["linux"] for part in eval_judge.PARTS}
        with tempfile.TemporaryDirectory() as folder:
            self.write(folder, "same", linux)
            self.write(folder, "short", {"Linux x86_64--cpu.json.xz": "{}"})
            self.write(folder, "torn", dict(
                linux, **{"Linux arm64--cpu.json.xz": "{\"rows\": ["}))
            problems = eval_judge.check_corpus(
                [NO_CHANGE, NO_CHANGE, {"name": "odd", "truth": "maybe"},
                 {"name": "bare", "truth": "regression",
                  "platforms": "linux"},
                 {"name": "short", "truth": "no-change",
                  "platforms": "linux"},
                 {"name": "torn", "truth": "no-change",
                  "platforms": "linux"},
                 dict(PLANTED, name="lost", controls=["nowhere"],
                      expect={"tools": ["cpu"],
                              "platforms": ["macOS arm64"]}),
                 {"name": "vague", "truth": "gain", "platforms": "linux",
                  "targets": " ", "met": "yes"}], folder)
        self.assertIn("same: named twice", problems)
        self.assertTrue(any(p.startswith("odd: truth") for p in problems))
        self.assertTrue(any("expect.tools" in p for p in problems))
        self.assertTrue(any(p.startswith("bare: a counted regression names")
                            for p in problems))
        self.assertIn("bare: no measurement files in runs/bare", problems)
        self.assertIn("short: no Linux arm64--memory.json.xz", problems)
        self.assertTrue(any(p.startswith("torn: Linux arm64--cpu.json.xz "
                                         "does not read") for p in problems))
        self.assertIn("lost: control nowhere is not a no-change record",
                      problems)
        self.assertTrue(any(p.startswith("lost: expect.platforms")
                            for p in problems))
        self.assertIn("vague: a gain names the targets its pull request "
                      "would declare (targets)", problems)
        self.assertIn("vague: a gain says whether it meets its targets "
                      "(met: true or false)", problems)

    def test_unpack_decompresses(self):
        with tempfile.TemporaryDirectory() as into:
            name = eval_judge.load_corpus(CORPUS)[0]["name"]
            eval_judge.unpack(CORPUS, name, into)
            files = os.listdir(into)
            self.assertTrue(files)
            with open(os.path.join(into, files[0]), encoding="utf-8") as f:
                self.assertIn("rows", json.load(f))


class RunJudgeTest(unittest.TestCase):
    def fake_judge(self, folder, body):
        with open(os.path.join(folder, "judge_benchmark.py"), "w",
                  encoding="utf-8") as file:
            file.write(textwrap.dedent(body))

    def test_runs_a_judge_and_reads_its_verdict(self):
        with tempfile.TemporaryDirectory() as folder:
            self.fake_judge(folder, """\
                import json, sys
                output = sys.argv[sys.argv.index("--output") + 1]
                platforms = sys.argv[sys.argv.index("--platforms") + 1]
                json.dump({"status": "pass", "platforms": platforms},
                          open(output, "w"))
                """)
            got = eval_judge.run_judge(folder, folder, "linux")
            self.assertEqual(got, {"status": "pass", "platforms": "linux"})
            # A gain's record declares its targets, as its PR would.
            self.fake_judge(folder, """\
                import json, sys
                output = sys.argv[sys.argv.index("--output") + 1]
                targets = sys.argv[sys.argv.index("--targets") + 1]
                json.dump({"status": "pass", "targets": targets},
                          open(output, "w"))
                """)
            got = eval_judge.run_judge(folder, folder, "linux",
                                       "instructions/large-values")
        self.assertEqual(got["targets"], "instructions/large-values")

    def test_a_judge_without_a_verdict_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            self.fake_judge(folder, "raise SystemExit(2)\n")
            with self.assertRaises(RuntimeError):
                eval_judge.run_judge(folder, folder)

    def test_an_invalid_verdict_fails_the_scoring(self):
        with tempfile.TemporaryDirectory() as folder:
            self.fake_judge(folder, """\
                import json, sys
                output = sys.argv[sys.argv.index("--output") + 1]
                json.dump({"status": "error"}, open(output, "w"))
                """)
            with unittest.mock.patch("sys.stdout"), \
                    unittest.mock.patch("sys.stderr"):
                code = eval_judge.main(["--candidate", folder, "--entries",
                                        "no-change-2026-12-16-1"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()

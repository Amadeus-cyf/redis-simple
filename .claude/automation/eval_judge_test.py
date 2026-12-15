#!/usr/bin/env python3
"""Tests of eval_judge.py.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import json
import lzma
import os
import sys
import tempfile
import textwrap
import unittest

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import eval_judge  # noqa: E402

CORPUS = os.path.join(DIRECTORY, "eval")
NO_CHANGE = {"name": "same", "truth": "no-change"}
PLANTED = {"name": "stall", "truth": "regression",
           "expect": {"tools": ["latency-p99"]}}


def verdict(status, regressions=(), unclear=()):
    return {"status": status,
            "regressions": [{"tool": tool} for tool in regressions],
            "unclear": [{"tool": tool} for tool in unclear]}


class ScoreTest(unittest.TestCase):
    def test_a_no_change_run_is_right_unless_flagged(self):
        for status in ("pass", "incomplete", "pass-partial"):
            self.assertTrue(eval_judge.score(NO_CHANGE,
                                             verdict(status))["right"])
        for status in ("unclear", "regression"):
            self.assertFalse(eval_judge.score(
                NO_CHANGE, verdict(status, unclear=["cpu"]))["right"])

    def test_a_planted_regression_must_be_flagged(self):
        result = eval_judge.score(PLANTED, verdict(
            "unclear", regressions=["latency-p99"],
            unclear=["latency-p99", "throughput"]))
        self.assertEqual((result["right"], result["hits"]), (True, 2))
        missed = eval_judge.score(PLANTED, verdict("pass"))
        self.assertEqual((missed["right"], missed["hits"]), (False, 0))
        # Unclear only on rows the slowdown never touched is a miss too.
        noise = eval_judge.score(PLANTED, verdict("unclear",
                                                  unclear=["throughput"]))
        self.assertEqual((noise["right"], noise["hits"]), (False, 0))

    def test_scorecard_totals(self):
        columns = {"baseline": {"same": eval_judge.score(
                       NO_CHANGE, verdict("unclear", unclear=["cpu"])),
                       "stall": eval_judge.score(PLANTED, verdict("pass"))},
                   "candidate": {"same": eval_judge.score(
                       NO_CHANGE, verdict("pass")),
                       "stall": eval_judge.score(PLANTED, verdict(
                           "regression", regressions=["latency-p99"]))}}
        text = eval_judge.scorecard([NO_CHANGE, PLANTED], columns)
        self.assertIn("**baseline:** ⚠️ caught 0 of 1 planted regressions; "
                      "passed 0 of 1 no-change runs (0 false regressions, "
                      "1 unclear rows)", text)
        self.assertIn("**candidate:** caught 1 of 1 planted regressions; "
                      "passed 1 of 1 no-change runs", text)
        self.assertIn("| stall | regression (latency-p99) | ❌ pass", text)
        self.assertNotIn("No planted regression", text)
        # Records of no change alone cannot tell a judge that misses
        # every regression from a good one, and the scorecard says so.
        only = eval_judge.scorecard([NO_CHANGE], {"candidate": {
            "same": eval_judge.score(NO_CHANGE, verdict("pass"))}})
        self.assertIn("No planted regression among these records", only)


class CorpusTest(unittest.TestCase):
    def test_the_recorded_runs_are_complete(self):
        entries = eval_judge.load_corpus(CORPUS)
        self.assertTrue(entries)
        self.assertEqual(eval_judge.check_corpus(entries, CORPUS), [])

    def test_problems_are_named(self):
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "runs", "same"))
            with lzma.open(os.path.join(folder, "runs", "same",
                                        "Linux x86_64--cpu.json.xz"),
                           "wt") as file:
                file.write("{}")
            problems = eval_judge.check_corpus(
                [NO_CHANGE, NO_CHANGE, {"name": "odd", "truth": "maybe"},
                 {"name": "bare", "truth": "regression"}], folder)
        self.assertIn("same: named twice", problems)
        self.assertTrue(any(p.startswith("odd: truth") for p in problems))
        self.assertTrue(any("expect.tools" in p for p in problems))
        self.assertIn("bare: no measurement files in runs/bare", problems)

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

    def test_a_judge_without_a_verdict_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            self.fake_judge(folder, "raise SystemExit(2)\n")
            with self.assertRaises(RuntimeError):
                eval_judge.run_judge(folder, folder)


if __name__ == "__main__":
    unittest.main()

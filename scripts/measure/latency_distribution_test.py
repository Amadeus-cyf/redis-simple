#!/usr/bin/env python3
"""Tests of latency_distribution.py, on reports redis-benchmark 8.10 printed
(testdata/redis_benchmark_*.txt) and made-up distributions.

Run with: python3 -m unittest discover -s scripts/measure -p '*_test.py'
"""

import os
import sys
import unittest

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import latency_distribution as ld  # noqa: E402


def report(name):
    with open(os.path.join(DIRECTORY, "testdata", name)) as file:
        return file.read()


class ParseTest(unittest.TestCase):
    def test_one_test(self):
        [(test, run)] = ld.parse_report(
            report("redis_benchmark_set.txt")).items()
        self.assertEqual(test, "SET")
        self.assertEqual((run.rps, run.p50, run.p99),
                         (131578.95, 0.263, 1.631))
        self.assertEqual(run.distribution[-1], (3.103, 20000))
        self.assertEqual([ms for ms, _ in run.distribution],
                         sorted({ms for ms, _ in run.distribution}))

    def test_tests_by_first_word_and_a_repeated_one_keeps_its_last_run(self):
        runs = ld.parse_report(report("redis_benchmark_lists.txt"))
        self.assertEqual(sorted(runs), ["LPUSH", "LRANGE_100"])
        # The second LPUSH, which fills the lists LRANGE_100 reads.
        self.assertEqual(runs["LPUSH"].rps, 227272.73)
        self.assertEqual(runs["LRANGE_100"].rps, 147058.81)

    def test_progress_lines_with_carriage_returns(self):
        text = report("redis_benchmark_set.txt")
        noisy = ("SET: rps=0.0 (overall: 0.0) avg_msec=0.000 (overall: "
                 "0.000)\r" + text)
        self.assertEqual(ld.parse_report(noisy),
                         ld.parse_report(text))

    def test_a_cut_off_report_has_no_test(self):
        text = report("redis_benchmark_set.txt")
        self.assertEqual(ld.parse_report(text.split("Summary:")[0]), {})


class PercentileTest(unittest.TestCase):
    def test_matches_what_redis_benchmark_printed(self):
        run = ld.parse_report(report("redis_benchmark_set.txt"))["SET"]
        self.assertAlmostEqual(
            ld.pooled_percentile([run.distribution], 99), run.p99, delta=0.01)

    def test_linear_between_points(self):
        distribution = ((1.0, 50), (2.0, 100))
        self.assertAlmostEqual(ld.pooled_percentile([distribution], 50), 1.0)
        self.assertAlmostEqual(ld.pooled_percentile([distribution], 75), 1.5)
        self.assertAlmostEqual(ld.at_or_below(distribution, 0.5), 25)
        self.assertEqual(ld.at_or_below(distribution, 3.0), 100)

    def test_pooling_weighs_every_request(self):
        fast = ((1.0, 990), (2.0, 1000))
        stalled = ((1.0, 985), (10.0, 1000))
        # Alone, the run with a stall has p99 4 ms and the other 1 ms: the
        # median of the two is 2.5 ms. Their 2,000 requests together hold
        # 25 slower than 1 ms, and only the 20 slowest make up the 1%, so
        # the pooled p99 is 1.43 ms: 1,975 requests are done by 1 ms and
        # 1,986 2/3 by 2 ms, and the 1,980th falls 5 / 11 2/3 of the way.
        self.assertAlmostEqual(ld.pooled_percentile([stalled], 99), 4.0)
        self.assertAlmostEqual(ld.pooled_percentile([fast], 99), 1.0)
        self.assertAlmostEqual(ld.pooled_percentile([fast, stalled], 99),
                               1.0 + 5 / (1986 + 2 / 3 - 1975), places=3)

    def test_no_distribution(self):
        with self.assertRaises(ValueError):
            ld.pooled_percentile([(), ()], 99)

    def test_resampling_preserves_request_weights_and_interpolation(self):
        fast = [(1.0, 100), (2.0, 200)]
        slow = [(1.5, 50), (3.0, 100)]
        pool = ld.Pool([fast, slow])
        # Two fast rounds and one slow have 350 requests by 1.5 ms,
        # including 150 from each fast round. The 99th percentile is
        # 95 requests into the slow round.
        self.assertAlmostEqual(pool.percentile(70, [0, 0, 1]), 1.5)
        self.assertAlmostEqual(pool.percentile(99, [0, 0, 1]), 2.85)
        self.assertAlmostEqual(pool.percentile(99, [0, 0]), 1.98)
        self.assertAlmostEqual(pool.percentile(50, [1]), 1.5)
        self.assertAlmostEqual(pool.percentile(100, [0]), 2.0)


if __name__ == "__main__":
    unittest.main()

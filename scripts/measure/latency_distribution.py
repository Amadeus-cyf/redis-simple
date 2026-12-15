"""Reads redis-benchmark's latency distributions and pools them across runs.

A p99 from one redis-benchmark run rests on its slowest 1% of requests, a
few thousand at most, which one stall on a shared runner moves a lot. The
median of each round's p99 still moved by a quarter between same-build
measurements on macOS. Pooling every round's requests into one distribution
gives each build one p50 and one p99 from all of them.

redis-benchmark's report (without --csv) gives two cumulative tables per
test: requests at or below each of a series of percentiles, finer in the
tail, and at or below each 0.1 ms step. Together they are the points of the
run's cumulative distribution; between points it is taken as linear, which
on a sample run gave p99 = 1.630 ms where redis-benchmark printed 1.631.
"""

import collections
import re

# One test of a redis-benchmark run: requests per second, p50 and p99 ms as
# redis-benchmark printed them, and its cumulative distribution as
# ((ms, requests at or below it), ...), ascending; the last count is the
# number of requests.
Run = collections.namedtuple("Run", ["rps", "p50", "p99", "distribution"])

_HEADER = re.compile(r"====== (.+?) ======")
_POINT = re.compile(r"^\s*[\d.]+% <= ([\d.]+) milliseconds "
                    r"\(cumulative count (\d+)\)")
_THROUGHPUT = re.compile(r"throughput summary: ([\d.]+) requests per second")
_SUMMARY_COLUMNS = re.compile(r"^\s*avg\s+min\s+p50\s+p95\s+p99\s+max\s*$")


def parse_report(text):
    """{test: Run} from redis-benchmark's report. A test is named by its
    first word ("LRANGE_100 (first 100 elements)" is LRANGE_100), and a
    test run twice, as LPUSH is to fill the lists LRANGE reads, keeps its
    last run, as the --csv reading did."""
    result = {}
    test, points, rps, columns_next, latencies = None, {}, None, False, None

    def finish():
        if test is not None and points and rps is not None and latencies:
            distribution = tuple(sorted(points.items()))
            result[test] = Run(rps, latencies[2], latencies[4], distribution)

    # Progress lines end in a carriage return, not a newline.
    for line in text.replace("\r", "\n").splitlines():
        if header := _HEADER.search(line):
            finish()
            test, points, rps, latencies = (
                header[1].split(" ")[0], {}, None, None)
            continue
        if columns_next:
            columns_next = False
            latencies = [float(value) for value in line.split()]
            continue
        if point := _POINT.match(line):
            ms, count = float(point[1]), int(point[2])
            points[ms] = max(points.get(ms, 0), count)
        elif throughput := _THROUGHPUT.search(line):
            rps = float(throughput[1])
        elif _SUMMARY_COLUMNS.match(line):
            columns_next = True
    finish()
    return result


def at_or_below(distribution, ms):
    """Requests at or below ms, linear between the distribution's points
    (and from none at 0 ms)."""
    previous_ms, previous_count = 0.0, 0
    for point_ms, count in distribution:
        if ms < point_ms:
            share = (ms - previous_ms) / (point_ms - previous_ms)
            return previous_count + (count - previous_count) * share
        previous_ms, previous_count = point_ms, count
    return previous_count


class Pool:
    """Pools rounds or resamples of them on a common latency grid."""

    def __init__(self, distributions):
        self.distributions = distributions
        self.grid = sorted({ms for d in distributions for ms, _ in d})
        if not self.grid:
            raise ValueError("no distribution to pool")
        self.totals = [d[-1][1] for d in distributions]
        self.counts = {}

    def percentile(self, percentile, rounds=None):
        """Latency in ms across all requests in the selected rounds.
        Repeating a round repeats all its requests."""
        if rounds is None:
            rounds = range(len(self.distributions))
        total = sum(self.totals[i] for i in rounds)
        target = percentile / 100 * total
        # Locate the first point reaching the target. Cache each round's
        # cumulative counts here for the next resample of the same pool.
        left, right = 0, len(self.grid) - 1
        previous_ms, previous_count = 0.0, 0
        next_ms, next_count = self.grid[right], total
        while left < right:
            middle = (left + right) // 2
            ms = self.grid[middle]
            if ms not in self.counts:
                self.counts[ms] = [at_or_below(d, ms)
                                   for d in self.distributions]
            counts = self.counts[ms]
            count = sum(counts[i] for i in rounds)
            if count < target:
                previous_ms, previous_count = ms, count
                left = middle + 1
            else:
                next_ms, next_count = ms, count
                right = middle
        if next_count == previous_count:
            return next_ms
        share = (target - previous_count) / (next_count - previous_count)
        return previous_ms + (next_ms - previous_ms) * share


def pooled_percentile(distributions, percentile):
    """The latency in ms at percentile (0 to 100) of every request of the
    given runs together."""
    return Pool([d for d in distributions if d]).percentile(percentile)

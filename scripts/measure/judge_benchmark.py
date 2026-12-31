#!/usr/bin/env python3
"""Decides from benchmark_rounds.py's runs whether a pull request may go ahead.

The benchmark workflow runs this on the JSON files its jobs wrote, one per
platform and part, named PLATFORM--PART.json. It prints a short summary in
Markdown, writes every decision to --output, and exits 0 whatever it decides:
the workflow turns the status into a check.

Every metric the workflow measures is judged: instruction counts, server
CPU seconds, throughput, p50 and p99 latency, bytes per key, and memory (and
macOS's server instruction counts once they have a band). A row's change
counts only when it is larger than its noise band (noise_bands.json: the
row's own band, or else its tool's on that platform) and than the row's own
A/A change, and the base's and head's runs do not overlap. Throughput is
better when it grows; every other metric is better when it shrinks. A row's
change compares the builds' medians, except a p50 or p99 latency row that
carries its rounds' latency distributions: that one compares each build's
percentile of all its rounds' requests together (latency_distribution.py).

Not finding a regression is not enough to pass: every row must show it is
within its tolerance (tolerances.json, per platform and metric, which the
verdict's "Guarantee" lines state). Each round runs base, head, and base
again, so each round gives the head's change against the two base runs
around it, log(head / sqrt(base * base again)), which cancels a drift of
the runner within the round. The order statistics of those per-round
changes, interpolated, give a distribution-free interval of 90% for their
median (median_interval), and the row is within its tolerance when the
interval's worse end is: then a slowdown larger than the tolerance is ruled
out with 90% confidence. A latency row's interval is widened to hold the
change of its pooled percentile too, against each of the two base runs: one
stalled round moves that percentile, which the row reports, but not the
median round. A latency row whose distributions are incomplete has no
interval. A row that is not within its tolerance, and is no regression, is
unclear. The measure job measures that row's workload again on the same
runner (benchmark.yml's "Confirm" step, which takes the workloads from
--suspects) and writes PLATFORM--PART--confirm.json, and the row is judged
again on both measurements' rounds together: within its tolerance, it is
cleared; with the median round's whole interval beyond it (not the widened
one, whose better end one stalled base round can move), or a change that
counts, it is a regression; otherwise it stays unclear, unless it is a
throughput or latency row whose workload's server CPU row is within its
tolerance, whose metric, across all the platform's rows, moved by at most
half its tolerance, and whose slowdown does not repeat in each of its two
measurements beyond 3.5 times its tolerance (corroborate). Those rows are
timed at the client, where a shared runner's other work moves a lone row's
tail far more than it moves the server's own CPU time: twelve of thirteen
benchmark runs of an unchanged commit were unclear on such rows alone. A
slowdown the CPU does not show, such as a stall, stays unclear when it moves
the metric's rows together, or repeats in both of a row's measurements beyond
that limit; a stall confined to one workload that stays within the limit in
one of the two passes.

Both measurements come from one runner, whose hiccup can decide them. So a
throughput, latency or server CPU row that would still fail the verdict is
measured on FRESH_MACHINES other runners (benchmark.yml's "Measure again"
jobs, which --doubts names the workloads for), as the agents' evaluations run
a task again that looks worse (improve_evals.AGAIN_ATTEMPTS). The row is a
regression only when FRESH_NEEDED of those runners show the slowdown, each on
its own rounds. Else it is cleared when the median round of them all is within
its tolerance, and unclear when it is not (recheck). The first runner then
no longer counts: it only raised the doubt.

A gain in those metrics that the change claims (--targets) is always the
other runners' to decide, whether the first one shows it or not: a hiccup can
feign a gain, and hide one. It counts when FRESH_NEEDED of them show it, each
on its own rounds, and its size is the median of theirs (judge_target).

Too few of them with a result leave a slowdown or a gain undecided. The
verdict is then incomplete, unless something else already decides it.

A row with no tolerance (macOS p99 latency, whose shared runners' tails move
too much to bound) is shown, and only a change that counts fails it
(scripts/measure/README.md, "Tolerances").

Statuses, the first that applies:
  judge-changed  the pull request edits the measurement scripts or workflow,
                 so a person has to judge it
  incomplete     a platform or a row is missing, or ran fewer rounds; or,
                 when none of the next three applies, too few other
                 machines measured a slowdown or a claimed gain
  regression     a row is worse by a change that counts (an instruction
                 count, by more than 1%, and bytes per key, by more than
                 0.25%): more instructions, CPU, latency or memory, or less
                 throughput; or an unclear row's two measurements together
                 show a change that counts, or a slowdown beyond its
                 tolerance with 90% confidence. For speed and latency, by
                 two of three other machines
  unclear        a row is not shown within its tolerance, and no second
                 measurement, or for throughput and latency the workload's
                 server CPU, or other machines settled it
  no-gain        a target named with --targets does not show its gain, for
                 speed and latency on two of three other machines
  pass-partial   nothing else applies, but only Linux was measured
  pass           otherwise
"""

import argparse
import json
import math
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import latency_distribution  # noqa: E402

BANDS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "noise_bands.json")
TOLERANCES = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "tolerances.json")
# The least coverage of a row's interval for the median of its per-round
# changes.
CONFIDENCE = 0.90
# compare_builds.py's measurements, which every platform's cpu job reports.
LATENCY_TOOLS = {"cpu", "throughput", "latency-p50", "latency-p99"}
# Timed at the client: the rows the workload's server CPU row may
# corroborate.
TIMED_TOOLS = LATENCY_TOOLS - {"cpu"}
# The most a timed metric's median slowdown across a platform's rows may be,
# as a share of its tolerance, for its rows to be corroborated. Across 22
# recorded runs without a slowdown it stayed within 4.4% (p99, tolerance
# 25%); a planted stall moved p99's by 206% and 305%.
SHIFT_SHARE = 0.5
# The most a timed row may be slower by in each of its two measurements on
# its own, as a multiple of its tolerance, for it to be corroborated: a
# runner's noise in one measurement seldom repeats in the next, and a
# slowdown the change causes does. In 27 recorded runs without a slowdown,
# the smaller of a corroborated row's two slowdowns reached 2.9 times its
# tolerance; on 30 p99 rows a stall planted in one round of five showed in,
# 4.0 to 23.1 times, and on 6 others 1.1 to 2.7 (scripts/measure/README.md,
# step 6).
REPEAT_LIMIT = 3.5
# Every job the workflow runs, and the tools whose rows each must report.
EXPECTED = {
    ("Linux x86_64", "cpu"): {"instructions"} | LATENCY_TOOLS,
    ("Linux x86_64", "memory"): {"bytes-per-key", "memory"},
    ("Linux arm64", "cpu"): {"instructions"} | LATENCY_TOOLS,
    ("Linux arm64", "memory"): {"bytes-per-key", "memory"},
    ("macOS arm64", "cpu"): LATENCY_TOOLS,
    ("macOS arm64", "memory"): {"memory"},
    ("macOS x86_64", "cpu"): LATENCY_TOOLS,
    ("macOS x86_64", "memory"): {"memory"},
}
# Judged when a job reports them: macOS counts the server's instructions only
# on runners with CPU counters.
OPTIONAL = {"server-instructions"}
# The one metric that is better when it grows.
HIGHER_IS_BETTER = {"throughput"}
# The latency tools, and the percentile each pools its distributions at.
PERCENTILES = {"latency-p50": 50, "latency-p99": 99}
INSTRUCTION_PLATFORMS = ("Linux x86_64", "Linux arm64")
# Percent: the gain a target needs, and the instruction growth that counts as
# a regression.
INSTRUCTION_GAIN = 2.0
MEMORY_GAIN = 1.0
INSTRUCTION_REGRESSION = 1.0
# What a target may name: the gain it needs, in percent, and whether every
# platform must show it (memory) or Linux's two (where the instruction counts
# are, and the only bands narrow enough to show a server CPU, throughput, or
# latency gain).
TARGETS = {
    "instructions": (INSTRUCTION_GAIN, INSTRUCTION_PLATFORMS),
    "bytes-per-key": (MEMORY_GAIN, INSTRUCTION_PLATFORMS),
    "memory": (MEMORY_GAIN, None),
    "cpu": (INSTRUCTION_GAIN, INSTRUCTION_PLATFORMS),
    "throughput": (INSTRUCTION_GAIN, INSTRUCTION_PLATFORMS),
    "latency-p50": (INSTRUCTION_GAIN, INSTRUCTION_PLATFORMS),
    "latency-p99": (INSTRUCTION_GAIN, INSTRUCTION_PLATFORMS),
}
# measure_server_memory.sh prints tenths of a byte, about 0.11% of a small
# string key: a step or two of that is rounding, not a change.
BYTES_PER_KEY_REGRESSION = 0.25
# The least a change must be worse by to count, per tool.
FLOORS = {"instructions": INSTRUCTION_REGRESSION,
          "bytes-per-key": BYTES_PER_KEY_REGRESSION}
# The file a measure job's second measurement writes, after its part's name.
CONFIRM_SUFFIX = "--confirm"
# And a fresh machine's, before its number. They measure the part with every
# speed and latency row.
FRESH_SUFFIX = "--fresh-"
FRESH_PART = "cpu"
# A speed or latency row that would fail the verdict, or whose gain the
# change claims, is measured on so many other machines, and so many of them
# have to show the slowdown, or the gain. On 22 Linux
# and 9 macOS runs without one, two of three machines showed it in at most
# 1.4% of a metric's rows (one machine alone: 4.3%). With the head slowed by
# twice the tolerance they show it in 96% to 100% (README.md, step 7).
FRESH_MACHINES = 3
FRESH_NEEDED = 2
# More workloads than this that look slower on one platform are no hiccup of
# one machine: the verdict stands without the other machines.
FRESH_WORKLOADS = 6


def percent(old, new):
    old, new = statistics.median(old), statistics.median(new)
    return (new / old - 1) * 100 if old else 0.0


def band_for(bands, platform, tool, label):
    """The row's noise band in percent; None when it has none."""
    table = bands.get(platform, {})
    if tool == "memory" and "idle connections" in label:
        return table.get("memory/idle")
    return table.get(f"{tool}/{label}", table.get(tool))


def tolerance_for(tolerances, platform, tool, label):
    """The row's tolerance in percent; None when it has none (not judged
    for it)."""
    table = tolerances.get(platform, {})
    if tool == "memory" and "idle connections" in label and (
            "memory/idle" in table):
        return table["memory/idle"]
    return table.get(f"{tool}/{label}", table.get(tool))


def load_tolerances():
    with open(TOLERANCES) as file:
        return json.load(file)


def paired_distributions(row):
    """A latency row's distributions when every build has one for each of
    its rounds, else None."""
    found = row.get("distributions")
    if row["tool"] not in PERCENTILES or not isinstance(found, dict):
        return None
    for name in ("base", "head", "again"):
        rounds = found.get(name)
        if (not isinstance(rounds, (list, tuple)) or not rounds or
                len(rounds) != len(row["runs"][name]) or
                not all(isinstance(one, (list, tuple)) and one
                        for one in rounds)):
            return None
    return found


def round_values(row):
    """{build: each round's value}: a latency row's percentiles, each read
    from its round's distribution as pooled() reads all of them; else the
    row's runs. None for a latency row that lacks some distributions: what
    is missing might be the slow round. Only a record without the field,
    from before the distributions, is read by its runs."""
    if row["tool"] not in PERCENTILES or "distributions" not in row:
        return row["runs"]
    distributions = paired_distributions(row)
    if distributions is None:
        return None
    return {name: [latency_distribution.pooled_percentile(
        [one], PERCENTILES[row["tool"]]) for one in distributions[name]]
        for name in ("base", "head", "again")}


def round_changes(values):
    """Each round's log change of the head against the base runs around
    it, from {build: each round's value}."""
    return [math.log(head) - (math.log(base) + math.log(again)) / 2
            for base, head, again in zip(values["base"], values["head"],
                                         values["again"])
            if min(base, head, again) > 0]


def order_coverage(count, k):
    """How often (x(k), x(count+1-k)) of count values holds their median."""
    return 1 - 2 * sum(math.comb(count, i) for i in range(k)) / 2 ** count


def median_interval(values):
    """An interval for the median of values that holds it CONFIDENCE of
    the time: the order statistics (x(k), x(n+1-k)) with the largest k that
    holds it at least that often, moved toward (x(k+1), x(n-k)), which
    holds it less often, as Hettmansperger and Sheather interpolate them
    (1986), so the interval is not wider than the confidence needs: the
    smallest and largest of five values hold the median 93.75% of the time.
    None with too few values (fewer than 5)."""
    values = sorted(values)
    count = len(values)
    k = next((k for k in range(count // 2, 0, -1)
              if order_coverage(count, k) >= CONFIDENCE), None)
    if k is None:
        return None
    low, high = values[k - 1], values[count - k]
    if k + 1 > count // 2 or values[k] > values[count - k - 1]:
        return low, high
    wider, narrower = order_coverage(count, k), order_coverage(count, k + 1)
    share = (wider - CONFIDENCE) / (wider - narrower)
    # The weight of the inner pair, x(k+1) and x(n-k).
    inner = (count - k) * share / (k + (count - 2 * k) * share)
    return ((1 - inner) * low + inner * values[k],
            (1 - inner) * high + inner * values[count - k - 1])


def pooled(row):
    """{build: the percentile of all its rounds' requests} for a latency
    row that carries every round's distribution, else None."""
    distributions = paired_distributions(row)
    if distributions is None:
        return None
    return {name: latency_distribution.pooled_percentile(
        distributions[name], PERCENTILES[row["tool"]])
        for name in ("base", "head", "again")}


def holding_the_change(interval, row):
    """The median round's interval of log changes, widened for a latency row
    to its pooled percentile's change against each base run, so it never
    leaves out the change the row reports. None when it cannot be told."""
    whole = pooled(row)
    if interval is None or whole is None:
        return interval
    if min(whole.values()) <= 0:
        return None
    seen = [math.log(whole["head"] / whole[name])
            for name in ("base", "again")]
    return min(interval[0], *seen), max(interval[1], *seen)


def judge_row(bands, tolerances, platform, row):
    runs = row["runs"]
    base, head, again = runs["base"], runs["head"], runs["again"]
    change, noise = percent(base, head), percent(base, again)
    if values := pooled(row):
        change = (values["head"] / values["base"] - 1) * 100
        noise = (values["again"] / values["base"] - 1) * 100
    band = band_for(bands, platform, row["tool"], row["label"])
    # Without a band, such as a macOS instruction count, nothing is known of
    # the row's noise, so its changes are never confirmed.
    separate = max(head) < min(base) or min(head) > max(base)
    confirmed = (band is not None and abs(change) > band and
                 abs(change) > abs(noise) and separate)
    # Better: fewer instructions, less CPU, latency, or memory, or more
    # throughput.
    sign = 1 if row["tool"] in HIGHER_IS_BETTER else -1
    judged = {"platform": platform, "tool": row["tool"],
              "label": row["label"], "change": round(change, 2),
              "aa": round(noise, 2), "band": band, "confirmed": confirmed,
              "better": sign * change > 0, "worse": sign * change < 0}
    judged.update(equivalence(row, tolerance_for(
        tolerances, platform, row["tool"], row["label"])))
    judged["unclear"] = (not is_regression(judged) and
                         judged["within"] is False)
    return judged


def slowdown_ends(tool, interval):
    """An interval of log changes as slowdowns in percent (positive when
    worse): its better end, then its worse one."""
    return sorted(slowdown(tool, (math.exp(end) - 1) * 100)
                  for end in interval)


def equivalence(row, tolerance):
    """The interval of the row's change in percent, its worse end as a
    slowdown (positive when worse), whether that end is within the tolerance
    (None without one), and the better end of the median round's interval
    alone. Only that end shows a slowdown that most rounds repeat: a latency
    row's widened interval can reach a faster change, or none, because one
    round of a base run stalled."""
    values = round_values(row)
    rounds = median_interval(round_changes(values)) if values else None
    interval = holding_the_change(rounds, row)
    found = {"tolerance": tolerance, "interval": None, "worse_bound": None,
             "better_bound": None, "within": None}
    if interval is not None:
        found["interval"] = [round((math.exp(end) - 1) * 100, 2)
                             for end in interval]
        found["worse_bound"] = round(
            slowdown_ends(row["tool"], interval)[1], 2)
        found["better_bound"] = round(
            slowdown_ends(row["tool"], rounds)[0], 2)
    if tolerance is not None:
        found["within"] = (found["worse_bound"] is not None and
                           found["worse_bound"] <= tolerance)
    return found


def is_regression(row):
    if not row["confirmed"] or not row["worse"]:
        return False
    return abs(row["change"]) > FLOORS.get(row["tool"], 0)


def workload_of(row):
    """What benchmark_rounds.py --workloads takes to measure the row again:
    the workload's name, exactly (its leading "=")."""
    if row["tool"] == "bytes-per-key":
        return "bytes-per-key"
    return "=" + row["label"].split(" / ")[0]


def suspects(data, platform, bands, tolerances):
    """The workloads of one job's unclear rows, for --workloads."""
    found = []
    for row in data["rows"]:
        if judge_row(bands, tolerances, platform, row)["unclear"]:
            if (workload := workload_of(row)) not in found:
                found.append(workload)
    return found


def together(first, second):
    """A row of both measurements' rounds (and distributions). None when
    either lacks some of a latency row's distributions: the other's rounds
    must not stand in for them."""
    joined = {"tool": first["tool"], "label": first["label"],
              "runs": {name: first["runs"][name] + second["runs"][name]
                       for name in ("base", "head", "again")}}
    if first["tool"] in PERCENTILES and (
            "distributions" in first or "distributions" in second):
        left, right = paired_distributions(first), paired_distributions(second)
        if left is None or right is None:
            return None
        joined["distributions"] = {
            name: [*left[name], *right[name]]
            for name in ("base", "head", "again")}
    return joined


def settle(rows, sources, confirms, bands, tolerances):
    """Judges each unclear row again on both measurements' rounds, if its
    job measured it again: within its tolerance, it is cleared; with a
    change that counts, or the median round's whole interval beyond the
    tolerance, it is a regression (repeated); otherwise it stays unclear. It
    keeps the second measurement's own change too ("second")."""
    for row, (part, source) in zip(rows, sources):
        if not row["unclear"]:
            continue
        data = confirms.get((row["platform"], part))
        again = next((r for r in (data or {}).get("rows", [])
                      if (r["tool"], r["label"]) ==
                      (row["tool"], row["label"])), None)
        if again is None:
            continue
        joined = together(source, again)
        if joined is None:
            continue
        both = judge_row(bands, tolerances, row["platform"], joined)
        row["both"] = {key: both[key] for key in (
            "change", "interval", "worse_bound", "better_bound", "within")}
        row["both"]["second"] = judge_row(bands, tolerances,
                                          row["platform"], again)["change"]
        row["repeated"] = is_regression(both) or (
            both["better_bound"] is not None and
            both["better_bound"] > row["tolerance"])
        row["unclear"] = not row["repeated"] and not both["within"]


def proven_within(row):
    """Whether the row is shown within its tolerance, on both measurements
    for a row measured again."""
    if "both" in row:
        return bool(row["both"]["within"]) and not row.get("repeated")
    return bool(row["within"])


def slowdown(tool, change):
    """A change of the tool's in percent, positive when worse."""
    return -change if tool in HIGHER_IS_BETTER else change


def repeats(row):
    """Whether each of the row's two measurements on its own shows it
    slower by more than REPEAT_LIMIT times its tolerance."""
    least = min(slowdown(row["tool"], row["change"]),
                slowdown(row["tool"], row["both"]["second"]))
    return least > REPEAT_LIMIT * row["tolerance"]


def corroborate(rows, tolerances):
    """Clears each throughput or latency row still unclear after it was
    measured again when the server CPU row of its workload, on the same
    platform, is shown within its tolerance, the row's metric moved little
    across the platform's rows (SHIFT_SHARE), and the row's own slowdown
    does not repeat in both measurements (REPEAT_LIMIT); such a row is
    corroborated."""
    bounded = {(row["platform"], workload_of(row)) for row in rows
               if row["tool"] == "cpu" and row["tolerance"] is not None and
               not is_regression(row) and proven_within(row)}
    shifts = {}
    for row in rows:
        if row["tool"] in TIMED_TOOLS:
            shifts.setdefault((row["platform"], row["tool"]), []).append(
                slowdown(row["tool"], row["change"]))
    steady = set()
    for (platform, tool), changes in shifts.items():
        tolerance = tolerances.get(platform, {}).get(tool)
        if (tolerance is not None and
                statistics.median(changes) <= SHIFT_SHARE * tolerance):
            steady.add((platform, tool))
    for row in rows:
        if (row["unclear"] and row["tool"] in TIMED_TOOLS and
                "both" in row and
                (row["platform"], row["tool"]) in steady and
                (row["platform"], workload_of(row)) in bounded and
                not repeats(row)):
            row["unclear"] = False
            row["corroborated"] = True


def regressed(row):
    """Whether the verdict counts the row as a regression: by the fresh
    machines when they measured it, and not while they leave it open."""
    if row.get("undecided"):
        return False
    if "fresh" in row:
        return row["fresh"]["slower"] >= FRESH_NEEDED
    return is_regression(row) or bool(row.get("repeated"))


def doubted(row):
    """Whether a speed or latency row would fail the verdict on one
    machine's word."""
    return row["tool"] in LATENCY_TOOLS and (row["unclear"] or regressed(row))


def shows_slowdown(row):
    """Whether one machine's own rounds show the row slower: by a change
    that counts, or by more than its tolerance."""
    return is_regression(row) or (
        row["tolerance"] is not None and
        slowdown(row["tool"], row["change"]) > row["tolerance"])


def fresh_rows(files, platform, part, row):
    """The row as each fresh machine measured it. One that ran short of its
    workload's rounds did not."""
    found = []
    for machine in range(1, FRESH_MACHINES + 1):
        data = files.get((platform, f"{part}{FRESH_SUFFIX}{machine}")) or {}
        if workload_of(row).removeprefix("=") in data.get("incomplete", ()):
            continue
        found += [one for one in data.get("rows", ())
                  if (one["tool"], one["label"]) ==
                  (row["tool"], row["label"])][:1]
    return found


def recheck(rows, sources, files, asked, bands, tolerances):
    """Lets the fresh machines decide each row in doubt, and returns the
    ones they were asked for (asked: --doubts' answer) and cannot decide,
    marked "undecided"."""
    left = []
    for row, (part, _) in zip(rows, sources):
        if not doubted(row):
            continue
        found = fresh_rows(files, row["platform"], part, row)
        judged = [judge_row(bands, tolerances, row["platform"], one)
                  for one in found]
        slower = sum(map(shows_slowdown, judged))
        if max(slower, len(judged) - slower) < FRESH_NEEDED:
            if row["platform"] in asked:
                row["undecided"] = True
                left.append(f"{row['platform']} / {part}, other machines: "
                            f"{row['tool']}, {row['label']}")
            continue
        # The median of all their rounds, which no stalled round moves. A
        # stall that the change causes is in most machines' percentiles.
        values = [round_values(one) for one in found]
        interval = None if None in values else median_interval(
            [change for one in values for change in round_changes(one)])
        bound = interval and slowdown_ends(row["tool"], interval)[1]
        row["fresh"] = {
            "changes": [one["change"] for one in judged], "slower": slower,
            "worse_bound": None if bound is None else round(bound, 2),
            "within": row["tolerance"] is None or (
                bound is not None and bound <= row["tolerance"])}
        row["unclear"] = (slower < FRESH_NEEDED and
                          not row["fresh"]["within"])
    return left


def parse_target(text):
    tool, _, label = text.strip().partition("/")
    if tool not in TARGETS or not label:
        raise ValueError(
            f"bad target {text!r}: want instructions/WORKLOAD, "
            "bytes-per-key/BYTES, memory/CASE, cpu/WORKLOAD, or "
            "throughput/, latency-p50/ or latency-p99/WORKLOAD / COMMAND")
    return tool, label


def target_platforms(tool, expected):
    """Where a target must show its gain."""
    platforms = TARGETS[tool][1]
    if platforms is not None:
        return platforms
    return tuple(sorted({platform for platform, _ in expected}))


def shows_gain(row):
    """Whether one machine's own rounds show the gain that a target on the
    row needs: a change that counts, and is large enough."""
    sign = 1 if row["tool"] in HIGHER_IS_BETTER else -1
    return (row["confirmed"] and
            sign * row["change"] >= TARGETS[row["tool"]][0])


def claimed_rows(rows, target, expected):
    """({platform: the target's row there, or None}, whether the gain is the
    fresh machines' to decide): one in speed or latency that every platform
    measured."""
    found = {row["platform"]: row for row in rows
             if (row["tool"], row["label"]) == target}
    claimed = {platform: found.get(platform)
               for platform in target_platforms(target[0], expected)}
    return claimed, target[0] in LATENCY_TOOLS and all(claimed.values())


def judge_target(rows, target, expected, files, bands, tolerances):
    """Whether the change shows a gain it claims. One in speed or latency is
    the fresh machines' to decide: "shown" says how many of them show it, and
    "undecided" that too few have a result. Decided, its change is the median
    of theirs, and "first" keeps the platform's own runner's."""
    tool, label = target
    claimed, asks = claimed_rows(rows, target, expected)
    platforms = {}
    for platform, row in claimed.items():
        entry = platforms[platform] = {
            "change": row["change"] if row else None,
            "met": bool(row and shows_gain(row))}
        if not asks:
            continue
        judged = [judge_row(bands, tolerances, platform, one)
                  for one in fresh_rows(files, platform, FRESH_PART, row)]
        gains = sum(map(shows_gain, judged))
        entry.update(
            others=[one["change"] for one in judged], shown=gains,
            met=gains >= FRESH_NEEDED,
            undecided=max(gains, len(judged) - gains) < FRESH_NEEDED)
        if not entry["undecided"]:
            entry["first"] = entry["change"]
            entry["change"] = round(statistics.median(entry["others"]), 2)
    sign = 1 if tool in HIGHER_IS_BETTER else -1
    return {"target": f"{tool}/{label}", "needed": sign * TARGETS[tool][0],
            "met": all(entry["met"] for entry in platforms.values()),
            "platforms": platforms}


def missed(target):
    """Whether a judged target is known not to show its gain."""
    return any(not entry["met"] and not entry.get("undecided")
               for entry in target["platforms"].values())


def undecided(targets):
    """The claimed gains that too few fresh machines measured, as recheck
    names rows."""
    return [f"{platform} / {FRESH_PART}, other machines: "
            + target["target"].replace("/", ", ", 1)
            for target in targets
            for platform, entry in target["platforms"].items()
            if entry.get("undecided")]


def one_machine(files, bands, linux_only, tolerances):
    """(rows, their (part, source), what is missing, what was expected): the
    verdict's rows by each platform's own runner."""
    expected = {key: tools for key, tools in EXPECTED.items()
                if not linux_only or key[0] in INSTRUCTION_PLATFORMS}
    confirms = {(platform, part.removesuffix(CONFIRM_SUFFIX)): data
                for (platform, part), data in files.items()
                if part.endswith(CONFIRM_SUFFIX)}
    missing = []
    rows = []
    sources = []
    for (platform, part), tools in expected.items():
        data = files.get((platform, part))
        name = f"{platform} / {part}"
        if data is None:
            missing.append(name)
            continue
        missing += [f"{name}: {label}" for label in data["incomplete"]]
        for tool in sorted(tools - {row["tool"] for row in data["rows"]}):
            missing.append(f"{name}: {tool}")
        for row in data["rows"]:
            if row["tool"] in tools | OPTIONAL:
                rows.append(judge_row(bands, tolerances, platform, row))
                sources.append((part, row))
    settle(rows, sources, confirms, bands, tolerances)
    corroborate(rows, tolerances)
    return rows, sources, missing, expected


def doubts(files, bands, linux_only=False, tolerances=None, targets=()):
    """{platform: its workloads to measure on fresh machines, for
    benchmark_rounds.py --workloads}: those of the rows in doubt, and of
    every claimed gain in speed or latency, also beside a target that is
    missed: each claim gets its answer. Nothing when something is missing, or
    a row fails that no machine's speed moves; nor when a platform has too
    many in doubt (FRESH_WORKLOADS)."""
    if tolerances is None:
        tolerances = load_tolerances()
    rows, _, missing, expected = one_machine(files, bands, linux_only,
                                             tolerances)
    failing = [row for row in rows if row["unclear"] or regressed(row)]
    if missing or not all(map(doubted, failing)):
        return {}
    found = {}

    def ask(row):
        workloads = found.setdefault(row["platform"], [])
        if workload_of(row) not in workloads:
            workloads.append(workload_of(row))

    for row in failing:
        ask(row)
    if any(len(workloads) > FRESH_WORKLOADS for workloads in found.values()):
        return {}
    for target in targets:
        claimed, asks = claimed_rows(rows, target, expected)
        if asks:
            for row in claimed.values():
                ask(row)
    return {platform: "; ".join(workloads)
            for platform, workloads in found.items()}


def judge(files, bands, targets=(), judge_changed=False, linux_only=False,
          tolerances=None, asked=()):
    """files: {(platform, part): the JSON of benchmark_rounds.py --json},
    {(platform, part + CONFIRM_SUFFIX): ...} for a second measurement, and
    {(platform, part + FRESH_SUFFIX + number): ...} for a fresh machine's.
    tolerances: tolerances.json's, by default. asked: the platforms that
    --doubts named, whose fresh machines have to answer."""
    if tolerances is None:
        tolerances = load_tolerances()
    rows, sources, missing, expected = one_machine(files, bands, linux_only,
                                                   tolerances)
    left = recheck(rows, sources, files, asked, bands, tolerances)
    verdicts = [judge_target(rows, target, expected, files, bands,
                             tolerances) for target in targets]
    left += undecided(verdicts)
    regressions = [row for row in rows if regressed(row)]
    unclear = [row for row in rows
               if row["unclear"] and not row.get("undecided")]
    if judge_changed:
        status = "judge-changed"
    elif missing:
        status = "incomplete"
    elif regressions:
        status = "regression"
    elif unclear:
        status = "unclear"
    elif any(map(missed, verdicts)):
        status = "no-gain"
    elif left:
        status = "incomplete"
        missing, left = left, []
    else:
        status = "pass-partial" if linux_only else "pass"
    # What the other machines say of a claimed gain: its size, that it is
    # none, or, undecided, nothing: then it is not listed either.
    claims = {(platform, verdict["target"]): entry for verdict in verdicts
              for platform, entry in verdict["platforms"].items()
              if "others" in entry}
    decided = {key: entry for key, entry in claims.items()
               if not entry["undecided"]}
    gains = []
    for row in rows:
        claim = claims.get((row["platform"], f"{row['tool']}/{row['label']}"))
        if claim is None:
            if row["confirmed"] and row["better"]:
                gains.append(row)
        elif claim["met"]:
            # The rest of the row is what the first machine measured.
            gains.append({key: row[key] for key in (
                "platform", "tool", "label", "band", "tolerance")} |
                         {key: claim[key]
                          for key in ("change", "first", "others")})
    # The base moved against itself by more than the band: the band is too
    # narrow for this row, so widen it (scripts/measure/README.md).
    noisy = [row for row in rows
             if row["band"] is not None and abs(row["aa"]) > row["band"]]
    return {"status": status, "rows": len(rows), "targets": verdicts,
            "regressions": regressions, "unclear": unclear,
            "cleared": [row for row in rows if ("both" in row or
                                                "fresh" in row) and
                        not regressed(row) and not row["unclear"] and
                        not row.get("undecided") and
                        not row.get("corroborated")],
            "corroborated": [row for row in rows
                             if row.get("corroborated")],
            "gains": gains, "noisy": noisy, "missing": missing,
            "undecided": left,
            "guarantee": guarantee(rows, tolerances, decided)}


def guarantee(rows, tolerances, decided):
    """{platform: {tool: tolerance}} for every platform all of whose rows
    with a tolerance are within it (on both measurements, for a row
    measured again), apart from corroborated rows, whose tools it leaves
    out: their bound is the server CPU's, not their own. It also leaves out
    the tool of a claimed gain that the other machines measure slower by
    more than the row's tolerance (decided: judge()'s, by platform and
    target)."""
    def disproved(row):
        claim = decided.get((row["platform"], f"{row['tool']}/{row['label']}"))
        return claim is not None and (
            slowdown(row["tool"], claim["change"]) > row["tolerance"])

    found = {}
    for platform in sorted({row["platform"] for row in rows}):
        judged = [row for row in rows if row["platform"] == platform and
                  row["tolerance"] is not None]
        unbounded = {row["tool"] for row in judged
                     if row.get("corroborated") or disproved(row)}
        if all(row["fresh"]["within"] and not regressed(row)
               if "fresh" in row else
               row["within"] or ("both" in row and row["both"]["within"])
               for row in judged if not row.get("corroborated")):
            found[platform] = {
                tool: value for tool, value in
                tolerances.get(platform, {}).items()
                if "/" not in tool and value is not None and
                tool not in unbounded and
                any(row["tool"] == tool for row in judged)}
    return found


def describe(row):
    if "first" in row:
        return (f"{row['platform']}, {row['tool']}, {row['label']}: "
                + describe_gain(row))
    text = (f"{row['platform']}, {row['tool']}, {row['label']}: "
            f"{row['change']:+.2f}% (A/A {row['aa']:+.2f}%, "
            f"band {row['band']}%")
    if row.get("interval"):
        low, high = row["interval"]
        text += f"; interval {low:+.2f}% to {high:+.2f}%"
    if row.get("tolerance") is not None:
        text += f", tolerance {row['tolerance']}%"
    text += ")"
    if "fresh" in row:
        text += ", on other machines " + ", ".join(
            f"{change:+.2f}%" for change in row["fresh"]["changes"])
    if "both" in row:
        both = row["both"]
        text += f", both measurements {both['change']:+.2f}%"
        if both.get("interval"):
            low, high = both["interval"]
            text += f" ({low:+.2f}% to {high:+.2f}%)"
        # The interval above can be widened, and then does not show why the
        # row is a regression (settle).
        least = both.get("better_bound")
        if row.get("repeated") and least is not None and (
                least > row["tolerance"]):
            text += f", the median round at least {least:.2f}% worse"
    return text


def describe_gain(entry):
    """A claimed gain's size on one platform, and each machine's."""
    if entry["change"] is None:
        return "missing"
    text = f"{entry['change']:+.2f}%"
    if "others" in entry:
        others = ", ".join(f"{change:+.2f}%" for change in entry["others"])
        first = (f"; the first: {entry['first']:+.2f}%" if "first" in entry
                 else "")
        text += f" (other machines: {others or 'no result'}{first})"
    return text


TOOL_NAMES = {"instructions": "instructions", "cpu": "server CPU",
              "throughput": "throughput", "latency-p50": "p50",
              "latency-p99": "p99", "bytes-per-key": "bytes per key",
              "memory": "memory"}


def magnitude(row):
    return -abs(row["change"])


def summary(verdict):
    """At most about 20 lines, which agents read instead of the tables."""
    lines = [f"**Verdict: {verdict['status']}** ({verdict['rows']} rows)"]
    for target in verdict["targets"]:
        changes = ", ".join(
            f"{platform} " + describe_gain(entry)
            for platform, entry in target["platforms"].items())
        state = ("met" if target["met"] else
                 "not met" if missed(target) else "not decided")
        lines.append(f"- Target {target['target']} "
                     f"(needs {target['needed']:+.0f}%): {state}: {changes}")
    # Of the cleared rows, macOS p99 has no tolerance to be within.
    cleared = {bounded: [row for row in verdict["cleared"]
                         if (row["tolerance"] is not None) == bounded]
               for bounded in (True, False)}
    for title, found, limit in (
            ("Regression", verdict["regressions"], 6),
            ("Not shown within its tolerance", verdict["unclear"], 6),
            ("Gain", verdict["gains"], 6),
            ("Within its tolerance when measured again", cleared[True], 4),
            ("Not shown by the other machines", cleared[False], 4),
            ("Not shown within its tolerance, but its workload's server CPU "
             "is", verdict["corroborated"], 4),
            ("Widen the band", verdict["noisy"], 2)):
        for row in sorted(found, key=magnitude)[:limit]:
            lines.append(f"- {title}: {describe(row)}")
        if len(found) > limit:
            lines.append(f"- {title}: {len(found) - limit} more in "
                         "verdict.json")
    for name in verdict["missing"][:4]:
        lines.append(f"- Missing: {name}")
    if len(verdict["missing"]) > 4:
        lines.append(f"- Missing: {len(verdict['missing']) - 4} more")
    if left := verdict["undecided"]:
        more = f", and {len(left) - 2} more" if len(left) > 2 else ""
        lines.append("- Not decided, too few results: "
                     f"{'; '.join(left[:2])}{more}")
    for platform, tools in verdict.get("guarantee", {}).items():
        bounds = ", ".join(f"{TOOL_NAMES.get(tool, tool)} {value:g}%"
                           for tool, value in tools.items())
        lines.append(f"- Guarantee, {platform}: no slowdown beyond "
                     f"{bounds} (90% confidence)")
    return "\n".join(lines)


def load_files(directory):
    """{(platform, part): data} from PLATFORM--PART.json files, a second
    measurement's part ending in CONFIRM_SUFFIX, a fresh machine's in
    FRESH_SUFFIX and its number."""
    files = {}
    for name in sorted(os.listdir(directory)):
        if name.endswith(".json") and "--" in name:
            platform, _, part = name.removesuffix(".json").partition("--")
            with open(os.path.join(directory, name)) as file:
                files[(platform, part)] = json.load(file)
    return files


def main():
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", nargs="?",
                        help="where the jobs' JSON files are")
    parser.add_argument("--suspects", metavar="FILE",
                        help="print the workloads of FILE's unclear rows, "
                             "for benchmark_rounds.py --workloads, and judge "
                             "nothing (needs --platform)")
    parser.add_argument("--platform", help="the platform FILE measured")
    parser.add_argument("--doubts", action="store_true",
                        help="print {platform: workloads} for the rows of "
                             "the directory's files, and the gains of "
                             "--targets, that fresh machines have to "
                             "decide, and judge nothing")
    parser.add_argument("--asked", metavar="JSON", default="{}",
                        help="what --doubts printed: a row that its fresh "
                             "machines did not decide is undecided")
    parser.add_argument("--targets", default="",
                        help="what the change claims to improve, separated "
                             "by semicolons, such as "
                             "'instructions/list-edits; memory/one sorted "
                             "set, 1M members'")
    parser.add_argument("--judge-changed", action="store_true",
                        help="the change edits the measurement scripts")
    parser.add_argument("--platforms", choices=("all", "linux"),
                        default="all", help="what was measured")
    parser.add_argument("--output", default="verdict.json")
    options = parser.parse_args()
    with open(BANDS) as file:
        bands = json.load(file)
    tolerances = load_tolerances()
    if options.suspects:
        if not options.platform:
            parser.error("--suspects needs --platform")
        with open(options.suspects) as file:
            print("; ".join(suspects(json.load(file), options.platform,
                                     bands, tolerances)))
        return 0
    if not options.directory:
        parser.error("give the directory of the jobs' JSON files")
    try:
        targets = [parse_target(item) for item in options.targets.split(";")
                   if item.strip()]
    except ValueError as error:
        parser.error(str(error))
    if options.doubts:
        print(json.dumps(doubts(load_files(options.directory), bands,
                                options.platforms == "linux", tolerances,
                                targets)))
        return 0
    verdict = judge(load_files(options.directory), bands, targets,
                    options.judge_changed, options.platforms == "linux",
                    tolerances, json.loads(options.asked or "{}"))
    with open(options.output, "w") as file:
        json.dump(verdict, file, indent=1)
    print(summary(verdict))


if __name__ == "__main__":
    sys.exit(main())

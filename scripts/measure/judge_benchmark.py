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
better when it grows; every other metric is better when it shrinks.

Statuses, the first that applies:
  judge-changed  the pull request edits the measurement scripts or workflow,
                 so a person has to judge it
  incomplete     a platform or a row is missing, or ran fewer rounds
  regression     a row is worse by a change that counts (an instruction
                 count, by more than 1%, and bytes per key, by more than
                 0.25%): more instructions, CPU, latency or memory, or less
                 throughput
  no-gain        a target named with --targets does not show its gain
  pass-partial   nothing else applies, but only Linux was measured
  pass           otherwise
"""

import argparse
import json
import os
import statistics
import sys

BANDS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "noise_bands.json")
# compare_builds.py's measurements, which every platform's cpu job reports.
LATENCY_TOOLS = {"cpu", "throughput", "latency-p50", "latency-p99"}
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


def percent(old, new):
    old, new = statistics.median(old), statistics.median(new)
    return (new / old - 1) * 100 if old else 0.0


def band_for(bands, platform, tool, label):
    """The row's noise band in percent; None when it has none."""
    table = bands.get(platform, {})
    if tool == "memory" and "idle connections" in label:
        return table.get("memory/idle")
    return table.get(f"{tool}/{label}", table.get(tool))


def judge_row(bands, platform, row):
    runs = row["runs"]
    base, head, again = runs["base"], runs["head"], runs["again"]
    change, noise = percent(base, head), percent(base, again)
    band = band_for(bands, platform, row["tool"], row["label"])
    # Without a band, such as a macOS instruction count, nothing is known of
    # the row's noise, so its changes are never confirmed.
    separate = max(head) < min(base) or min(head) > max(base)
    confirmed = (band is not None and abs(change) > band and
                 abs(change) > abs(noise) and separate)
    # Better: fewer instructions, less CPU, latency, or memory, or more
    # throughput.
    sign = 1 if row["tool"] in HIGHER_IS_BETTER else -1
    return {"platform": platform, "tool": row["tool"], "label": row["label"],
            "change": round(change, 2), "aa": round(noise, 2), "band": band,
            "confirmed": confirmed, "better": sign * change > 0,
            "worse": sign * change < 0}


def is_regression(row):
    if not row["confirmed"] or not row["worse"]:
        return False
    floors = {"instructions": INSTRUCTION_REGRESSION,
              "bytes-per-key": BYTES_PER_KEY_REGRESSION}
    return abs(row["change"]) > floors.get(row["tool"], 0)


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


def judge_target(rows, target, expected):
    tool, label = target
    needed = TARGETS[tool][0]
    sign = 1 if tool in HIGHER_IS_BETTER else -1
    found = {row["platform"]: row for row in rows
             if (row["tool"], row["label"]) == target}
    platforms = {}
    for platform in target_platforms(tool, expected):
        row = found.get(platform)
        platforms[platform] = {
            "change": row["change"] if row else None,
            "met": bool(row and row["confirmed"] and
                        sign * row["change"] >= needed)}
    return {"target": f"{tool}/{label}", "needed": sign * needed,
            "met": all(entry["met"] for entry in platforms.values()),
            "platforms": platforms}


def judge(files, bands, targets=(), judge_changed=False, linux_only=False):
    """files: {(platform, part): the JSON of benchmark_rounds.py --json}."""
    expected = {key: tools for key, tools in EXPECTED.items()
                if not linux_only or key[0] in INSTRUCTION_PLATFORMS}
    missing = []
    rows = []
    for (platform, part), tools in expected.items():
        data = files.get((platform, part))
        name = f"{platform} / {part}"
        if data is None:
            missing.append(name)
            continue
        missing += [f"{name}: {label}" for label in data["incomplete"]]
        for tool in sorted(tools - {row["tool"] for row in data["rows"]}):
            missing.append(f"{name}: {tool}")
        rows += [judge_row(bands, platform, row) for row in data["rows"]
                 if row["tool"] in tools | OPTIONAL]
    verdicts = [judge_target(rows, target, expected) for target in targets]
    regressions = [row for row in rows if is_regression(row)]
    if judge_changed:
        status = "judge-changed"
    elif missing:
        status = "incomplete"
    elif regressions:
        status = "regression"
    elif not all(verdict["met"] for verdict in verdicts):
        status = "no-gain"
    else:
        status = "pass-partial" if linux_only else "pass"
    # Worse than the band without being confirmed: worth one more run.
    recheck = [row for row in rows
               if row["band"] is not None and row["worse"] and
               abs(row["change"]) > row["band"] and not row["confirmed"]]
    # The base moved against itself by more than the band: the band is too
    # narrow for this row, so widen it (scripts/measure/README.md).
    noisy = [row for row in rows
             if row["band"] is not None and abs(row["aa"]) > row["band"]]
    return {"status": status, "rows": len(rows), "targets": verdicts,
            "regressions": regressions, "recheck": recheck,
            "gains": [row for row in rows
                      if row["confirmed"] and row["better"]],
            "noisy": noisy, "missing": missing}


def describe(row):
    return (f"{row['platform']}, {row['tool']}, {row['label']}: "
            f"{row['change']:+.2f}% (A/A {row['aa']:+.2f}%, "
            f"band {row['band']}%)")


def magnitude(row):
    return -abs(row["change"])


def summary(verdict):
    """At most about 20 lines, which agents read instead of the tables."""
    lines = [f"**Verdict: {verdict['status']}** ({verdict['rows']} rows)"]
    for target in verdict["targets"]:
        changes = ", ".join(
            f"{platform} " + ("missing" if entry["change"] is None
                              else f"{entry['change']:+.2f}%")
            for platform, entry in target["platforms"].items())
        state = "met" if target["met"] else "not met"
        lines.append(f"- Target {target['target']} "
                     f"(needs {target['needed']:+.0f}%): {state}: {changes}")
    for title, key, limit in (("Regression", "regressions", 6),
                              ("Gain", "gains", 6),
                              ("Run again", "recheck", 4),
                              ("Widen the band", "noisy", 2)):
        found = verdict.get(key, [])
        for row in sorted(found, key=magnitude)[:limit]:
            lines.append(f"- {title}: {describe(row)}")
        if len(found) > limit:
            lines.append(f"- {title}: {len(found) - limit} more in "
                         "verdict.json")
    for name in verdict["missing"][:4]:
        lines.append(f"- Missing: {name}")
    if len(verdict["missing"]) > 4:
        lines.append(f"- Missing: {len(verdict['missing']) - 4} more")
    return "\n".join(lines)


def load_files(directory):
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
    parser.add_argument("directory", help="where the jobs' JSON files are")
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
    try:
        targets = [parse_target(item) for item in options.targets.split(";")
                   if item.strip()]
    except ValueError as error:
        parser.error(str(error))
    with open(BANDS) as file:
        bands = json.load(file)
    verdict = judge(load_files(options.directory), bands, targets,
                    options.judge_changed, options.platforms == "linux")
    with open(options.output, "w") as file:
        json.dump(verdict, file, indent=1)
    print(summary(verdict))


if __name__ == "__main__":
    sys.exit(main())

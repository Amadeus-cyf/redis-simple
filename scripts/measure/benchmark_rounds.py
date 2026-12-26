#!/usr/bin/env python3
"""Measures a base and a head build in alternating rounds, with an A/A pair.

The benchmark workflow (.github/workflows/benchmark.yml) runs this on every
platform, where a shared runner's speed drifts during a job. Each round
measures the base build, the head build, and the base build again, one
after another. The base against itself, the A/A column, shows how much the
numbers move on that machine without any change: a change of a similar size
is noise. Every table gives each build's median and, in parentheses, the
range (minimum to maximum) of its runs. The tools:

  instructions    callgrind instruction counts per workload, from
                  profile_server.sh (Linux, needs valgrind)
  bytes-per-key   resident memory per key, from measure_server_memory.sh
  latency         server CPU seconds, requests per second, and p50 and p99
                  latency (of every round's requests together) for
                  compare_builds.py's workloads; on macOS also the
                  instructions the server retired, where the machine
                  counts them (virtual machines may not), since CPU
                  seconds move more between runs there
  memory          the memory compare_builds.py's cases add to the server:
                  resident memory on Linux, the physical footprint on macOS

  scripts/measure/benchmark_rounds.py BASE HEAD
  scripts/measure/benchmark_rounds.py BASE HEAD --tools latency,memory \\
      --workloads "small-mix; AOF always, pipeline 16; sorted set" --rounds 3

--workloads takes items separated by semicolons, since some of
compare_builds.py's labels hold commas: profile_server.sh's workload names,
"bytes-per-key", and text to look for in compare_builds.py's labels, as its
--case does. An item that starts with "=" is a whole label, matched exactly
("=no pipeline" leaves out "AOF always, no pipeline"), as the judge's
--suspects names the workloads its unclear rows need measured again. When
BASE is a redis-server, profile_server.sh and measure_server_memory.sh,
which run only this server, measure HEAD alone.

--time-limit starts no round after that many minutes, so a slow runner
still finishes its job: the tables keep the rounds that ran, and a line
under each names the rows that ran fewer and the ones left out.
"""

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
PROFILE_SERVER = os.path.join(DIRECTORY, "profile_server.sh")
MEASURE_SERVER_MEMORY = os.path.join(DIRECTORY, "measure_server_memory.sh")
sys.path.insert(0, DIRECTORY)
import compare_builds  # noqa: E402
import latency_distribution  # noqa: E402

TOOLS = ["instructions", "bytes-per-key", "latency", "memory"]


def log(message):
    print(message, file=sys.stderr, flush=True)


def change(old, new, digits=1):
    return f"{(new / old - 1) * 100:+.{digits}f}%" if old else "n/a"


def cell(values, form, center=None):
    """The median of values (or center) and, with more than one, their
    range."""
    text = form(statistics.median(values) if center is None else center)
    if len(values) > 1:
        text += f" ({form(min(values))}–{form(max(values))})"
    return text


def millions(count):
    return f"{count / 1e6:,.2f}M"


def print_row(cells):
    print("| " + " | ".join(cells) + " |", flush=True)


def print_header(header):
    print_row(header)
    print("|" + " --- |" * len(header))


class Comparison:
    """The builds of one comparison, and the columns of its tables."""

    def __init__(self, baseline, binary, names, rounds, minutes):
        self.base, self.head = names
        self.again = f"{self.base} again"
        self.builds = {self.base: baseline, self.head: binary,
                       self.again: baseline}
        self.rounds = rounds
        self.deadline = time.monotonic() + minutes * 60 if minutes else None
        # For --json: one entry per row, and the rows the time limit cut
        # short or left out.
        self.records = []
        self.incomplete = []
        # profile_server.sh and measure_server_memory.sh pass options only
        # this server has, so they measure a redis-server baseline's head
        # alone.
        self.own_builds = self.builds
        if os.path.basename(baseline) == "redis-server":
            self.own_builds = {self.head: binary}

    def out_of_time(self):
        return self.deadline is not None and time.monotonic() >= self.deadline

    def rounds_in_time(self):
        """Round numbers from 1, until the rounds or the time run out."""
        for number in range(1, self.rounds + 1):
            if self.out_of_time():
                return
            # Base, head, and base again share each round's seeds, so hash
            # placement and redis-benchmark's keys are the same for all
            # three. A build without ERUKV_HASH_SEED_FROM_ENVIRONMENT
            # ignores the first. One from before the rename reads the second.
            for name in ("ERUKV_HASH_SEED", "REDIS_SIMPLE_HASH_SEED",
                         "MEASURE_SEED"):
                os.environ[name] = str(number)
            yield number

    def record(self, tool, label, runs, rounds_done, distributions=None):
        """Keeps a row's runs, and a latency row's distributions
        ({build: [each round's latency_distribution.Run.distribution]}), for
        --json."""
        names = {self.base: "base", self.head: "head", self.again: "again"}
        entry = {"tool": tool, "label": label, "rounds": rounds_done,
                 "runs": {names[name]: values
                          for name, values in runs.items()}}
        if distributions is not None:
            entry["distributions"] = {
                names[name]: [list(map(list, d)) for d in values]
                for name, values in distributions.items()}
        self.records.append(entry)

    def header(self, first_columns, unit, builds):
        if len(builds) == 1:
            return [*first_columns, f"{self.head} {unit}"]
        return [*first_columns, f"{self.base} {unit}", f"{self.head} {unit}",
                "Change", "A/A"]

    def row(self, first_cells, runs, form, digits=1, centers=None):
        """Cells for {build: [value of each run]}, after first_cells. Each
        build's value is its runs' median, or its entry in centers."""
        values = {name: statistics.median(runs[name])
                  if centers is None else centers[name] for name in runs}
        if len(runs) == 1:
            return [*first_cells,
                    cell(runs[self.head], form, values[self.head])]
        base, head, again = (values[self.base], values[self.head],
                             values[self.again])
        return [*first_cells, cell(runs[self.base], form, base),
                cell(runs[self.head], form, head),
                change(base, head, digits), change(base, again, digits)]


def print_left_out(rounds, short=(), skipped=()):
    """Notes under a table what the time limit left out of it.

    short holds (label, rounds run) for the rows that ran fewer rounds.
    """
    if short:
        rows = "; ".join(f"{label} ({done} of {rounds})"
                         for label, done in short)
        print(f"**Out of time: fewer rounds for {rows}.**\n")
    if skipped:
        print(f"**Out of time before: {'; '.join(skipped)}.**\n")


def profile_workloads():
    """The workload names profile_server.sh accepts, from its usage text."""
    usage = subprocess.run([PROFILE_SERVER, "-h"], capture_output=True,
                           text=True).stderr
    for line in usage.splitlines():
        if line.startswith("workloads: "):
            return line.removeprefix("workloads: ").split(",")
    raise RuntimeError("profile_server.sh printed no workload names")


def run_profile(binary, workloads):
    """Returns {workload: instructions} of one profile_server.sh run."""
    with tempfile.TemporaryDirectory() as directory:
        output = subprocess.run(
            [PROFILE_SERVER, "-w", ",".join(workloads), binary],
            env={**os.environ, "PROFILE_OUTPUT_DIR": directory},
            stdout=subprocess.PIPE, text=True, check=True).stdout
    counts = {}
    for line in output.splitlines()[1:]:
        workload, instructions = line.split()
        counts[workload] = int(instructions)
    return counts


def measure_instructions(comparison, workloads):
    builds = comparison.own_builds
    runs = {workload: {name: [] for name in builds} for workload in workloads}
    rounds_done = 0
    for rounds_done in comparison.rounds_in_time():
        for name, binary in builds.items():
            log(f"instructions: round {rounds_done}, {name}")
            for workload, count in run_profile(binary, workloads).items():
                runs[workload][name].append(count)
    if not rounds_done:
        comparison.incomplete.append("instructions")
        print_left_out(comparison.rounds, skipped=["instructions"])
        return
    print("### Instructions (callgrind, `profile_server.sh`)\n")
    print_header(comparison.header(["Workload"], "instructions", builds))
    for workload in workloads:
        print_row(comparison.row([workload], runs[workload], millions, 2))
        comparison.record("instructions", workload, runs[workload],
                          rounds_done)
    print()
    if rounds_done < comparison.rounds:
        comparison.incomplete.append("instructions")
        print_left_out(comparison.rounds, [("every row", rounds_done)])


def run_memory_per_key(binary, settle_seconds):
    """{value size: bytes per key} from one measure_server_memory.sh run."""
    environment = {**os.environ,
                   "MEMORY_SETTLE_SECONDS": str(settle_seconds)}
    output = subprocess.run([MEASURE_SERVER_MEMORY, binary],
                            stdout=subprocess.PIPE, text=True,
                            env=environment, check=True).stdout
    # Columns: build, value size, idle KiB, loaded KiB, keys, bytes per key.
    rows = [line.split() for line in output.splitlines()[1:]]
    # The table keeps only the last column; the log keeps what it came from.
    for fields in rows:
        log(f"  {fields[1]}-byte values: idle {fields[2]} KiB, loaded "
            f"{fields[3]} KiB, {fields[4]} keys")
    return {int(fields[1]): float(fields[5]) for fields in rows}


def measure_bytes_per_key(comparison, settle_seconds):
    builds = comparison.own_builds
    runs = {}
    rounds_done = 0
    for rounds_done in comparison.rounds_in_time():
        for name, binary in builds.items():
            log(f"bytes-per-key: round {rounds_done}, {name}")
            for size, per_key in run_memory_per_key(
                    binary, settle_seconds).items():
                runs.setdefault(size, {n: [] for n in builds})[name].append(
                    per_key)
    if not rounds_done:
        comparison.incomplete.append("bytes-per-key")
        print_left_out(comparison.rounds, skipped=["bytes-per-key"])
        return
    print("### Memory per key (`measure_server_memory.sh`)\n")
    print_header(comparison.header(["Value bytes"], "bytes/key", builds))
    for size in sorted(runs):
        print_row(comparison.row([str(size)], runs[size], "{:.1f}".format))
        comparison.record("bytes-per-key", str(size), runs[size], rounds_done)
    print()
    if rounds_done < comparison.rounds:
        comparison.incomplete.append("bytes-per-key")
        print_left_out(comparison.rounds, [("every row", rounds_done)])


def measure_latency(comparison, workloads, port):
    builds = comparison.builds
    instruction_rows, cpu_rows, throughput_rows, latency_rows = [], [], [], []
    short, skipped = [], []
    for workload in workloads:
        label = workload[0]
        cpu = {name: [] for name in builds}
        instructions = {name: [] for name in builds}
        tests = {name: {} for name in builds}
        rounds_done = 0
        # One round at a time, so the time limit can stop a workload
        # between rounds; each round runs base, head, and base again.
        for rounds_done in comparison.rounds_in_time():
            log(f"latency: {label}, round {rounds_done}")
            _, round_cpu, round_instructions, round_tests = next(
                compare_builds.latency_runs(builds, port, 1, [workload]))
            for name in builds:
                cpu[name] += round_cpu[name]
                instructions[name] += round_instructions[name]
                for test, values in round_tests[name].items():
                    tests[name].setdefault(test, []).extend(values)
        if not rounds_done:
            skipped.append(label)
            continue
        if rounds_done < comparison.rounds:
            short.append((label, rounds_done))
        if all(len(instructions[name]) == rounds_done for name in builds):
            instruction_rows.append(
                comparison.row([label], instructions, millions, 2))
            comparison.record("server-instructions", label, instructions,
                              rounds_done)
        cpu_rows.append(comparison.row([label], cpu, "{:.2f}".format))
        comparison.record("cpu", label, cpu, rounds_done)
        shown = label
        for test in tests[comparison.base]:
            # Each run gives (requests per second, p50 ms, p99 ms). The
            # judge reads every one of them, by "<workload> / <command>".
            row_label = f"{label} / {test}"
            rps = {name: [run.rps for run in tests[name][test]]
                   for name in builds}
            throughput_rows.append(
                comparison.row([shown, test], rps, "{:,.0f}".format))
            comparison.record("throughput", row_label, rps, rounds_done)
            distributions = {name: [run.distribution
                                    for run in tests[name][test]]
                             for name in builds}
            cells = [shown, test]
            # Each round's percentile and the pooled one are read from the
            # distributions the same way: redis-benchmark prints the top of
            # the histogram bucket, which can lie above the pooled value.
            for percentile in (50, 99):
                values = {name: [latency_distribution.pooled_percentile(
                    [distribution], percentile)
                    for distribution in distributions[name]]
                    for name in builds}
                pooled = {name: latency_distribution.pooled_percentile(
                    distributions[name], percentile) for name in builds}
                latency_rows.append(comparison.row(
                    [*cells, f"p{percentile}"], values, "{:.3f}".format,
                    centers=pooled))
                comparison.record(f"latency-p{percentile}", row_label,
                                  values, rounds_done, distributions)
                cells = ["", ""]
            shown = ""
    if instruction_rows:
        print("### Server instructions (`compare_builds.py`)\n")
        print_header(comparison.header(["Workload"], "instructions", builds))
        for row in instruction_rows:
            print_row(row)
        print()
    elif sys.platform == "darwin":
        print("This machine counts no instructions per process, as virtual "
              "machines without CPU counters do, so only CPU seconds "
              "compare the server's work.\n")
    print("### Server CPU seconds (`compare_builds.py`)\n")
    print_header(comparison.header(["Workload"], "CPU s", builds))
    for row in cpu_rows:
        print_row(row)
    print("\n### Throughput (`compare_builds.py`)\n")
    print_header(comparison.header(["Workload", "Command"], "requests/s",
                                   builds))
    for row in throughput_rows:
        print_row(row)
    print("\n### Latency (`compare_builds.py`)\n")
    print("Each build's p50 and p99 are of every round's requests together; "
          "the range is of each round's own value.\n")
    print_header(comparison.header(["Workload", "Command", "Percentile"],
                                   "ms", builds))
    for row in latency_rows:
        print_row(row)
    print()
    comparison.incomplete += [label for label, _ in short] + skipped
    print_left_out(comparison.rounds, short, skipped)


def measure_memory(comparison, cases, port, settle_seconds):
    builds = comparison.builds
    kind = "resident" if sys.platform != "darwin" else "physical footprint"
    print(f"### Memory, {kind} (`compare_builds.py`)\n")
    print_header(comparison.header(["Data"], "MiB", builds))
    short, skipped = [], []
    for case in cases:
        label = case[0]
        used = {name: [] for name in builds}
        rounds_done = 0
        # One round at a time, as in measure_latency.
        for rounds_done in comparison.rounds_in_time():
            log(f"memory: {label}, round {rounds_done}")
            _, round_used = next(compare_builds.memory_runs(
                builds, port, [case], settle_seconds, 1))
            for name in builds:
                used[name] += round_used[name]
        if not rounds_done:
            skipped.append(label)
            continue
        if rounds_done < comparison.rounds:
            short.append((label, rounds_done))
        print_row(comparison.row([label], used, "{:.1f}".format))
        comparison.record("memory", label, used, rounds_done)
    print()
    comparison.incomplete += [label for label, _ in short] + skipped
    print_left_out(comparison.rounds, short, skipped)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("baseline", help="the base build's server binary")
    parser.add_argument("binary", help="the head build's server binary")
    parser.add_argument("--rounds", type=int, default=5,
                        help="runs per build and workload (default 5)")
    parser.add_argument("--tools", default=",".join(TOOLS),
                        help="comma-separated tools to run (default all: "
                             f"{','.join(TOOLS)})")
    parser.add_argument("--workloads", default="",
                        help="workloads separated by semicolons "
                             "(default all)")
    parser.add_argument("--names", default="base,head",
                        help="the builds' names in the tables (default "
                             "base,head)")
    parser.add_argument("--port", type=int, default=7450,
                        help="port of compare_builds.py's servers")
    parser.add_argument("--settle", type=float, default=3.0,
                        help="seconds to wait after loading before reading "
                             "memory, in both memory tools (default 3; "
                             "measure_server_memory.sh's "
                             "MEMORY_SETTLE_SECONDS)")
    parser.add_argument("--time-limit", type=float, default=0,
                        help="minutes after which no measurement starts "
                             "(default no limit)")
    parser.add_argument("--json", default="",
                        help="file to write every run's value to, for "
                             "judge_benchmark.py")
    options = parser.parse_args()
    if options.rounds < 1:
        parser.error("--rounds must be at least 1")
    if options.time_limit < 0:
        parser.error("--time-limit must not be negative")
    tools = [tool for tool in options.tools.split(",") if tool]
    unknown = sorted(set(tools) - set(TOOLS))
    if unknown:
        parser.error(f"unknown tools: {', '.join(unknown)}")
    names = options.names.split(",")
    if len(names) != 2 or not all(names) or names[0] == names[1]:
        parser.error("--names takes two different names")
    for binary in (options.baseline, options.binary):
        if not os.access(binary, os.X_OK):
            parser.error(f"not an executable server binary: {binary}")
    needs_benchmark = set(tools) - {"memory"}
    if needs_benchmark and shutil.which("redis-benchmark") is None:
        parser.error("redis-benchmark is not on PATH")

    filters = [item.strip() for item in options.workloads.split(";")
               if item.strip()]
    profiled = profile_workloads()
    latency_labels = [w[0] for w in compare_builds.LATENCY_WORKLOADS]
    memory_labels = [c[0] for c in compare_builds.MEMORY_CASES]

    def matches(item, label, exact):
        if item.startswith("="):
            return item[1:] == label
        return item == label if exact else item in label

    unmatched = [
        item for item in filters
        if item.removeprefix("=") not in profiled and
        item != "bytes-per-key" and
        not any(matches(item, label, False)
                for label in latency_labels + memory_labels)]
    if unmatched:
        parser.error(f"no workload matches: {'; '.join(unmatched)} "
                     "(separate workloads with semicolons)")

    def chosen(labels, exact):
        if not filters:
            return labels
        return [label for label in labels
                if any(matches(item, label, exact) for item in filters)]

    comparison = Comparison(options.baseline, options.binary, names,
                            options.rounds, options.time_limit)
    runs = "1 run" if options.rounds == 1 else f"{options.rounds} runs"
    print(f"Median (range) of {runs} per build. Each round "
          f"runs {comparison.base}, {comparison.head}, then "
          f"{comparison.again}; A/A compares {comparison.again} with "
          f"{comparison.base}. A change counts only when it is larger than "
          "both its A/A change and the platform's noise band "
          "(scripts/measure/README.md), and the ranges do not overlap.\n",
          flush=True)
    compare_builds.raise_open_file_limit()
    workloads = [w for w in compare_builds.LATENCY_WORKLOADS
                 if w[0] in chosen(latency_labels, exact=False)]
    cases = [c for c in compare_builds.MEMORY_CASES
             if c[0] in chosen(memory_labels, exact=False)]
    measurements = [
        ("instructions", chosen(profiled, exact=True),
         lambda: measure_instructions(comparison,
                                      chosen(profiled, exact=True))),
        ("bytes-per-key", chosen(["bytes-per-key"], exact=True),
         lambda: measure_bytes_per_key(comparison, options.settle)),
        ("latency", workloads,
         lambda: measure_latency(comparison, workloads, options.port)),
        ("memory", cases,
         lambda: measure_memory(comparison, cases, options.port,
                                options.settle)),
    ]
    measurements = [(tool, measure) for tool, selected, measure in measurements
                    if tool in tools and selected]
    if not measurements:
        print("No selected workload belongs to these tools.\n")
    left_out = []
    for tool, measure in measurements:
        if comparison.out_of_time():
            left_out.append(tool)
        else:
            measure()
    if left_out:
        print(f"**Out of time before: {'; '.join(left_out)}.**\n")
    if options.json:
        with open(options.json, "w") as file:
            json.dump({"rounds": options.rounds,
                       "incomplete": comparison.incomplete + left_out,
                       "rows": comparison.records}, file)


if __name__ == "__main__":
    main()

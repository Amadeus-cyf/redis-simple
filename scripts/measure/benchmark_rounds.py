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
  latency         server CPU seconds, requests per second, and p99 latency
                  for compare_builds.py's workloads
  memory          the memory compare_builds.py's cases add to the server:
                  resident memory on Linux, the physical footprint on macOS

  scripts/measure/benchmark_rounds.py BASE HEAD
  scripts/measure/benchmark_rounds.py BASE HEAD --tools latency,memory \\
      --workloads "small-mix; AOF always, pipeline 16; sorted set" --rounds 3

--workloads takes items separated by semicolons, since some of
compare_builds.py's labels hold commas: profile_server.sh's workload names,
"bytes-per-key", and text to look for in compare_builds.py's labels, as its
--case does. When
BASE is a redis-server, profile_server.sh and measure_server_memory.sh,
which run only this server, measure HEAD alone.
"""

import argparse
import os
import shutil
import statistics
import subprocess
import sys
import tempfile

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
PROFILE_SERVER = os.path.join(DIRECTORY, "profile_server.sh")
MEASURE_SERVER_MEMORY = os.path.join(DIRECTORY, "measure_server_memory.sh")
sys.path.insert(0, DIRECTORY)
import compare_builds  # noqa: E402

TOOLS = ["instructions", "bytes-per-key", "latency", "memory"]


def log(message):
    print(message, file=sys.stderr, flush=True)


def change(old_values, new_values, digits=1):
    old = statistics.median(old_values)
    new = statistics.median(new_values)
    return f"{(new / old - 1) * 100:+.{digits}f}%" if old else "n/a"


def cell(values, form):
    """The median of values and, with more than one, their range."""
    text = form(statistics.median(values))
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

    def __init__(self, baseline, binary, names, rounds):
        self.base, self.head = names
        self.again = f"{self.base} again"
        self.builds = {self.base: baseline, self.head: binary,
                       self.again: baseline}
        self.rounds = rounds
        # profile_server.sh and measure_server_memory.sh pass options only
        # this server has, so they measure a redis-server baseline's head
        # alone.
        self.own_builds = self.builds
        if os.path.basename(baseline) == "redis-server":
            self.own_builds = {self.head: binary}

    def header(self, first_columns, unit, builds):
        if len(builds) == 1:
            return [*first_columns, f"{self.head} {unit}"]
        return [*first_columns, f"{self.base} {unit}", f"{self.head} {unit}",
                "Change", "A/A"]

    def row(self, first_cells, runs, form, digits=1):
        """Cells for {build: [value of each run]}, after first_cells."""
        if len(runs) == 1:
            return [*first_cells, cell(runs[self.head], form)]
        base, head, again = (runs[self.base], runs[self.head],
                             runs[self.again])
        return [*first_cells, cell(base, form), cell(head, form),
                change(base, head, digits), change(base, again, digits)]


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
    for round_number in range(1, comparison.rounds + 1):
        for name, binary in builds.items():
            log(f"instructions: round {round_number}, {name}")
            for workload, count in run_profile(binary, workloads).items():
                runs[workload][name].append(count)
    print("### Instructions (callgrind, `profile_server.sh`)\n")
    print_header(comparison.header(["Workload"], "instructions", builds))
    for workload in workloads:
        print_row(comparison.row([workload], runs[workload], millions, 2))
    print()


def run_memory_per_key(binary):
    """{value size: bytes per key} from one measure_server_memory.sh run."""
    output = subprocess.run([MEASURE_SERVER_MEMORY, binary],
                            stdout=subprocess.PIPE, text=True,
                            check=True).stdout
    # Columns: build, value size, idle KiB, loaded KiB, keys, bytes per key.
    return {int(fields[1]): float(fields[5])
            for fields in map(str.split, output.splitlines()[1:])}


def measure_bytes_per_key(comparison):
    builds = comparison.own_builds
    runs = {}
    for round_number in range(1, comparison.rounds + 1):
        for name, binary in builds.items():
            log(f"bytes-per-key: round {round_number}, {name}")
            for size, per_key in run_memory_per_key(binary).items():
                runs.setdefault(size, {n: [] for n in builds})[name].append(
                    per_key)
    print("### Memory per key (`measure_server_memory.sh`)\n")
    print_header(comparison.header(["Value bytes"], "bytes/key", builds))
    for size in sorted(runs):
        print_row(comparison.row([str(size)], runs[size], "{:.1f}".format))
    print()


def measure_latency(comparison, workloads, port):
    cpu_rows, throughput_rows = [], []
    for label, cpu, tests in compare_builds.latency_runs(
            comparison.builds, port, comparison.rounds, workloads):
        log(f"latency: {label}")
        cpu_rows.append(comparison.row([label], cpu, "{:.2f}".format))
        for test in tests[comparison.base]:
            # (requests per second, p50 ms, p99 ms) of each run.
            rps = {name: [run[0] for run in tests[name][test]]
                   for name in comparison.builds}
            p99 = {name: [run[2] for run in tests[name][test]]
                   for name in comparison.builds}
            throughput_rows.append(
                comparison.row([label, test], rps, "{:,.0f}".format) +
                [f"{statistics.median(p99[comparison.base]):.3f}",
                 f"{statistics.median(p99[comparison.head]):.3f}"])
            label = ""
    builds = comparison.builds
    print("### Server CPU seconds (`compare_builds.py`)\n")
    print_header(comparison.header(["Workload"], "CPU s", builds))
    for row in cpu_rows:
        print_row(row)
    print("\n### Throughput (`compare_builds.py`)\n")
    print_header(comparison.header(["Workload", "Command"], "requests/s",
                                   builds) +
                 [f"{comparison.base} p99 ms", f"{comparison.head} p99 ms"])
    for row in throughput_rows:
        print_row(row)
    print()


def measure_memory(comparison, cases, port, settle_seconds):
    kind = "resident" if sys.platform != "darwin" else "physical footprint"
    print(f"### Memory, {kind} (`compare_builds.py`)\n")
    print_header(comparison.header(["Data"], "MiB", comparison.builds))
    for label, used in compare_builds.memory_runs(
            comparison.builds, port, cases, settle_seconds,
            comparison.rounds):
        log(f"memory: {label}")
        print_row(comparison.row([label], used, "{:.1f}".format))
    print()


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
                             "memory (default 3)")
    options = parser.parse_args()
    if options.rounds < 1:
        parser.error("--rounds must be at least 1")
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
    unmatched = [
        item for item in filters
        if item not in profiled and item != "bytes-per-key" and
        not any(item in label for label in latency_labels + memory_labels)]
    if unmatched:
        parser.error(f"no workload matches: {'; '.join(unmatched)} "
                     "(separate workloads with semicolons)")

    def chosen(labels, exact):
        if not filters:
            return labels
        return [label for label in labels
                if any(item == label if exact else item in label
                       for item in filters)]

    comparison = Comparison(options.baseline, options.binary, names,
                            options.rounds)
    runs = "1 run" if options.rounds == 1 else f"{options.rounds} runs"
    print(f"Median (range) of {runs} per build. Each round "
          f"runs {comparison.base}, {comparison.head}, then "
          f"{comparison.again}; A/A compares {comparison.again} with "
          f"{comparison.base}, the noise band.\n", flush=True)
    compare_builds.raise_open_file_limit()
    ran = False
    if "instructions" in tools and chosen(profiled, exact=True):
        measure_instructions(comparison, chosen(profiled, exact=True))
        ran = True
    if "bytes-per-key" in tools and chosen(["bytes-per-key"], exact=True):
        measure_bytes_per_key(comparison)
        ran = True
    workloads = [w for w in compare_builds.LATENCY_WORKLOADS
                 if w[0] in chosen(latency_labels, exact=False)]
    if "latency" in tools and workloads:
        measure_latency(comparison, workloads, options.port)
        ran = True
    cases = [c for c in compare_builds.MEMORY_CASES
             if c[0] in chosen(memory_labels, exact=False)]
    if "memory" in tools and cases:
        measure_memory(comparison, cases, options.port, options.settle)
        ran = True
    if not ran:
        print("No selected workload belongs to these tools.\n")


if __name__ == "__main__":
    main()

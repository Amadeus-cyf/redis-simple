"""Compare the same Linux server with default placement and separate CPUs.

Run with a release binary and a new output directory. The four controls
use the benchmark's normal workload sizes, seeds and five rounds. Reverse
the order for the second pair to help expose drift within the runner.
Use --replay DIR to score the saved controls with this checkout's judge.
"""

import argparse
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile

MEASURE = Path(__file__).resolve().parents[2] / "scripts" / "measure"
sys.path.insert(0, str(MEASURE))
import judge_benchmark as judge  # noqa: E402

ROUNDS = 5
ORDER = ("default", "pinned", "pinned", "default")
WORKLOADS = {
    "pipeline 16": ("GET", "SET"),
    "collections, pipeline 16": ("LPUSH", "SADD", "HSET", "ZADD", "LRANGE_100"),
}


def separate_cpus(allowed, root=Path("/sys/devices/system/cpu")):
    """Choose CPUs on different cores as reported by the guest."""
    cores = {}
    for cpu in sorted(allowed):
        topology = root / f"cpu{cpu}" / "topology"
        key = tuple(int((topology / name).read_text())
                    for name in ("physical_package_id", "core_id"))
        if min(key) >= 0:
            cores.setdefault(key, cpu)
        if len(cores) == 2:
            return tuple(cores.values())
    raise ValueError("the runner needs two allowed CPUs on distinct known cores")


def pinned(path, binary, cpu):
    # exec preserves the server PID that compare_builds reads from /proc.
    path.write_text(f'#!/bin/sh\nexec taskset --cpu-list {cpu} '
                    f'{shlex.quote(str(binary))} "$@"\n')
    path.chmod(0o700)


def collect(binary, directory):
    if sys.platform != "linux" or not shutil.which("taskset"):
        raise ValueError("CPU placement needs Linux with taskset")
    client = shutil.which("redis-benchmark")
    if not client:
        raise ValueError("redis-benchmark is missing")
    allowed = sorted(os.sched_getaffinity(0))
    server_cpu, client_cpu = separate_cpus(allowed)
    systems = {"x86_64": "Linux x86_64", "aarch64": "Linux arm64"}
    if platform.machine() not in systems:
        raise ValueError("choose a Linux x86_64 or arm64 benchmark runner")
    machine = {"platform": systems[platform.machine()],
               "commit": os.environ.get("GITHUB_SHA"), "allowed": allowed,
               "server": server_cpu, "client": client_cpu,
               "client_version": subprocess.check_output(
                   [client, "--version"], text=True).strip()}
    directory.mkdir()
    (directory / "machine.json").write_text(json.dumps(machine, indent=2) + "\n")
    measure(binary.resolve(), Path(client).resolve(), directory,
            server_cpu, client_cpu)


def measure(binary, client, directory, server_cpu, client_cpu):
    with tempfile.TemporaryDirectory() as temp:
        server = Path(temp) / "server"
        pinned(server, binary, server_cpu)
        pinned(Path(temp) / "redis-benchmark", client, client_cpu)
        for index, mode in enumerate(ORDER, 1):
            env = os.environ.copy()
            executable = binary
            if mode == "pinned":
                executable = server
                env["PATH"] = temp + os.pathsep + env["PATH"]
            print(f"Control {index} ({mode})", file=sys.stderr, flush=True)
            subprocess.run(
                [sys.executable, MEASURE / "benchmark_rounds.py",
                 executable, executable, "--tools", "latency",
                 "--rounds", str(ROUNDS), "--workloads",
                 ";".join("=" + label for label in WORKLOADS),
                 "--json", directory / f"{index}-{mode}.json"],
                env=env, check=True, stdout=sys.stderr)


def score(data, system):
    """Require the same complete set of rows even if both modes lost one."""
    expected = {("cpu", label) for label in WORKLOADS}
    expected.update((metric, f"{label} / {command}")
                    for label, commands in WORKLOADS.items()
                    for command in commands
                    for metric in ("throughput", *judge.PERCENTILES))
    if data["incomplete"] or data["rounds"] != ROUNDS:
        raise ValueError("incomplete control")
    bands = json.loads(Path(judge.BANDS).read_text())
    tolerances = judge.load_tolerances()
    rows = []
    for row in data["rows"]:
        key = row["tool"], row["label"]
        if key not in expected:
            raise ValueError(f"duplicate or unexpected row {key}")
        expected.remove(key)
        fields = [row["runs"]]
        if row["tool"] in judge.PERCENTILES:
            fields.append(row.get("distributions", {}))
        if row["rounds"] != ROUNDS or any(
                len(field.get(name, [])) != ROUNDS or not all(field[name])
                for field in fields for name in ("base", "head", "again")):
            raise ValueError(f"missing rounds for {key}")
        result = judge.judge_row(bands, tolerances, system, row)
        if result["within"] is None:
            raise ValueError(f"no tolerance for {system} {key}")
        rows.append(result)
    if expected:
        raise ValueError(f"missing rows {sorted(expected)}")
    return rows


def report(directory):
    machine = json.loads((directory / "machine.json").read_text())
    lines = [f"### {machine['platform']} CPU placement",
             "", f"Allowed CPUs {machine['allowed']}. Pinned server on "
             f"{machine['server']}, client on {machine['client']}.",
             "", "One build throughout. Absolute changes are percentages. "
             "Unclear rows would need another measurement. Any regression "
             "here is a false alarm.", "",
             "| Order | Placement | Metric | Rows | Median A/A | Max A/A | "
             "Max change | Unclear | Regressions |",
             "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for index, mode in enumerate(ORDER, 1):
        data = json.loads((directory / f"{index}-{mode}.json").read_text())
        rows = score(data, machine["platform"])
        for tool in ("cpu", "throughput", *judge.PERCENTILES):
            group = [row for row in rows if row["tool"] == tool]
            noise = [abs(row["aa"]) for row in group]
            change = max(abs(row["change"]) for row in group)
            lines.append(
                f"| {index} | {mode} | {tool} | {len(group)} | "
                f"{statistics.median(noise):.2f} | {max(noise):.2f} | "
                f"{change:.2f} | {sum(row['unclear'] for row in group)} | "
                f"{sum(judge.is_regression(row) for row in group)} |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--binary", type=Path)
    source.add_argument("--replay", action="store_true")
    options = parser.parse_args()
    if options.binary:
        collect(options.binary, options.directory)
    print(report(options.directory))


if __name__ == "__main__":
    main()

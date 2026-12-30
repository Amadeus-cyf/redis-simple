#!/usr/bin/env python3
"""Compares pub/sub on erukv with Redis, on the rows of docs/designs/pub-sub.md.

Runs erukv_pubsub_load (benchmarks/pubsub_load.cpp) against a fresh server for
each case, first Redis and then erukv, and repeats the whole list for a few
rounds. Prints the medians and ranges as a Markdown table, and whether each
row meets the design's target: the median is at least as good as Redis', or
the ranges overlap. The paths that the design accepts below Redis have a
limit of their own, and 50 subscribers' own requests must be as fast.

Exits with 1 when a row misses its target, when a client is closed where
Redis closes none, and at once when a message is missing. Run it with nothing
else running. Three rounds of every row take five to six minutes; name some
rows to take less.

  benchmarks/compare_pubsub.py build/release/erukv
  benchmarks/compare_pubsub.py build/release/erukv --rows '1 MiB' --io-threads 4
"""

import argparse
import dataclasses
import os
import re
import resource
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time

MIB = 1 << 20


@dataclasses.dataclass(frozen=True)
class Metric:
    """A value the load program prints."""

    name: str
    unit: str
    more_is_better: bool = False
    # The worst ratio to Redis that the design accepts, by I/O threads. Where
    # there is one, ranges that overlap are not enough.
    accepted: dict = dataclasses.field(default_factory=dict)
    # Shown, but without a target.
    judged: bool = True


@dataclasses.dataclass(frozen=True)
class Row:
    name: str
    load: str
    metrics: tuple
    io_threads: tuple = (1, 4)


@dataclasses.dataclass
class Result:
    """The values of each round for a row at one count of I/O threads."""

    row: Row
    io_threads: int
    redis: list = dataclasses.field(default_factory=list)
    here: list = dataclasses.field(default_factory=list)


def rate(name, accepted=None):
    unit = name.removesuffix("_per_second") + "/s"
    return Metric(name, unit, more_is_better=True, accepted=accepted or {})


LONE = Metric("p50_us", "µs (p50)", accepted={4: 1.20})
OWN = (rate("requests_per_second", {4: 0.55}),
       Metric("cpu_us", "µs of server CPU", judged=False))
MAIN_CPU = Metric("main_cpu_us", "µs of the main thread")
ONE_MIB = f"fan size={MIB} count=40 pipeline=1"

ROWS = [
    Row("100 bytes to one idle client", "lone", (LONE,)),
    Row("The same after 2 ms of rest", "lone count=300 gap=2000", (LONE,)),
    Row("50 publishers, 400 channels with one client each", "pairs",
        (rate("messages_per_second"),)),
    Row("100 bytes to 100 clients, 64 in a pipeline", "fan",
        (rate("deliveries_per_second"),)),
    Row("3,000 bytes to 100 clients, 32 in a pipeline",
        "fan size=3000 count=6400 pipeline=32",
        (rate("deliveries_per_second"),)),
    Row("1 MiB to 100 clients, 30 in a pipeline",
        f"fan size={MIB} count=60 pipeline=30",
        (rate("deliveries_per_second"),)),
    Row("1 MiB to 100 clients, one at a time", ONE_MIB,
        (rate("deliveries_per_second"),)),
    Row("1 MiB to 100 clients, one at a time, 16 KiB a read",
        ONE_MIB + " read=16384", (rate("deliveries_per_second"),)),
    Row("100 bytes to 10,000 clients, and PINGs of another", "burst",
        (Metric("all_have_it_ms", "ms until all have it"),
         Metric("longest_ping_ms", "ms for the longest PING"))),
    Row("10 publishers that wait for their replies, 1,000 clients", "arrive",
        (rate("messages_per_second"),
         Metric("p99_ms", "ms until 99% are there"))),
    Row("Each delivery to 1,000 clients",
        "fan clients=1000 count=300 pipeline=1",
        (MAIN_CPU, Metric("cpu_us", "µs of all threads"))),
    Row("1,100 bytes to a client that stopped reading", "stalled",
        (Metric("cpu_us", "µs of server CPU", accepted={4: 1.30}),)),
    Row("Past one that stopped reading: 100 bytes to 99 others",
        "fan clients=99 stalled=1 count=256000 pipeline=640",
        (rate("deliveries_per_second"),)),
    Row("Past one that reads 1 MiB/s: 100 bytes to 99 others",
        "steady rate=1", (rate("messages_per_second", {1: 0.75, 4: 0.75}),)),
    Row("Past one that reads 15 MiB/s: 1 MiB to 99 others",
        f"steady rate=15 size={MIB} pipeline=1 milliseconds=5000",
        (rate("messages_per_second", {1: 0.45, 4: 0.45}),)),
    Row("SUBSCRIBE or UNSUBSCRIBE of a subscriber, one at a time",
        "resubscribe", OWN),
    Row("GET of a RESP3 subscriber, one at a time", "get", OWN),
    Row("SUBSCRIBE or UNSUBSCRIBE of 50 subscribers at once",
        "resubscribe clients=50 count=40000",
        (rate("requests_per_second", {4: 1.0}),)),
    Row("Past 1,000 patterns with another start", "patterns kind=0",
        (MAIN_CPU,), (1,)),
    Row("Past 1,000 patterns with the same start", "patterns kind=1",
        (MAIN_CPU,), (1,)),
    Row("Past 1,000 patterns with a leading *", "patterns kind=2",
        (MAIN_CPU,), (1,)),
    Row("One client subscribes to 200,000 names, and disconnects",
        "subscribe",
        (Metric("main_cpu_us", "µs of the main thread for a name"),
         Metric("longest_ping_ms", "ms for the longest PING meanwhile")),
        (1,)),
]


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_until_listening(server, port):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and server.poll() is None:
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return True
        except OSError:
            time.sleep(0.02)
    return False


def run_load(program, binary, io_threads, load):
    """Runs one case against a fresh server. Returns the values by name."""
    port = free_port()
    command = [binary, "--port", str(port), "--save", "", "--io-threads",
               str(io_threads)]
    if os.path.basename(binary).startswith("redis-server"):
        command += ["--maxclients", "20000"]  # Its default is 10,000.
    with tempfile.TemporaryDirectory() as directory:
        log_path = os.path.join(directory, "log")
        with open(log_path, "wb") as log:
            server = subprocess.Popen(command + ["--dir", directory],
                                      stdout=log, stderr=log)
        try:
            if not wait_until_listening(server, port):
                result = None
            else:
                result = subprocess.run(
                    [program, str(port), *load.split(), f"pid={server.pid}"],
                    capture_output=True, text=True, timeout=120, check=False)
        finally:
            server.terminate()
            try:
                status = server.wait(30)
            except subprocess.TimeoutExpired:
                server.kill()
                status = server.wait()
        if result is None or result.returncode != 0 or status != 0:
            with open(log_path, encoding="utf-8", errors="replace") as log:
                tail = "".join(log.readlines()[-10:])
            message = result.stderr if result else "it did not start listening"
            sys.exit(f"{' '.join(command)}\n{load}: {message}\n"
                     f"The server exited with {status}. Its log ends:\n{tail}")
    values = {}
    for line in result.stdout.splitlines():
        name, value = line.split()
        values[name] = float(value)
    return values


def meets_target(metric, io_threads, redis, here):
    """Whether erukv's values meet the design's target against Redis'."""
    ratio = statistics.median(here) / statistics.median(redis)
    accepted = metric.accepted.get(io_threads)
    limit = accepted or 1
    if ratio >= limit if metric.more_is_better else ratio <= limit:
        return True
    overlap = min(here) <= max(redis) and min(redis) <= max(here)
    return accepted is None and overlap


def number(value):
    """At least three digits, with separators."""
    decimals = 3 if value < 1 else max(0, 3 - len(str(int(value))))
    return f"{value:,.{decimals}f}"


def cell(values):
    return (f"{number(statistics.median(values))} "
            f"[{number(min(values))} to {number(max(values))}]")


def closed(runs):
    """The most clients that a run closed, those that read slowly included."""
    return max(int(run.get("closed", 0) + run.get("closed_slow", 0))
               for run in runs)


def report(results):
    """Prints the table. Returns the rows that miss their target."""
    print("| Case | I/O threads | | Redis | erukv | erukv / Redis | Target |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    missed = []
    for result in results:
        name = f"{result.row.name} | {result.io_threads}"
        for metric in result.row.metrics:
            if any(metric.name not in run
                   for run in result.redis + result.here):
                # The CPU time, where the system has no /proc.
                print(f"| {name} | {metric.unit} | | | | not measured |")
                continue
            redis = [run[metric.name] for run in result.redis]
            here = [run[metric.name] for run in result.here]
            target = ""
            if metric.judged:
                met = meets_target(metric, result.io_threads, redis, here)
                target = "met" if met else "**missed**"
                if not met:
                    missed.append(f"{result.row.name}, {result.io_threads} "
                                  f"I/O threads: {metric.unit}")
            ratio = statistics.median(here) / statistics.median(redis)
            print(f"| {name} | {metric.unit} | {cell(redis)} | {cell(here)} |"
                  f" {ratio:.2f} | {target} |")
        if closed(result.here) > closed(result.redis):
            missed.append(f"{result.row.name}, {result.io_threads} I/O "
                          f"threads: closed {closed(result.here)} clients "
                          f"that read, Redis {closed(result.redis)}")
    return missed


def raise_descriptor_limit():
    """10,000 clients need as many descriptors in both processes."""
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except (OSError, ValueError):
        pass  # macOS refuses "unlimited"; connecting then says what is short.


def parse_arguments():
    default_program = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "build", "release", "erukv_pubsub_load")
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binary", help="the erukv server")
    parser.add_argument("--redis", default=shutil.which("redis-server"),
                        help="the redis-server (default: the one on PATH)")
    parser.add_argument("--load", default=default_program,
                        help="erukv_pubsub_load (default: %(default)s)")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--rows", default="",
                        help="only rows whose name matches this expression")
    parser.add_argument("--io-threads", type=int, choices=(1, 4),
                        help="only this many (default: 1 and 4)")
    arguments = parser.parse_args()
    if arguments.redis is None:
        parser.error("no redis-server on PATH; name one with --redis")
    return arguments


def main():
    arguments = parse_arguments()
    raise_descriptor_limit()
    results = [
        Result(row, io_threads)
        for row in ROWS if re.search(arguments.rows, row.name)
        for io_threads in row.io_threads
        if arguments.io_threads in (None, io_threads)
    ]
    if not results:
        sys.exit("no row matches")
    for turn in range(arguments.rounds):
        print(f"round {turn + 1} of {arguments.rounds}", file=sys.stderr)
        for result in results:
            for binary, runs in ((arguments.redis, result.redis),
                                 (arguments.binary, result.here)):
                runs.append(run_load(arguments.load, binary,
                                     result.io_threads, result.row.load))
    missed = report(results)
    for row in missed:
        print(f"missed: {row}", file=sys.stderr)
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())

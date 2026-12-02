#!/usr/bin/env python3
"""Shows each function's share of a workload's instructions, from callgrind.

An idea for a performance pull request is worth an agent's time only when
the code it changes holds enough of a workload's instructions to reach the
benchmark judge's gain (2% fewer, judge_benchmark.py's INSTRUCTION_GAIN):
even removing a function whose inclusive share is 1.5% cannot. This reads
the callgrind files scripts/measure/profile_server.sh keeps in
PROFILE_OUTPUT_DIR (binary-<workload>.cg, with the .cg.load<N> files of the
servers a workload starts counted in it) and prints, per workload, the
functions with the largest self share, and for each --function, its self
and inclusive shares and whether it can reach the gate: the cut of its
inclusive cost the gate needs, which must be at most 100%.

A function's inclusive cost is its own plus that of the calls it makes,
except calls to itself; like callgrind_annotate's, it counts a cycle of
mutually recursive functions more than once. Names are matched exactly, or
as a substring when no name matches exactly; functions of the same name in
different files or objects are added together, as compare_callgrind.py
does.

Usage:
  PROFILE_OUTPUT_DIR=/tmp/profile scripts/measure/profile_server.sh \\
      -w collections build/release/redis_simple
  .claude/automation/hot_functions.py /tmp/profile \\
      --function 'Listpack::Find'
Exits 1 when --function is given and no match can reach the gate.
"""

import argparse
import collections
import glob
import json
import os
import re
import sys

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(DIRECTORY))
sys.path.insert(0, os.path.join(ROOT, "scripts", "measure"))
from judge_benchmark import INSTRUCTION_GAIN  # noqa: E402

_COMPRESSED = re.compile(r"^\((\d+)\)(?: (.*))?$")


class Profile:
    """Instruction counts per function, from one or more callgrind files."""

    def __init__(self):
        self.self_cost = collections.Counter()
        self.called_cost = collections.Counter()
        self.total = 0

    def inclusive(self, name):
        return self.self_cost[name] + self.called_cost[name]

    def read(self, path, event="Ir"):
        index = 0
        positions = 1
        functions = {}
        function = None
        callee = None
        in_call = False
        own = 0
        totals = None

        def resolve(value):
            match = _COMPRESSED.match(value)
            if not match:
                return value
            if match[2] is not None:
                functions[match[1]] = match[2]
            return functions.get(match[1], value)

        with open(path, errors="replace") as file:
            for line in file:
                line = line.rstrip("\n")
                if not line or line.startswith("#"):
                    continue
                if line[0].isdigit() or line[0] in "+-*":
                    fields = line.split()
                    costs = fields[positions:]
                    value = int(costs[index]) if len(costs) > index else 0
                    if in_call:
                        if callee != function:
                            self.called_cost[function] += value
                        in_call = False
                    elif function is not None:
                        self.self_cost[function] += value
                        own += value
                    continue
                key, separator, value = line.partition("=")
                if separator and " " not in key:
                    if key == "fn":
                        function = resolve(value)
                    elif key == "cfn":
                        callee = resolve(value)
                    elif key == "calls":
                        in_call = True
                    continue
                key, _, value = line.partition(":")
                if key == "events":
                    names = value.split()
                    index = names.index(event) if event in names else 0
                elif key == "positions":
                    positions = len(value.split())
                elif key in ("totals", "summary"):
                    fields = value.split()
                    totals = int(fields[index]) if len(fields) > index else 0
        self.total += totals if totals is not None else own


def load(paths):
    """{workload: Profile}, from files and directories of callgrind files."""
    files = collections.defaultdict(list)
    for path in paths:
        if os.path.isdir(path):
            found = sorted(glob.glob(os.path.join(path, "binary-*.cg")) +
                           glob.glob(os.path.join(path, "binary-*.cg.load*")))
        else:
            found = [path]
        for name in found:
            base = os.path.basename(name).split(".cg")[0]
            files[base.removeprefix("binary-")].append(name)
    profiles = {}
    for workload, names in sorted(files.items()):
        profile = Profile()
        for name in names:
            profile.read(name)
        profiles[workload] = profile
    return profiles


def share(cost, total):
    return round(100.0 * cost / total, 2) if total else 0.0


def report(profiles, wanted, top, gate):
    result = {"gate": gate, "reachable": False, "workloads": {}}
    for workload, profile in profiles.items():
        names = set(profile.self_cost) | set(profile.called_cost)
        hottest = sorted(names, key=lambda n: -profile.self_cost[n])[:top]
        entry = {"total": profile.total, "functions": [
            {"name": name,
             "self": share(profile.self_cost[name], profile.total),
             "inclusive": share(profile.inclusive(name), profile.total)}
            for name in hottest], "matches": []}
        for pattern in wanted:
            exact = [pattern] if pattern in names else []
            for name in exact or sorted(n for n in names if pattern in n):
                inclusive = share(profile.inclusive(name), profile.total)
                reachable = inclusive >= gate
                result["reachable"] |= reachable
                entry["matches"].append({
                    "pattern": pattern, "name": name,
                    "self": share(profile.self_cost[name], profile.total),
                    "inclusive": inclusive, "reachable": reachable,
                    "needed_cut": (round(100.0 * gate / inclusive, 1)
                                   if inclusive else None)})
        result["workloads"][workload] = entry
    return result


def print_text(result, wanted):
    for workload, entry in result["workloads"].items():
        print(f"== {workload}: {entry['total']:,} instructions")
        print(f"{'self %':>7} {'incl %':>7}  function")
        for function in entry["functions"]:
            print(f"{function['self']:7.2f} {function['inclusive']:7.2f}  "
                  f"{function['name']}")
        for match in entry["matches"]:
            if match["reachable"]:
                verdict = (f"can reach the {result['gate']}% gate with a "
                           f"{match['needed_cut']}% cut of its cost")
            else:
                verdict = (f"cannot reach the {result['gate']}% gate: at "
                           f"most {match['inclusive']}% even at no cost")
            print(f"-> {match['name']}: self {match['self']}%, inclusive "
                  f"{match['inclusive']}%: {verdict}")
        for pattern in wanted:
            if not any(m["pattern"] == pattern for m in entry["matches"]):
                print(f"-> {pattern}: not in this profile")
        print()


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("paths", nargs="+",
                        help="callgrind files, or PROFILE_OUTPUT_DIR")
    parser.add_argument("-f", "--function", action="append", default=[],
                        help="a function to check against the gate")
    parser.add_argument("-n", "--top", type=int, default=15)
    parser.add_argument("--gate", type=float, default=INSTRUCTION_GAIN,
                        help="percent of a workload's instructions")
    parser.add_argument("--json", action="store_true")
    arguments = parser.parse_args()
    profiles = load(arguments.paths)
    if not profiles:
        parser.error("no callgrind files found")
    result = report(profiles, arguments.function, arguments.top,
                    arguments.gate)
    if arguments.json:
        print(json.dumps(result, indent=1))
    else:
        print_text(result, arguments.function)
    return 0 if result["reachable"] or not arguments.function else 1


if __name__ == "__main__":
    sys.exit(main())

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
mutually recursive functions more than once. Callgrind's copies of a
function in a cycle ("name'2") count as the function. Names are matched
exactly, or as a substring when no name matches exactly; functions of the
same name in different files or objects are added together, as
compare_callgrind.py does.

Callgrind can lose track of returns (on aarch64 it does in the event loop's
poll and the clock it reads; an x86_64 profile lost them only in the
startup frames valgrind names "(below main)"): a call that never
returns gets the cost of all that runs after it, and its inclusive cost
exceeds the workload's total. Only those functions and the ones above them
in the call graph lose their inclusive shares (Profile.distrusted); every
other function keeps its own, so a cost in a callee, such as a copy that
shows up as libc's memcpy, still counts toward the function that calls it.
A function without an inclusive share reaches the gate only by its self
share, which is always right.

Usage:
  PROFILE_OUTPUT_DIR=/tmp/profile scripts/measure/profile_server.sh \\
      -w collections build/release/redis_simple
  .claude/automation/auto-research/hot_functions.py /tmp/profile \\
      --function 'Listpack::Find'
Exits 1 when --function is given and no match can reach the gate, and 2
when none can by its self share and the profiles cannot tell more.
"""

import argparse
import collections
import glob
import json
import os
import re
import sys

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(DIRECTORY, "../../.."))
sys.path.insert(0, os.path.join(ROOT, "scripts", "measure"))
from judge_benchmark import INSTRUCTION_GAIN  # noqa: E402

_COMPRESSED = re.compile(r"^\((\d+)\)(?: (.*))?$")
_RECURSION = re.compile(r"'\d+$")


class Profile:
    """Instruction counts per function, from one or more callgrind files."""

    def __init__(self):
        self.self_cost = collections.Counter()
        self.called_cost = collections.Counter()
        # callee: the functions that call it, for distrusted().
        self.callers = collections.defaultdict(set)
        self.total = 0

    def inclusive(self, name):
        return self.self_cost[name] + self.called_cost[name]

    def names(self):
        return set(self.self_cost) | set(self.called_cost)

    def distrusted(self):
        """The functions whose inclusive cost cannot be trusted: those over
        the total (callgrind lost their returns, as it does in the event
        loop's poll and the clock it reads) and every function above them
        in the call graph, whose costs include theirs. Any other function's
        inclusive cost holds, so one lost return does not hide them all."""
        lost = {name for name in self.names()
                if self.inclusive(name) > self.total}
        seen, stack = set(lost), list(lost)
        while stack:
            for caller in self.callers.get(stack.pop(), ()):
                if caller not in seen:
                    seen.add(caller)
                    stack.append(caller)
        return seen

    def trusts(self, name):
        """Whether `name`'s inclusive cost holds (distrusted())."""
        return name not in self.distrusted()

    def tracks_calls(self):
        """False when an inclusive cost exceeds the total: lost returns."""
        return all(self.inclusive(name) <= self.total
                   for name in self.names())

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
            if match:
                if match[2] is not None:
                    functions[match[1]] = match[2]
                value = functions.get(match[1], value)
            return _RECURSION.sub("", value)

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
                            self.callers[callee].add(function)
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
    result = {"gate": gate, "reachable": False, "unknown": False,
              "workloads": {}}
    for workload, profile in profiles.items():
        names = profile.names()
        tracked = profile.tracks_calls()
        distrusted = profile.distrusted()

        def shares(name):
            own = share(profile.self_cost[name], profile.total)
            return own, (share(profile.inclusive(name), profile.total)
                         if name not in distrusted else None)

        hottest = sorted(names, key=lambda n: -profile.self_cost[n])[:top]
        entry = {"total": profile.total, "calls_tracked": tracked,
                 "functions": [], "matches": []}
        for name in hottest:
            own, inclusive = shares(name)
            entry["functions"].append(
                {"name": name, "self": own, "inclusive": inclusive})
        for pattern in wanted:
            exact = [pattern] if pattern in names else []
            for name in exact or sorted(n for n in names if pattern in n):
                own, inclusive = shares(name)
                # A function's self share is a floor of its inclusive one.
                most = own if inclusive is None else inclusive
                if own >= gate or most >= gate:
                    reachable = True
                elif inclusive is None:
                    reachable = None
                else:
                    reachable = False
                result["reachable"] |= reachable is True
                result["unknown"] |= reachable is None
                entry["matches"].append({
                    "pattern": pattern, "name": name, "self": own,
                    "inclusive": inclusive, "reachable": reachable,
                    "needed_cut": (round(100.0 * gate / most, 1)
                                   if most and reachable is not None
                                   else None)})
        result["workloads"][workload] = entry
    return result


def print_text(result, wanted):
    for workload, entry in result["workloads"].items():
        print(f"== {workload}: {entry['total']:,} instructions")
        if not entry["calls_tracked"]:
            print("!! callgrind lost track of returns in this profile: the "
                  "functions whose inclusive cost exceeds the total, and "
                  "the functions that call them, show n/a and reach the "
                  "gate only by their self share")
        print(f"{'self %':>7} {'incl %':>7}  function")
        for function in entry["functions"]:
            inclusive = function["inclusive"]
            inclusive = "n/a" if inclusive is None else f"{inclusive:.2f}"
            print(f"{function['self']:7.2f} {inclusive:>7}  "
                  f"{function['name']}")
        for match in entry["matches"]:
            if match["reachable"]:
                if match["inclusive"] is None:
                    verdict = (f"can reach the {result['gate']}% gate by its "
                               f"self share, with at most a "
                               f"{match['needed_cut']}% cut of it")
                else:
                    verdict = (f"can reach the {result['gate']}% gate with "
                               f"a {match['needed_cut']}% cut of its cost")
            elif match["reachable"] is None:
                verdict = (f"unknown: its self share is below the "
                           f"{result['gate']}% gate, and its inclusive "
                           f"cost is not usable (callgrind lost a return "
                           f"in it or below it)")
            else:
                verdict = (f"cannot reach the {result['gate']}% gate: at "
                           f"most {match['inclusive']}% even at no cost")
            inclusive = ("n/a" if match["inclusive"] is None
                         else f"{match['inclusive']}%")
            print(f"-> {match['name']}: self {match['self']}%, inclusive "
                  f"{inclusive}: {verdict}")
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
    if result["reachable"] or not arguments.function:
        return 0
    return 2 if result["unknown"] else 1


if __name__ == "__main__":
    sys.exit(main())

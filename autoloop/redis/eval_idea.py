#!/usr/bin/env python3
"""Check an optimization proposal before coding, then audit choices offline.

check PROPOSAL.json [--profiles DIR] estimates whether the change can meet
its target. The profile supplies the instruction share. For other metrics
the proposal supplies the baseline and forecast in the same units. Neither
the estimate nor a later benchmark win is an independent quality judgment.

blind SNAPSHOT.json hides the agent's choice and eventual outcome from a
reviewer. See the evaluate-autoresearch skill for the audit format.
"""

import argparse
import functools
import hashlib
import json
import math
import sys
from pathlib import Path

MAX_IDEAS = 3
MAX_TEXT = 300
MAX_CALCULATION = 400
TEXT = ("target", "change", "evidence", "risk", "test", "new_evidence")
HISTORY = ("new", "retry", "unchecked")
# Only the implementation step reports proposals. Keep the public log small
# and never copy raw profiles, arbitrary report fields or transcript text.
# The schema carries recorded()'s limits, so the structured output refuses a
# report that recorded() would drop and the agent can correct it.
FIELDS = {
    **{key: {"type": "string", "maxLength": MAX_TEXT} for key in TEXT},
    "history": {"type": "string", "enum": list(HISTORY)},
    "calculation": {"type": "string", "minLength": 1,
                    "maxLength": MAX_CALCULATION},
    "forecast_pct": {"type": ["number", "null"]},
    "gate_pct": {"type": "number"},
    "selected": {"type": "boolean"},
}
SCHEMA = {
    "type": "array",
    "maxItems": MAX_IDEAS,
    "items": {"type": "object", "properties": FIELDS,
              "required": list(FIELDS), "additionalProperties": False},
}


# A rejected experiment has measured values distinct from its forecast.
REJECTION = {
    "type": ["object", "null"],
    "properties": {"target": {"type": "string", "maxLength": MAX_TEXT},
                   "baseline": {"type": "number"}, "candidate": {"type": "number"}},
    "required": ["target", "baseline", "candidate"],
    "additionalProperties": False,
}


def number(x):
    try:
        return type(x) in (float, int) and math.isfinite(x)
    except OverflowError:
        return False


def clean(text, limit=MAX_TEXT):
    if not isinstance(text, str):
        raise ValueError("expected a string")
    if limit is not None and len(text) > limit:
        raise ValueError(f"use strings of at most {limit} characters")
    return " ".join(text.split())


def proposal(item):
    if not isinstance(item, dict) or item.get("history") not in HISTORY:
        raise ValueError("history must be new, retry or unchecked")
    card = {k: clean(item.get(k, "")) for k in TEXT}
    card["history"] = item["history"]
    return card


def screen(card):
    """Recompute from recorded inputs, including the gate in effect then."""
    if card["history"] == "retry" and not card["new_evidence"]:
        return "skip", "already tried without new evidence"
    if card["history"] == "unchecked":
        return "investigate", "check previous attempts"
    for key in ("change", "evidence", "risk", "test"):
        if not card[key]:
            return "investigate", "missing " + key
    if card["forecast_pct"] is None:
        return "investigate", "insufficient measurement evidence"
    if card["forecast_pct"] < card["gate_pct"]:
        return "skip", "forecast below target"
    return "try", "forecast reaches target"


@functools.lru_cache(maxsize=1)
def judge():
    # coordinator.py also runs in a sparse checkout without the benchmark.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/measure"))
    import judge_benchmark
    return judge_benchmark


def estimate(item, profiles):
    """A positive forecast represents an improvement in the target metric."""
    benchmark = judge()
    card = proposal(item)
    tool, label = benchmark.parse_target(card["target"])
    gain = None
    calculation = "No usable baseline"
    if tool == "instructions":
        # Never use a match from another workload or a substring of a symbol.
        # The name only selects a profile entry and is not recorded, so it
        # has no length limit: templated names run past 1,000 characters.
        profile = profiles.get(label)
        name = clean(item.get("function", ""), limit=None)
        cut = item.get("cut_pct")
        if not number(cut) or not 0 <= cut <= 100:
            raise ValueError("cut_pct must be between 0 and 100")
        basis = item.get("basis", "self")
        if basis not in ("self", "inclusive"):
            raise ValueError("basis must be self or inclusive")
        if (profile and profile.total > 0 and name in profile.names() and
                (basis == "self" or profile.trusts(name))):
            cost = profile.self_cost[name] if basis == "self" else profile.inclusive(name)
            gain = cost * cut / profile.total
            # Numbers first, so truncating a long name keeps them.
            calculation = f"{cost}/{profile.total} × {cut}% ({basis}): {name}"
    else:
        before, after = item.get("baseline"), item.get("forecast")
        if before is not None or after is not None:
            if not (number(before) and before > 0 and number(after) and after >= 0):
                raise ValueError("expected positive baseline and nonnegative forecast")
            sign = 1 if tool in benchmark.HIGHER_IS_BETTER else -1
            gain = sign * (after - before) * 100 / before
            calculation = f"{before} to {after}"
    if gain is not None and not number(gain):
        raise ValueError("invalid gain")
    return dict(card, forecast_pct=gain, gate_pct=benchmark.TARGETS[tool][0],
                calculation=calculation[:MAX_CALCULATION])


def recorded(items, *, capture=False):
    """Keep the whole comparison or discard it if any choice is ambiguous."""
    if not isinstance(items, list) or not 0 < len(items) <= MAX_IDEAS:
        return []
    cards = []
    try:
        for item in items:
            card = proposal(item)
            gain = item["forecast_pct"]
            gate = item["gate_pct"]
            chosen = item["selected"]
            calculation = item["calculation"]
            if (not card["target"] or type(chosen) is not bool or
                    not isinstance(calculation, str) or
                    not 0 < len(calculation) <= MAX_CALCULATION or
                    not number(gate) or gate <= 0 or
                    (gain is not None and not number(gain))):
                return []
            if capture:
                benchmark = judge()
                tool, _ = benchmark.parse_target(card["target"])
                gate = benchmark.TARGETS[tool][0]
            # Keep the calculation on one line like the other public fields.
            card.update(forecast_pct=gain, gate_pct=gate,
                        calculation=" ".join(calculation.split()))
            if not card["calculation"]:
                return []
            if any(old == card for old in cards):
                return []
            cards.append(card)
    except (ValueError, KeyError):
        return []
    if sum(item["selected"] for item in items) > 1:
        return []
    return [dict(c, selected=i["selected"]) for c, i in zip(cards, items)]


def measured_rejection(ideas, measurement):
    """Check the selected idea and recompute its local miss using the judge.
    These values are agent-reported. Only a PR benchmark can prove a gain."""
    if not isinstance(measurement, dict) or set(measurement) != set(REJECTION["required"]):
        return None
    before, after = measurement["baseline"], measurement["candidate"]
    if not all(number(x) and x > 0 for x in (before, after)):
        return None
    cards = recorded(ideas, capture=True)
    chosen = next((card for card in cards if card["selected"]), None)
    if (not chosen or chosen["target"] != measurement["target"]
            or screen(chosen)[0] != "try"):
        return None
    benchmark = judge()
    tool, _ = benchmark.parse_target(chosen["target"])
    sign = 1 if tool in benchmark.HIGHER_IS_BETTER else -1
    gain = sign * (after - before) / before * 100
    gate = chosen["gate_pct"]
    if not number(gain) or gain >= gate or math.isclose(gain, gate, rel_tol=1e-12):
        return None
    return dict(measurement, gain_pct=gain, gate_pct=gate)


def candidates(activity):
    """A label belongs to one proposal on one base and run attempt."""
    result = {}
    for row in activity:
        for card in recorded(row.get("ideas")):
            blind = {k: v for k, v in card.items() if k != "selected"}
            identity = [row["run"], row["attempt"], row["main"], blind]
            raw = json.dumps(identity, sort_keys=True).encode()
            digest = hashlib.sha256(raw).hexdigest()
            if digest in result:
                raise ValueError("duplicate idea in the same run")
            result[digest] = dict(card, base=row["main"])
    return result


def blind_sheet(activity):
    return {key: {k: v for k, v in card.items() if k != "selected"}
            for key, card in sorted(candidates(activity).items())}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check")
    check.add_argument("file", type=Path)
    check.add_argument("--profiles", type=Path)
    commands.add_parser("blind").add_argument("file", type=Path)
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.file.read_text(encoding="utf-8"))
        if args.command == "blind":
            print(json.dumps(blind_sheet(data["activity"]), indent=2))
        else:
            import hot_functions
            profiles = hot_functions.load([str(args.profiles)]) if args.profiles else {}
            card = estimate(data, profiles)
            decision, reason = screen(card)
            print(json.dumps({"decision": decision, "reason": reason, "idea": card},
                             indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    sys.exit(main())

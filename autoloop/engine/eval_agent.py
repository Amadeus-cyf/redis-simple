#!/usr/bin/env python3
"""Evaluate auto-research submissions, reviews and resource use, read-only.

Published experiments are auto/ PRs with Benchmark-Targets, excluding CI
repairs. The denominator includes open and inconclusive experiments. A gain
needs a complete passing artifact for the declared targets and successful
CI on that head. Merging alone says nothing about a speedup.

An optional independent audit supplies ground truth that CI and the agents'
own reviews cannot provide. See autoloop/README.md. A snapshot
stores observations alone so the same evidence can be scored again offline.
"""

import argparse
import collections
import json
import math
import sys
from pathlib import Path

import agent_evidence as evidence
import coordinator
from project import eval_idea
from gh_rest import Rest, RestError


def valid_count(value):
    return type(value) is int and value >= 0


def assess(pulls, audit):
    """Bind assessments to immutable PR heads and check finding counts."""
    by_pr = {p["pr"]: p for p in pulls}
    if len(by_pr) != len(pulls):
        raise ValueError("duplicate pull request in snapshot")
    if not isinstance(audit, list):
        raise ValueError("expected an array of independent assessments")
    seen = set()
    scores = collections.defaultdict(list)
    for item in audit:
        if set(item) - {"pr", "head", "worthwhile", "correct", "review"}:
            raise ValueError("unknown audit field")
        number = item["pr"]
        row = by_pr.get(number)
        if (not row or item["head"] != row["head"] or number in seen or
                not valid_count(number)):
            raise ValueError(f"unknown, stale or duplicate audit for #{number}")
        seen.add(number)
        for field, eligible in (("worthwhile", row["experiment"]),
                                ("correct", row["auto"])):
            if field in item:
                if not eligible or type(item[field]) is not bool:
                    raise ValueError(f"invalid {field} for #{number}")
                scores[field].append(item[field])
        if "review" in item:
            review = item["review"]
            if set(review) != {"valid", "invalid", "missed"}:
                raise ValueError(f"incomplete review audit for #{number}")
            valid, invalid, missed = (review[k] for k in
                                      ("valid", "invalid", "missed"))
            if (not row["reviews"] or
                    not all(map(valid_count, (valid, invalid, missed))) or
                    valid + invalid != row["findings"]):
                raise ValueError(f"review counts do not match #{number}")
            scores["review"].append((valid, invalid, missed))
    return scores


def fraction(numerator, denominator):
    return f"{numerator}/{denominator}" if denominator else "n/a"


def rate(numerator, denominator):
    if not denominator:
        return "n/a"
    return f"{numerator}/{denominator} ({numerator / denominator:.1%})"


def costs(pulls, activity, rates):
    """Runner time is the sum of jobs, even when they ran in parallel.
    Rates are the caller's USD per elapsed minute, without billing rounding."""
    if not isinstance(rates, dict):
        raise ValueError("expected a map of runner rates")
    seconds = collections.Counter()
    for p in pulls:
        seconds.update(p["jobs"]["seconds"])
    seconds = +seconds
    complete = sum(not p["jobs"]["partial"] for p in pulls)
    minutes = sum(seconds.values()) / 60
    cost = "n/a"
    if any(type(r) not in (int, float) or not math.isfinite(r) or r < 0
           for r in rates.values()):
        raise ValueError("runner rates must be nonnegative numbers")
    if seconds and complete == len(pulls) and seconds.keys() <= rates.keys():
        cost = f"${sum(s * rates[k] for k, s in seconds.items()) / 60:.2f}"
    elapsed = (f"{minutes:,.1f} runner minutes" if seconds
               else "no recorded runner time")
    lines = ["## Resources", "",
             f"CI and benchmark jobs showed **{elapsed}** "
             f"on selected auto/ heads. {complete}/{len(pulls)} PRs have "
             "complete job data.", "",
             f"Estimated runner cost at supplied rates is **{cost}**.", ""]
    for label, total in sorted(seconds.items()):
        lines.append(f"- `{label}` {total / 60:,.1f} min")
    usage = [r["usage"] for r in activity if r["usage"] is not None]
    spend = [u["total_cost_usd"] for u in usage if "total_cost_usd" in u]
    lines += ["", "### Recent live agent runs on main", "",
              "Each parallel agent counts separately. This window includes "
              "work that opened no PR. Token totals cover only readable "
              "transcripts. Retried slots have unknown usage and start status "
              "because artifact names omit the attempt number.", "",
              f"{len(usage)}/{len(activity)} slots have usage data.", "",
              "| Tokens | Count |", "| --- | ---: |"]
    if usage:
        for field in evidence.TOKENS:
            lines.append(f"| {field.replace('_', ' ').capitalize()} | "
                         f"{sum(u[field] for u in usage):,} |")
    else:
        lines.append("| All | n/a |")
    lines.append("")
    if spend:
        lines.append(f"- The model reported an estimated ${sum(spend):,.2f} "
                     f"across {len(spend)} slots. Billing may differ.")
    fallback = sum(r.get("provider") == "codex" for r in activity)
    if fallback:
        lines.append(f"- {fallback} Codex fallback attempts. Check OpenAI API "
                     "billing separately. The token totals exclude Codex.")
        lines += ["", "| Provider | Completed steps | Selected ideas | PRs opened |",
                  "| --- | ---: | ---: | ---: |"]
        for provider in ("claude", "codex"):
            rows = [r for r in activity if r.get("provider", "claude") == provider]
            if rows:
                successes = sum(r["outcome"] in coordinator.COMPLETED for r in rows)
                selected = sum(any(c["selected"] for c in r.get("ideas", []))
                               for r in rows)
                opened = sum(bool(r.get("opened")) for r in rows)
                lines.append(f"| {provider} | {successes}/{len(rows)} | "
                             f"{selected} | {opened} |")
    if any(r.get("agent") for r in activity):
        lines += ["", "| Agent | Completed steps |", "| --- | ---: |"]
        for agent in ("auto-research", "auto-design", "auto-improve",
                      "auto-review", "auto-design-review", "auto-fix",
                      "auto-implement"):
            rows = [r for r in activity if r.get("agent") == agent]
            if rows:
                successes = sum(r["outcome"] in coordinator.COMPLETED for r in rows)
                label = "auto-implement (legacy)" if agent == "auto-implement" else agent
                lines.append(f"| {label} | {successes}/{len(rows)} |")
    if any(r.get("loop") for r in activity):
        lines += ["", "| Loop | Completed steps |", "| --- | ---: |"]
        for loop in ("research", "review", "unclassified"):
            rows = [r for r in activity if r.get("loop", "unclassified") == loop]
            if rows:
                successes = sum(r["outcome"] in coordinator.COMPLETED for r in rows)
                lines.append(f"| {loop} | {successes}/{len(rows)} |")
    if activity:
        outcomes = collections.Counter(r["outcome"] for r in activity)
        if outcomes["rejected"]:
            lines.append("Completed steps include rejections: measured "
                         "experiments, or weekly improvements that found "
                         "nothing to change. They opened no PR and earned "
                         "no gain.")
        # A run without a transcript stopped before the model started.
        # Snapshots saved before this field existed leave it out.
        stopped = collections.Counter(r["outcome"] for r in activity
                                      if r.get("started") is False)
        lines += ["", "### Coordinator outcomes", "",
                  "These counts describe agent slots. A permissions error "
                  "can stop a run before the model starts. The log does "
                  "not assign fault; a run with no transcript shows where "
                  "the model never started.", "",
                  "| Outcome | Slots | No transcript |",
                  "| --- | ---: | ---: |"]
        for outcome, n in sorted(outcomes.items()):
            lines.append(f"| {outcome} | {n} | {stopped[outcome]} |")
    return lines


def idea_quality(activity, audit):
    """Keep proposal screening, selection and independent labels separate."""
    rows = [r for r in activity if "ideas" in r]
    cards = eval_idea.candidates(rows)
    if not isinstance(audit, dict):
        raise ValueError("expected an idea audit keyed by proposal ID")
    for key, label in audit.items():
        if (key not in cards or not isinstance(label, dict) or
                type(label.get("worthwhile")) is not bool or
                not isinstance(label.get("reason"), str) or not label["reason"].strip()):
            raise ValueError("unknown, stale or incomplete idea audit")
    if not rows:
        return []
    chosen = {key for key, card in cards.items() if card["selected"]}
    decisions = {key: eval_idea.screen(card)[0] for key, card in cards.items()}
    ready = {key for key, decision in decisions.items() if decision == "try"}
    counts = collections.Counter(decisions.values())
    worthwhile = {key for key, label in audit.items() if label["worthwhile"]}
    judged = set(audit)
    kept = len(chosen & worthwhile)
    return [
        "## Optimization ideas from recent implementation runs", "",
        "These are agent-reported proposals, including those that never "
        "became PRs. The screen checks for missing evidence and compares "
        "the forecast with the target. "
        "Only an independent audit judges whether an idea was worth trying.", "",
        "| Measure | Result |", "| --- | ---: |",
        f"| Implementation runs with proposals | "
        f"{fraction(sum(bool(r['ideas']) for r in rows), len(rows))} |",
        f"| Try / investigate / skip | "
        f"{counts['try']} / {counts['investigate']} / {counts['skip']} |",
        f"| Proposals selected for implementation | {fraction(len(chosen), len(cards))} |",
        f"| Selected proposals meeting the screen | "
        f"{fraction(len(chosen & ready), len(chosen))} |",
        f"| Independently assessed proposals | {fraction(len(judged), len(cards))} |",
        f"| Selected proposals judged worthwhile | {rate(kept, len(chosen & judged))} |",
        f"| Unselected proposals judged worthwhile | "
        f"{rate(len(worthwhile - chosen), len(judged - chosen))} |", ""]


def forecasts(activity, pulls):
    """Each chosen idea's forecast beside its PR's measured gain on the
    forecast's target: a positive gain is an improvement, as in eval_idea.
    The measurement comes only from a trusted verdict on the PR the run
    opened, and only for a target the PR declared."""
    by_pr = {p["pr"]: p for p in pulls}
    lines, errors, reached = [], [], []
    for run in activity:
        chosen = [c for c in run.get("ideas") or [] if c["selected"]]
        if not chosen:
            continue
        card = chosen[0]
        target, forecast = card["target"], card["forecast_pct"]
        number = run.get("opened")
        pull = by_pr.get(number)
        measured = "—"
        if number is None:
            result = "no PR opened"
        elif not pull or not pull.get("experiment"):
            result = f"#{number} is not a published experiment"
        elif target not in pull.get("targets", []):
            result = f"#{number} did not declare {target}"
        elif target not in pull.get("measured", {}):
            result = f"no trusted verdict yet ({pull.get('verdict', 'none')})"
        else:
            tool, _ = eval_idea.judge().parse_target(target)
            sign = 1 if tool in eval_idea.judge().HIGHER_IS_BETTER else -1
            gains = {platform: sign * change for platform, change in
                     sorted(pull["measured"][target].items())}
            measured = ", ".join(f"{platform} {gain:+.2f}%"
                                 for platform, gain in gains.items())
            result = pull["verdict"]
            mean = sum(gains.values()) / len(gains)
            if forecast is not None:
                errors.append(forecast - mean)
                if forecast >= card["gate_pct"]:
                    reached.append(all(g >= card["gate_pct"]
                                       for g in gains.values()))
        shown = "none" if forecast is None else f"{forecast:+.2f}%"
        pr = "—" if number is None else f"#{number}"
        provider = " (Codex)" if run.get("provider") == "codex" else ""
        lines.append(f"| {run['run']}{provider} | {pr} | `{target}` | {shown} | "
                     f"{measured} | {result} |")
    if not lines:
        return []
    error = (f"{sum(abs(e) for e in errors) / len(errors):.2f} points, "
             f"{sum(errors) / len(errors):+.2f} on average (positive: the "
             "forecast was higher)" if errors else "n/a")
    return [
        "## Forecasts against measurements", "",
        "Each implementation run's chosen idea, its forecast from "
        "`eval_idea.py check`, and the gain its PR's benchmark measured on "
        "that target, as the mean of the measured platforms.", "",
        "| Measure | Result |", "| --- | ---: |",
        f"| Chosen ideas with a measured gain | "
        f"{fraction(len(errors), len(lines))} |",
        f"| Forecast error | {error} |",
        f"| Forecasts reaching the target that met it on every platform | "
        f"{rate(sum(reached), len(reached))} |", "",
        "| Run | PR | Target | Forecast | Measured gain | Result |",
        "| --- | --- | --- | ---: | --- | --- |", *lines, ""]


def report(data, audit=None, rates=None, idea_audit=None):
    pulls = data["pulls"]
    scores = assess(pulls, [] if audit is None else audit)
    auto = [p for p in pulls if p["auto"]]
    experiments = [p for p in auto if p["experiment"]]
    decided = [p for p in experiments if p["verdict"] in
               ("pass", "regression", "no-gain")]
    met = [p for p in decided if p["verdict"] == "pass"]
    gains = [p for p in met if p["ci"] == "success"]
    ci = [p for p in auto if p["ci"] in ("success", "failure")]
    reviewed = [p for p in pulls if p["reviews"]]
    findings = sum(p["findings"] for p in reviewed)
    verified = sum(p["verified"] for p in reviewed)
    audits = scores["review"]
    valid = sum(v for v, _, _ in audits)
    invalid = sum(i for _, i, _ in audits)
    missed = sum(m for _, _, m in audits)
    good, correct = scores["worthwhile"], scores["correct"]
    caveat = (" Only one published experiment is available. This sample "
              "cannot establish a success rate for future work."
              if len(experiments) == 1 else "")
    lines = [
        "# Auto-research evaluation", "", f"Snapshot {data['as_of']}", "",
        "| Measure | Result |", "| --- | ---: |",
        "| Published experiments with a decisive benchmark | "
        f"{fraction(len(decided), len(experiments))} |",
        "| Decisive benchmarks meeting all targets | "
        f"{fraction(len(met), len(decided))} |",
        "| Successful optimizations per published experiment | "
        f"{fraction(len(gains), len(experiments))} |",
        "| Merged successful optimizations | "
        f"{sum(p['state'] == 'merged' for p in gains)} |",
        "| CI evidence available for auto/ submissions | "
        f"{rate(len(ci), len(auto))} |",
        "| Auto/ PRs with passing CI among passes and failures | "
        f"{rate(sum(p['ci'] == 'success' for p in ci), len(ci))} |",
        "| Verified fixes per must-fix or should-fix point | "
        f"{rate(verified, findings)} |", "",
        "Success needs a full benchmark pass on the declared targets and "
        "green CI on the same head. Open and inconclusive experiments stay "
        "in the denominator. Unpublished ideas are outside this sample."
        + caveat, "",
        "## Independent audit", "",
        "| Measure | Result | Coverage |", "| --- | ---: | ---: |",
        f"| Ideas judged worthwhile | {rate(sum(good), len(good))} | "
        f"{len(good)}/{len(experiments)} experiments |",
        f"| Correct implementations | {rate(sum(correct), len(correct))} | "
        f"{len(correct)}/{len(auto)} submissions |",
        f"| Review precision | {rate(valid, valid + invalid)} | "
        f"{len(audits)}/{len(reviewed)} reviewed PRs |",
        f"| Review recall | {rate(valid, valid + missed)} | "
        f"{len(audits)}/{len(reviewed)} reviewed PRs |", "",
        "n/a means there is no denominator. CI and tagged verification "
        "provide evidence for the first table only.", "",
        *idea_quality(data["activity"], {} if idea_audit is None else idea_audit),
        *forecasts(data["activity"], pulls),
        "## Pull requests", "",
        "| PR | Head | Scope | State | CI | Benchmark | Verified / findings |",
        "| --- | --- | --- | --- | --- | --- | ---: |"]
    repo = f"https://github.com/{evidence.REPOSITORY}"
    for p in pulls:
        scope = ("experiment" if p["experiment"] else
                 "other auto/" if p["auto"] else
                 "labeled, review only" if p.get("labeled") else "review only")
        review = (f"{p['verified']}/{p['findings']}" if p["findings"]
                  else "No findings" if p["reviews"] else "—")
        verdict = p.get("verdict", "—")
        if p.get("benchmark_run"):
            verdict = f"[{verdict}]({repo}/actions/runs/{p['benchmark_run']})"
        lines.append(f"| [#{p['pr']}]({repo}/pull/{p['pr']}) | "
                     f"`{p['head'][:10]}` | {scope} | {p['state']} | "
                     f"{p.get('ci', '—')} | {verdict} | {review} |")
    lines.append("")
    lines.extend(costs(auto, data["activity"], {} if rates is None else rates))
    return "\n".join(lines) + "\n"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--snapshot", type=Path,
                       help="replay a saved JSON file offline")
    group.add_argument("--pr", type=int, action="append",
                       help="PR number, repeatable")
    group.add_argument("--limit", type=int, help="latest auto/ PRs (default 10), with the "
                       "auto-loop PRs the loop reviewed since")
    parser.add_argument("--runs", type=int, default=20,
                        help="live agent slots, 0 skips")
    parser.add_argument("--save", type=Path, help="save the observations as JSON")
    parser.add_argument("--audit", type=Path, help="independent audit JSON")
    parser.add_argument("--idea-audit", type=Path, help="blind proposal labels by ID")
    parser.add_argument("--rates", type=Path, help="runner USD/minute JSON")
    args = parser.parse_args(argv)
    if (args.runs < 0 or args.limit is not None and args.limit < 1 or
            any(n <= 0 for n in args.pr or [])):
        parser.error("expected positive PR numbers and limit, and nonnegative runs")
    try:
        data = (read(args.snapshot) if args.snapshot else
                evidence.collect(Rest(), args.pr, args.limit or 10, args.runs))
        text = report(data, read(args.audit) if args.audit else [],
                      read(args.rates) if args.rates else {},
                      read(args.idea_audit) if args.idea_audit else {})
        if args.save:
            args.save.write_text(json.dumps(data, indent=2) + "\n",
                                 encoding="utf-8")
        print(text, end="")
    except (RestError, OSError, ValueError, KeyError, TypeError) as error:
        print(f"Evaluation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

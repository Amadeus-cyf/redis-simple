"""Read-only observations for eval_agent.py. Never persist transcript content.

One observation per selected pull request, at its current head. Jobs are
restricted to PR runs on that head and the benchmark dispatch cited by its
current verdict. Agent usage has a separate window: the coordinator includes
work that opened no PR and the old cloud routine has no coordinator log.
"""

import base64
import collections
import datetime
import io
import json
import math
import re
import zipfile

import loop_paths

loop_paths.include(loop_paths.RESEARCH, loop_paths.REVIEW, loop_paths.PROJECT)
import ci_failures
import coordinator
from project import eval_idea
import review_step
import review_loop
from gh_rest import RestError

REPOSITORY = review_step.REPOSITORY
BASE = f"repos/{REPOSITORY}"
TOKENS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
          "cache_read_input_tokens")
# What reading a transcript can raise.
UNREADABLE = (RestError, zipfile.BadZipFile, KeyError, ValueError, OSError)


def recent(rest, limit):
    """The newest `limit` auto/ submissions, including closed PRs and CI
    repairs, and the PRs labeled auto-loop created since the oldest of
    them. auto-loop.yml labels nearly every same-repo PR, so collect()
    keeps a labeled one only once the review loop has reviewed it."""
    numbers = []
    submissions = 0
    page = 1
    while True:
        pulls = rest.get(f"{BASE}/pulls?state=all&sort=created&direction=desc"
                         f"&per_page=100&page={page}")
        for pull in pulls:
            if not ci_failures.driven(pull, REPOSITORY):
                continue
            numbers.append(pull["number"])
            if pull["head"]["ref"].startswith(review_step.BRANCH_PREFIX):
                submissions += 1
                if submissions == limit:
                    return numbers
        if len(pulls) < 100:
            return numbers
        page += 1


def review(data, now):
    """Count points once with review_loop's labels and latest checks."""
    loop = review_loop.Loop(data, REPOSITORY, now)
    checks = {}
    points = []
    for event in loop.events:
        checks.update(event["checked"])
        points.extend(p["label"] for p in event["points"]
                      if p["severity"] in ("must-fix", "should-fix"))
    checks.update(loop.pending)
    return {"reviews": len(loop.events), "findings": len(points),
            "verified": sum(checks.get(p) == "verified" for p in points)}


def head_runs(rest, pull):
    """Avoid attributing a push on main or a different PR with the same SHA."""
    head = pull["head"]
    runs = rest.get_all(f"{BASE}/actions/runs?head_sha={head['sha']}",
                        key="workflow_runs")

    def matches(run):
        prs = run.get("pull_requests") or []
        repo = run.get("head_repository") or {}
        return (run.get("event") == "pull_request" and
                run.get("head_sha") == head["sha"] and
                run.get("head_branch") == head["ref"] and
                repo.get("full_name") == REPOSITORY and
                (not prs or any(p["number"] == pull["number"] for p in prs)))

    return [run for run in runs if matches(run)]


def measurement(rest, data, runs, targets, dispatches):
    """Trust a complete, matching artifact only. An old pass cannot settle
    a newer pending run or a target changed by editing the PR body."""
    status, run, _ = measure(rest, data, runs, targets, dispatches)
    return status, run


def measured_targets(state):
    """{target: {platform: percent change}} from a verdict artifact. Not
    what the benchmark's other machines left undecided: that change is only
    the first machine's."""
    result = {}
    for target in state.get("targets") or []:
        platforms = {name: entry.get("change") for name, entry in
                     (target.get("platforms") or {}).items()
                     if isinstance(entry.get("change"), (int, float)) and
                     not entry.get("undecided")}
        if isinstance(target.get("target"), str) and platforms:
            result[target["target"]] = platforms
    return result


def measure(rest, data, runs, targets, dispatches):
    """measurement(), and the target changes a trusted verdict measured."""
    pull = data["pull"]
    number = pull["number"]
    comment = review_step.benchmark_comment(data["issue_comments"])
    if (comment and comment["head"] and
            not pull["head"]["sha"].startswith(comment["head"])):
        return "missing", None, {}
    state = review_step.benchmark_state(
        rest, REPOSITORY, number, pull["head"]["sha"], runs, dispatches,
        data["issue_comments"])
    status = state["status"]
    if status in ("pass", "no-gain", "regression"):
        if (state.get("source") != "artifact" or
                review_step.judged_targets(state) != targets or
                state.get("missing")):
            status = "unverified"
        elif status == "pass" and (
                state.get("regressions") or state.get("unclear") or
                not all(t.get("met") is True for t in state["targets"])):
            status = "unverified"
        elif status == "no-gain" and review_step.linux_only(
                rest, REPOSITORY, state["run"]):
            status = "partial"
    measured = (measured_targets(state) if status in
                ("pass", "no-gain", "regression", "partial") else {})
    return status, state.get("run"), measured


def job_runs(rest, data, runs, dispatches, benchmark_run):
    """Count the benchmark cited for this head even on a CI repair. A run
    dispatched from main has main's SHA, so head_runs cannot find it."""
    ids = {r["id"] for r in runs if r["path"] in (
        review_step.CI_WORKFLOW, review_step.BENCHMARK_WORKFLOW)}
    if benchmark_run:
        ids.add(benchmark_run)
    pull = data["pull"]
    comment = review_step.benchmark_comment(data["issue_comments"])
    if (not comment or not comment["run"] or comment["run"] in ids or
            not comment["head"] or
            not pull["head"]["sha"].startswith(comment["head"])):
        return ids
    run_id = comment["run"]
    number = pull["number"]
    # The workflow-specific list covers only the latest 100 dispatches.
    run = next((r for r in dispatches if r["id"] == run_id), None)
    if run is None:
        matches = review_step.dispatched_for(rest, REPOSITORY, number, run_id)
    else:
        matches = review_step.dispatched_from_main_for(run, number)
    if matches:
        ids.add(run_id)
    return ids


def job_time(rest, run_ids):
    """Sum elapsed job seconds per runner label over all attempts, excluding
    queueing and skipped jobs. A missing duration makes coverage partial."""
    seconds = collections.Counter()
    incomplete = 0
    for run in sorted(run_ids):
        try:
            jobs = rest.get_all(f"{BASE}/actions/runs/{run}/jobs?filter=all",
                                key="jobs")
        except RestError:
            incomplete += 1
            continue
        incomplete += int(not jobs)
        for job in jobs:
            if job.get("conclusion") == "skipped":
                continue
            if not job.get("started_at") or not job.get("completed_at"):
                incomplete += 1
                continue
            duration = (review_step.parse_time(job["completed_at"]) -
                        review_step.parse_time(job["started_at"])).total_seconds()
            if duration < 0:
                incomplete += 1
                continue
            label = ",".join(sorted(job.get("labels") or [])) or "unknown"
            seconds[label] += int(duration)
    return {"seconds": dict(+seconds),
            "partial": bool(incomplete or not run_ids or not seconds)}


def observe(rest, number, now, dispatches):
    data = review_loop.gather(rest, REPOSITORY, number)
    pull = data["pull"]
    if (pull["head"].get("repo") or {}).get("full_name") != REPOSITORY:
        raise ValueError(f"#{number} is not from this repository")
    branch = pull["head"]["ref"]
    auto = branch.startswith(review_step.BRANCH_PREFIX)
    found = re.findall(r"^Benchmark-Targets:[ \t]*(.*)$", pull.get("body") or "",
                       re.MULTILINE)
    targets = [t for line in found for t in review_step.claimed_targets(line)]
    experiment = auto and not ci_failures.is_fix(branch) and bool(targets)
    # A labeled PR's author is not the agent: it counts for review only.
    labeled = not auto and ci_failures.opted_in(pull)
    row = {"pr": number, "head": pull["head"]["sha"], "auto": auto,
           "labeled": labeled,
           "state": "merged" if pull.get("merged_at") else pull["state"],
           "experiment": experiment, **review(data, now)}
    if not auto:
        return row
    runs = head_runs(rest, pull)
    ci = max((run for run in runs if run["path"] == review_step.CI_WORKFLOW),
             key=lambda r: (r["created_at"], r["id"]), default=None)
    row["ci"] = (ci["conclusion"] if ci and ci["status"] == "completed"
                 else "pending" if ci else "missing")
    if experiment:
        status, run, measured = measure(rest, data, runs, targets,
                                        dispatches)
        if len(found) != 1 or len(set(targets)) != len(targets):
            status, measured = "unverified", {}
        row.update(targets=targets, verdict=status, benchmark_run=run)
        if measured:
            row["measured"] = measured
    ids = job_runs(rest, data, runs, dispatches, row.get("benchmark_run"))
    row["jobs"] = job_time(rest, ids)
    return row


def usage(archive):
    """Read just the final result's cumulative counters. Never sum message
    events, print prompts, or extract files to the filesystem."""
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        file = zf.getinfo("claude-execution-output.json")
        if file.file_size > 32 * 1024 * 1024:
            return None
        events = json.loads(zf.read(file))
    if not isinstance(events, list) or not events:
        return None
    result = events[-1]
    if not isinstance(result, dict) or result.get("type") != "result":
        return None
    counts = result.get("usage")
    if not isinstance(counts, dict) or not all(
            type(counts.get(k)) is int and counts[k] >= 0 for k in TOKENS):
        return None
    numbers = {k: counts[k] for k in TOKENS}
    cost = result.get("total_cost_usd")
    if type(cost) in (float, int) and math.isfinite(cost) and cost >= 0:
        numbers["total_cost_usd"] = cost
    return numbers


def transcript_name(slot):
    """The two upload steps use distinct artifact names, even if one fails."""
    return "transcript" if slot == 1 else f"transcript-{slot}"


def agent_usage(rest, run, slot=1):
    """A transcript belongs to a run and slot."""
    try:
        artifacts = rest.get_all(f"{BASE}/actions/runs/{run}/artifacts",
                                 key="artifacts")
        return transcript_usage(rest, [
            a for a in artifacts if a["name"] == transcript_name(slot)])
    except UNREADABLE:
        return None


def transcript_usage(rest, files):
    """The usage in a slot's transcript, from the artifacts with its name in
    its run. Skip ambiguous attempts."""
    if len(files) != 1 or files[0].get("expired"):
        return None
    artifact = files[0]
    if artifact.get("size_in_bytes", 0) > 32 * 1024 * 1024:
        return None
    return usage(rest.download(
        f"{BASE}/actions/artifacts/{artifact['id']}/zip"))


def started(rest, run, slot=1):
    """Whether Claude started in the slot. The agent job uploads a
    transcript whenever Claude wrote one, so a slot without a transcript
    stopped before Claude ran: the action refused it (a bot's run, a
    workflow that differs from main's) or its setup failed. An expired
    transcript still counts. None when the artifacts cannot be read."""
    try:
        artifacts = rest.get_all(f"{BASE}/actions/runs/{run}/artifacts",
                                 key="artifacts")
    except RestError:
        return None
    return any(a.get("name") == transcript_name(slot) for a in artifacts)


def run_log(rest):
    """The live runs on main that the coordinator recorded, oldest first."""
    source = rest.get(f"{BASE}/contents/runs.jsonl"
                      f"?ref={coordinator.STATE_BRANCH}")
    # With proposals the 90-day log can outgrow the Contents API's inline
    # limit. Read the same revision via its blob, never a newer branch tip.
    if source.get("encoding") == "none" and source.get("sha"):
        source = rest.get(f"{BASE}/git/blobs/{source['sha']}")
    if source.get("encoding") != "base64":
        raise ValueError("cannot read the coordinator log")
    log = coordinator.read_log(base64.b64decode(source["content"]).decode())
    return coordinator.own_log(log, "live", "main")


def activity(rest, limit):
    """Latest live agents on main, once per run and slot, including failures."""
    records = {}
    ambiguous = set()
    # Keep the original identity of historical runs.
    agents = frozenset(coordinator.AGENTS.values()) | {"auto-implement"}
    for record in run_log(rest):
        run, slot = record.get("run"), record.get("slot", 1)
        if not run or type(slot) is not int or slot not in (1, 2):
            continue
        key = (run, slot)
        # Artifact names identify slots but omit the attempt. A single surviving
        # transcript can belong to the earlier agent even when a retry failed.
        attempt = record.get("attempt", 1)
        if type(attempt) is not int or attempt != 1:
            ambiguous.add(key)
        if (record.get("agent") in agents and record.get("provider", "claude") == "claude" and
                record.get("outcome") not in ("skipped", "none", "dry-run")):
            records.pop(key, None)
            records[key] = record
    result = []
    for (run, slot), record in list(records.items())[-limit:]:
        row = {"run": run, "slot": slot, "attempt": record.get("attempt", 1),
               "agent": record["agent"], "outcome": record["outcome"],
               "started": None, "usage": None}
        if (run, slot) not in ambiguous:
            row["started"] = started(rest, run, slot)
            row["usage"] = agent_usage(rest, run, slot)
        if (record["agent"] in ("auto-research", "auto-implement")
                and record.get("action") == "implement"):
            row.update(main=record.get("main"),
                       ideas=eval_idea.recorded(record.get("ideas")))
            if type(record.get("opened")) is int:
                row["opened"] = record["opened"]
        if record.get("loop") in ("research", "self-improve", "review"):
            row["loop"] = record["loop"]
        result.append(row)
    return result


def collect(rest, numbers, limit, runs):
    now = datetime.datetime.now(datetime.timezone.utc)
    chosen = bool(numbers)
    numbers = list(dict.fromkeys(numbers)) if chosen else recent(rest, limit)
    runs_seen = activity(rest, runs) if runs else []
    # A forecast needs the PR its run opened, even outside the sample.
    numbers += list(dict.fromkeys(
        r["opened"] for r in runs_seen
        if r.get("opened") and r["opened"] not in numbers))
    dispatches = rest.get(f"{BASE}/actions/workflows/benchmark.yml/runs"
                          "?event=workflow_dispatch&per_page=100")["workflow_runs"]
    pulls = [observe(rest, n, now, dispatches) for n in numbers]
    if not chosen:
        # auto-loop.yml labels nearly every same-repo PR: keep a labeled
        # one only once the review loop reviewed it.
        pulls = [p for p in pulls if not p.get("labeled") or p.get("reviews")]
    return {"as_of": now.isoformat(timespec="seconds"),
            "pulls": pulls,
            "activity": runs_seen}

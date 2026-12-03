#!/usr/bin/env python3
"""Decides the automation's next step from GitHub, and prints it as JSON.

The cloud routine runs this first, then starts the one agent it names:

  action        what the run does
  fix-ci        before any other step: CI fails on main's head or an open
                pull request's from this repository (never a fork's), and
                no rerun or earlier answer is due: the implementation agent
                fixes it ("failure" says where, and a hint at the cause)
  fix-flake     instead of none or implement: a ci job failed and then
                passed on a rerun, on main or on two branches, in the last
                week: the implementation agent looks for its cause
  upgrade       no auto/ pull request is open, and a tracked dependency
                (check_upstream.py's --json, given with --upstream) is
                behind: the implementation agent moves to it
  implement     no auto/ pull request is open: the implementation agent
                opens one (fixes main first when its CI is red)
  fix           the open pull request needs its implementation agent: CI
                fails, the benchmark verdict is not "pass", it conflicts
                with its base, its base branch's pull request merged, a
                review round or the owner's comment is unanswered
  review        the open pull request is ready for its first review
  final-check   the open pull request answered a review round, or changed
                after an LGTM: the review agent checks the fixes ("round" is
                the round it posts, or "final" once no round is left)
  none          nothing to do: CI or the benchmark is still running, or the
                pull request waits for the owner

The pull requests the automation drives are its auto/ ones from this
repository, and any other from this repository that the owner labeled
ci_failures.OPT_IN_LABEL ("opted_in": the owner's side alone can label).
An auto/fix-ci- or auto/fix-flake- pull request (ci_failures.py) and an
opted-in one do not count toward the one auto/ pull request below. They
are handled first (fixes, then opted-in pull requests, oldest first),
then the auto/ pull request, each when the ones before it have nothing to
do; with no auto/ pull request open and nothing to do on them, the step
is upgrade or implement. A pull request gets review rounds by its size
(ROUNDS_BY_SIZE: its added and deleted lines) when it changes built code
or is opted in, and one round otherwise; once round 1 is posted, the
count its tag gives ("round 1 of N") holds as fixes grow it.

A conflict comes before every other fix, a draft's too (its mergeable_state
says "draft", so mergeable is read as well), since no CI runs on a
conflicted pull request. Its reason also lists the answers the pull
request owes its posts ("also"), so one run merges and answers. GitHub
works out mergeability only when asked, so an "unknown" is asked again a
few times (MERGEABLE_TRIES). routine_fire.py main-moved starts the routine
for a conflict when main moves.

At most one auto/ pull request is open at a time; with more, the oldest is
handled and the others are listed. Pull request state always comes from
GitHub, never from notes. Only REST calls (`gh api`) are made, since
GraphQL is blocked in the cloud sandbox. The script only reads.

A pull_request workflow runs the pull request's own copy of benchmark.yml,
which could leave its judge-changed check out, so this script checks the
changed files itself, from main's code: a pull request that touches the
measurement scripts or the workflow is never approvable by the automation.

Usage: .claude/automation/next_step.py [--upstream FILE] [--repository R]
"""

import argparse
import datetime
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import zipfile

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import ci_failures  # noqa: E402
from gh_rest import Rest, RestError  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(DIRECTORY))
REPOSITORY = "Amadeus-cyf/redis-simple"
BRANCH_PREFIX = "auto/"
# Review rounds by changed lines (additions plus deletions): 3 up to 300,
# 4 up to 1000, and MAX_ROUNDS above.
ROUNDS_BY_SIZE = ((300, 3), (1000, 4))
MAX_ROUNDS = 5
# The files benchmark.yml's setup job treats as editing the judge.
JUDGE_PATHS = re.compile(r"^(scripts/measure/|scripts/build_latest_redis\.sh$"
                         r"|\.github/workflows/benchmark\.yml$)")
# What the compilers build: a pull request without it gets one review round.
# Narrower than the code that only_docs() asks about, which also counts
# what CI runs or reads (scripts/, .github/): a pull request that changes
# only scripts gets one round, but still CI's whole matrix and a benchmark.
# Outside .claude/, every path this matches is code to only_docs() too
# (next_step_test.py). Nothing builds what is under .claude/, so the script
# counts all of it as docs, even a .claude/tools/probe.cpp this matches.
BUILT_CODE = re.compile(r"(\.(c|cc|cpp|h|hpp)$|(^|/)CMakeLists\.txt$"
                        r"|^CMakePresets\.json$|^cmake/|^third_party/)")
CI_WORKFLOW = ".github/workflows/ci.yml"
BENCHMARK_WORKFLOW = ".github/workflows/benchmark.yml"
BENCHMARK_MARKER = "<!-- benchmark-workflow -->"
LGTM_COMMENT = "🔍 **Review agent: LGTM**"
# A run still pending this long after its commit is stuck, not running.
STALE_HOURS = 12
# GitHub works out whether a pull request conflicts with main only when it is
# asked, so the first answer after main moves is "unknown": ask again.
MERGEABLE_TRIES = 5
MERGEABLE_WAIT_SECONDS = 3
MAIN = "main"
FAILED = {"failure", "timed_out", "cancelled", "action_required",
          "startup_failure", "stale"}
RUNNING = {"queued", "in_progress", "waiting", "requested", "pending"}

_ROUND = re.compile(r"^🔍 \*\*Review agent\*\* · round (\d+) of (\d+)"
                    r" · head ([0-9a-f]{7,40})")
_FINAL = re.compile(r"^🔍 \*\*Review agent\*\* · final check"
                    r" · head ([0-9a-f]{7,40})(.*)")
_LGTM = re.compile(r"^🔍 \*\*Review agent\*\* · LGTM · head ([0-9a-f]{7,40})")
# Reviews posted before 2026-12-02.
_LEGACY = "Automated review (daily automation, review agent)"
_LEGACY_MERGE_SECONDS = 600


def parse_time(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def first_line(body):
    return (body or "").strip().split("\n", 1)[0]


def same_commit(short, full):
    return bool(short) and bool(full) and full.startswith(short[:7])


def poster(body, login):
    """Who wrote a post: "bot", "review", "implementation", "owner", None."""
    if login.endswith("[bot]"):
        return "bot"
    text = (body or "").lstrip()
    if not text:
        return None
    if text.startswith(("🔍", "[review agent]", "Automated review")):
        return "review"
    if text.startswith(("🛠", "[implementation agent]")):
        return "implementation"
    return "owner"


def review_events(reviews):
    """The review agent's tagged reviews, oldest first."""
    events = []
    legacy_rounds = 0
    for review in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        line = first_line(review.get("body"))
        time = review.get("submitted_at")
        if not time:
            continue
        if match := _ROUND.match(line):
            events.append({"kind": "round", "round": int(match[1]),
                           "of": int(match[2]), "head": match[3],
                           "time": time})
        elif match := _FINAL.match(line):
            events.append({"kind": "final", "head": match[1], "time": time,
                           "not_ready": "not ready" in match[2]})
        elif match := _LGTM.match(line):
            events.append({"kind": "lgtm", "head": match[1], "time": time})
        elif line.startswith(_LEGACY):
            head = review["commit_id"][:7]
            if "LGTM" in line:
                events.append({"kind": "lgtm", "head": head, "time": time})
                continue
            last = events[-1] if events else None
            if (last and last["kind"] == "round" and last["head"] == head and
                    (parse_time(time) - parse_time(last["time"])
                     ).total_seconds() < _LEGACY_MERGE_SECONDS):
                continue
            legacy_rounds += 1
            events.append({"kind": "round", "round": legacy_rounds,
                           "head": head, "time": time})
    return events


def posts(reviews, issue_comments, review_comments):
    """(time, who) for every post on the pull request, oldest first."""
    found = []
    for review in reviews:
        who = poster(review.get("body"), review["user"]["login"])
        if who and review.get("submitted_at"):
            found.append((review["submitted_at"], who))
    for comment in issue_comments + review_comments:
        who = poster(comment.get("body"), comment["user"]["login"])
        if who:
            found.append((comment["created_at"], who))
    return sorted(found)


def ci_state(runs, check_runs):
    """The ci workflow's latest run on the head: success, failure, pending,
    or missing, with the names of failed jobs."""
    ci_runs = [run for run in runs if run.get("path") == CI_WORKFLOW]
    if not ci_runs:
        return {"state": "missing"}
    run = max(ci_runs, key=lambda r: (r["created_at"], r["id"]))
    state = {"run": run["id"], "url": run.get("html_url")}
    if run["status"] != "completed":
        return {**state, "state": "pending"}
    if run["conclusion"] in ("success", "skipped", "neutral"):
        return {**state, "state": "success"}
    failed = sorted(check["name"] for check in check_runs
                    if check.get("check_suite", {}).get("id") ==
                    run.get("check_suite_id") and
                    check.get("conclusion") in FAILED)
    return {**state, "state": "failure", "conclusion": run["conclusion"],
            "failed": failed}


def benchmark_comment(issue_comments):
    """The benchmark workflow's comment: (head, run id, status line)."""
    for comment in issue_comments:
        body = comment.get("body") or ""
        if (comment["user"]["login"] == "github-actions[bot]" and
                body.startswith(BENCHMARK_MARKER)):
            head = re.search(r"head `([0-9a-f]{7,40})`", body)
            run = re.search(r"\[run (\d+)\]", body)
            status = re.search(r"\*\*Verdict: ([a-z-]+)\*\*", body)
            return {"head": head and head[1], "run": run and int(run[1]),
                    "status": status and status[1]}
    return None


def read_verdict(rest, repository, run_id):
    """verdict.json from a run's verdict artifact; {"status": "none"} when it
    holds only verdict.md (a run that judged nothing); None if unreadable."""
    try:
        artifacts = rest.get_all(
            f"repos/{repository}/actions/runs/{run_id}/artifacts",
            key="artifacts")
        artifact = next((a for a in artifacts if a["name"] == "verdict" and
                         not a.get("expired")), None)
        if not artifact:
            return None
        data = rest.download(
            f"repos/{repository}/actions/artifacts/{artifact['id']}/zip")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            if "verdict.json" in names:
                return json.loads(archive.read("verdict.json"))
            if "verdict.md" in names:
                return {"status": "none"}
    except (RestError, zipfile.BadZipFile, KeyError, ValueError):
        return None
    return None


def benchmark_state(rest, repository, head, runs, dispatched, issue_comments):
    """The benchmark verdict for the head: pass, pass-partial, no-gain,
    regression, incomplete, judge-changed, error, none (a narrowed run),
    pending, or missing."""
    on_head = [run for run in runs if run.get("path") == BENCHMARK_WORKFLOW]
    running = [run for run in on_head if run["status"] in RUNNING]
    if running:
        run = max(running, key=lambda r: r["created_at"])
        return {"status": "pending", "run": run["id"],
                "started": run["created_at"]}
    comment = benchmark_comment(issue_comments)
    if comment and same_commit(comment["head"], head) and comment["run"]:
        verdict = read_verdict(rest, repository, comment["run"])
        status = (verdict or {}).get("status") or comment["status"] or "error"
        state = {"status": status, "run": comment["run"],
                 "source": "artifact" if verdict else "comment"}
        if verdict and verdict.get("status") != "none":
            state["targets"] = verdict.get("targets", [])
            state["regressions"] = verdict.get("regressions", [])
        return state
    # A dispatched run measures a pull request from main's ref, so its head
    # is not on the run; one still running may be measuring this head.
    running = [run for run in dispatched if run["status"] in RUNNING]
    if running:
        run = max(running, key=lambda r: r["created_at"])
        return {"status": "pending", "run": run["id"],
                "started": run["created_at"], "dispatched": True}
    return {"status": "missing"}


def only_docs(names, root):
    """scripts/only_docs_changed.sh's answer for these files. "Docs" there,
    and in the docs_only key, means the paths nothing is built from:
    Markdown, LICENSE, and .claude/. CI then runs only its Quality job, and
    the benchmark measures nothing."""
    script = os.path.join(root, "scripts", "only_docs_changed.sh")
    result = subprocess.run([script], input="\n".join(names) + "\n",
                            text=True, capture_output=True, check=False)
    return result.returncode == 0


def base_merged(rest, repository, pull):
    """The number of the merged pull request whose branch is this pull
    request's base, when the base is not main, else None. A base whose
    pull request merged is usually gone, and GitHub then moves its pull
    requests to main (delete_branch_on_merge), so this is the case where
    the branch is still there."""
    branch = pull["base"]["ref"]
    if branch == MAIN:
        return None
    owner = repository.split("/")[0]
    merged = [p["number"] for p in rest.get_all(
        f"repos/{repository}/pulls?state=closed&head={owner}:"
        f"{urllib.parse.quote(branch, safe='/')}")
        if p.get("merged_at") and p["head"]["ref"] == branch]
    return max(merged, default=None)


def pr_state(rest, repository, number, root, sleep=time.sleep):
    base = f"repos/{repository}"
    pull = rest.get(f"{base}/pulls/{number}")
    for _ in range(MERGEABLE_TRIES - 1):
        if pull.get("mergeable_state") != "unknown":
            break
        sleep(MERGEABLE_WAIT_SECONDS)
        pull = rest.get(f"{base}/pulls/{number}")
    head = pull["head"]["sha"]
    files = rest.get_all(f"{base}/pulls/{number}/files")
    names = [f["filename"] for f in files] + [
        f["previous_filename"] for f in files if f.get("previous_filename")]
    reviews = rest.get_all(f"{base}/pulls/{number}/reviews")
    issue_comments = rest.get_all(f"{base}/issues/{number}/comments")
    review_comments = rest.get_all(f"{base}/pulls/{number}/comments")
    runs = rest.get_all(f"{base}/actions/runs?head_sha={head}",
                        key="workflow_runs")
    check_runs = rest.get_all(f"{base}/commits/{head}/check-runs",
                              key="check_runs")
    dispatched = rest.get(
        f"{base}/actions/workflows/benchmark.yml/runs"
        "?event=workflow_dispatch&per_page=20")["workflow_runs"]
    commit = rest.get(f"{base}/git/commits/{head}")
    docs_only = only_docs(names, root)
    targets = re.search(r"^Benchmark-Targets: *(.*)$",
                        (pull.get("body") or "").replace("\r", ""),
                        re.MULTILINE)
    lgtm_comments = [c for c in issue_comments
                     if (c.get("body") or "").startswith(LGTM_COMMENT)]
    branch = pull["head"]["ref"]
    return {
        "number": number,
        "title": pull["title"],
        "url": pull["html_url"],
        "branch": branch,
        "opted_in": (not branch.startswith(BRANCH_PREFIX) and
                     ci_failures.opted_in(pull)),
        "changed": (pull.get("additions") or 0) + (pull.get("deletions") or 0),
        "draft": pull["draft"],
        "head": head,
        "head_time": commit["committer"]["date"],
        "mergeable_state": pull.get("mergeable_state"),
        # A draft's mergeable_state may say "draft", not "dirty".
        "conflict": (pull.get("mergeable_state") == "dirty" or
                     pull.get("mergeable") is False),
        "base": pull["base"]["ref"],
        "base_merged": base_merged(rest, repository, pull),
        "judge_changed": any(JUDGE_PATHS.match(n) for n in names),
        "built_code": any(BUILT_CODE.search(n) for n in names),
        "docs_only": docs_only,
        "targets": targets[1].strip() if targets else "",
        "reviews": review_events(reviews),
        "posts": posts(reviews, issue_comments, review_comments),
        "lgtm_comment": any(head in c["body"] for c in lgtm_comments),
        "ci": ci_state(runs, check_runs),
        "benchmark": ({"status": "not-needed"} if docs_only else
                      benchmark_state(rest, repository, head, runs,
                                      dispatched, issue_comments)),
    }


def main_ci(rest, repository):
    """The conclusion of main's latest finished ci run. A newer push cancels
    an older run, so cancelled runs say nothing about main."""
    runs = rest.get(f"repos/{repository}/actions/workflows/ci.yml/runs"
                    "?branch=main&event=push&per_page=10")["workflow_runs"]
    done = [run for run in runs if run["status"] == "completed" and
            run["conclusion"] != "cancelled"]
    if not done:
        return None
    run = max(done, key=lambda r: r["created_at"])
    return {"conclusion": run["conclusion"], "url": run.get("html_url"),
            "head": run["head_sha"]}


def mark_covered(upstream, pulls):
    """Each item behind upstream, with the open pull request that already
    moves it (any branch's: the owner's and Dependabot's count)."""
    items = []
    for item in (upstream or {}).get("behind", []):
        words = [w.lower() for w in item.get("keywords") or [item["name"]]]
        covering = [p["number"] for p in pulls
                    if any(w in (p["title"] + " " + p["head"]["ref"]).lower()
                           for w in words)]
        items.append({**item, "covered_by": covering})
    return items


def handled(pulls, repository):
    """The open pull requests the automation drives, as (the order they are
    handled in, the auto/ ones that count toward the one auto/ pull
    request). Only the oldest auto/ one is handled."""
    driven = sorted((p for p in pulls if ci_failures.driven(p, repository)),
                    key=lambda p: p["number"])
    fixes = [p for p in driven if ci_failures.is_fix(p["head"]["ref"])]
    auto = [p for p in driven if p["head"]["ref"].startswith(BRANCH_PREFIX)
            and p not in fixes]
    opted = [p for p in driven if p not in fixes and p not in auto]
    return fixes + opted + auto[:1], auto


def gather(rest, repository, upstream=None, root=ROOT, sleep=time.sleep):
    pulls = rest.get_all(f"repos/{repository}/pulls?state=open")
    order, auto = handled(pulls, repository)
    # "auto" counts toward the one auto/ pull request; "prs" is the order
    # the pull requests are handled in.
    state = {"auto": [p["number"] for p in auto],
             "upstream": mark_covered(upstream, pulls),
             "prs": [pr_state(rest, repository, p["number"], root, sleep)
                     for p in order]}
    if not auto:
        state["main_ci"] = main_ci(rest, repository)
    add_ci(state, rest, repository, pulls)
    return state


def add_ci(state, rest, repository, pulls):
    """The CI scan. A failing scan never stops the step."""
    try:
        state["ci"] = ci_failures.gather(rest, repository, pulls)
    except Exception as error:  # listed in the decision, below
        state["ci"] = None
        state["ci_error"] = f"{type(error).__name__}: {error}"


def hours_since(text, now):
    return (now - parse_time(text)).total_seconds() / 3600


def review_answer(pr, posts_by):
    """The fix the review agent's last post on the head asks for, while the
    implementation agent has not answered it, else None. A final check that
    left the pull request to the owner asks for none."""
    events = pr["reviews"]
    last = events[-1] if events else None
    if (not last or last["kind"] == "lgtm" or
            not same_commit(last["head"], pr["head"]) or
            posts_by.get("implementation", "") > last["time"]):
        return None
    if last["kind"] == "final":
        return None if last["not_ready"] else "the final check left a must-fix"
    rounds = max(e.get("round", 0) for e in events)
    return f"review round {rounds} is not answered"


def owner_answer(posts_by):
    if posts_by.get("owner", "") > posts_by.get("implementation", ""):
        return "the owner commented after the last answer"
    return None


def merge_fix(pr, posts_by):
    """The fix for a pull request that needs a merge, with the answers it
    owes its posts ("also"), so that one run does them all: CI cannot run
    on a conflicted pull request, and the merge's push runs CI and the
    benchmark again. None when no merge is needed."""
    if pr["base_merged"]:
        reason = (f"the base branch's PR #{pr['base_merged']} merged: "
                  "retarget to main, then merge origin/main")
    elif not pr["conflict"]:
        return None
    elif pr["base"] == MAIN:
        reason = "the branch conflicts with main: merge origin/main"
    else:
        reason = (f"the branch conflicts with its base {pr['base']}: merge "
                  f"origin/{pr['base']}")
    also = [a for a in (owner_answer(posts_by), review_answer(pr, posts_by))
            if a]
    if also:
        reason += "; also: " + ", and ".join(also)
    return reason, also


def decide_pr(pr, now):
    """The action for the open pull request, and why."""
    ci, benchmark = pr["ci"], pr["benchmark"]
    approvable = not pr["judge_changed"] and benchmark["status"] != (
        "judge-changed")
    max_rounds = rounds_for(pr)
    extra = {"approvable": approvable, "max_rounds": max_rounds}
    posts_by = {}
    for time, who in pr["posts"]:
        posts_by[who] = time
    stale = hours_since(pr["head_time"], now) > STALE_HOURS

    if merge := merge_fix(pr, posts_by):
        reason, also = merge
        return "fix", reason, {**extra, **({"also": also} if also else {})}
    if answer := owner_answer(posts_by):
        return "fix", answer, extra
    if ci["state"] == "failure":
        return ("fix", "CI fails on the head: " +
                (", ".join(ci["failed"]) or ci["conclusion"]), extra)
    if ci["state"] in ("pending", "missing"):
        if stale:
            return ("fix", f"CI is {ci['state']} {STALE_HOURS}+ hours after "
                    "the head was committed: rerun it", extra)
        return "none", f"CI is {ci['state']} on the head", extra
    status = benchmark["status"]
    if status == "pending":
        if hours_since(benchmark["started"], now) > STALE_HOURS:
            return ("fix", "the benchmark run has not finished in "
                    f"{STALE_HOURS} hours: rerun it", extra)
        return "none", "the benchmark is still running", extra
    if status == "missing":
        return ("fix", "no benchmark verdict for the head: dispatch the "
                "benchmark workflow for it", extra)
    if status == "none":
        return ("fix", "the latest benchmark run was narrowed: dispatch a "
                "full one for the head", extra)
    if status not in ("pass", "not-needed", "judge-changed"):
        return ("fix", f"the benchmark verdict is {status}: find out why "
                "(\"When the gain is missing\")", extra)

    events = pr["reviews"]
    if not events:
        return "review", "ready for its first review", {**extra, "round": 1}
    last = events[-1]
    current = same_commit(last["head"], pr["head"])
    answered = not current or posts_by.get("implementation", "") > (
        last["time"])
    if last["kind"] == "lgtm":
        # The automation never changes an opted-in pull request's draft.
        if current and pr["lgtm_comment"] and (not pr["draft"] or
                                               pr["opted_in"]):
            return "none", "LGTM on the head: waits for the owner to merge", \
                extra
        if current:
            return ("final-check", "the LGTM on the head is not finished "
                    "(its comment, or the change from draft)",
                    {**extra, "round": "final"})
        return ("final-check", "new commits since the LGTM",
                {**extra, "round": "final"})
    rounds = max((e.get("round", 0) for e in events), default=0)
    if last["kind"] == "final" and not answered and last["not_ready"]:
        return "none", "the final check left it to the owner", extra
    if answer := review_answer(pr, posts_by):
        return "fix", answer, extra
    if last["kind"] == "round" and rounds < max_rounds:
        return ("final-check", f"round {rounds} was answered",
                {**extra, "round": rounds + 1})
    return ("final-check", f"round {rounds} of {max_rounds} was answered: "
            "only the final check is left", {**extra, "round": "final"})


def decide(state, now):
    """The step for the first pull request in state["prs"] that has one,
    else the last one's none, or with no auto/ pull request open the
    upgrade or implement step; then ci_failures.py's fix-ci and
    fix-flake."""
    ci = state.get("ci")
    if ci and ci["main_read"]:
        state = {**state, "main_ci": None}
    step, waiting = None, []
    for pr in state["prs"]:
        step = decide_step({**state, "pr": pr}, now)
        if step["action"] != "none":
            break
        waiting.append({"pr": pr["number"], "reason": step["reason"]})
    if step is None or (step["action"] == "none" and not state["auto"]):
        step = decide_step(state, now)
        if waiting:
            step["prs_waiting"] = waiting
    decision = ci_failures.decide(ci, step, now)
    if state.get("ci_error"):
        decision["ci_errors"] = [state["ci_error"]]
    return decision


def rounds_for(pr):
    """Review rounds: the N of round 1's tag ("round 1 of N") once it is
    posted, so the count holds as fixes grow the pull request; before it,
    by size for built code or an opted-in pull request, else one."""
    first = next((e["of"] for e in pr["reviews"] if e["kind"] == "round"
                  and e["round"] == 1 and e.get("of")), None)
    if first:
        return min(first, MAX_ROUNDS)
    if not (pr["built_code"] or pr["opted_in"]):
        return 1
    return next((rounds for most, rounds in ROUNDS_BY_SIZE
                 if pr["changed"] <= most), MAX_ROUNDS)


def decide_step(state, now):
    """The step for state["pr"], or with none the upgrade or implement
    step."""
    if "pr" not in state:
        if state.get("main_ci") and state["main_ci"]["conclusion"] in FAILED:
            return {"action": "implement", "pr": None,
                    "reason": "CI fails on main: fix it",
                    "main_ci": state["main_ci"]}
        free = [item for item in state["upstream"] if not item["covered_by"]]
        if free:
            return {"action": "upgrade", "pr": None,
                    "reason": f"{free[0]['name']} {free[0]['current']} is "
                    f"behind {free[0]['latest']}", "upgrade": free[0],
                    "upstream": state["upstream"]}
        return {"action": "implement", "pr": None,
                "reason": "no auto/ pull request is open",
                "upstream": state["upstream"]}
    pr = state["pr"]
    action, reason, extra = decide_pr(pr, now)
    decision = {"action": action, "pr": pr["number"], "reason": reason,
                **extra, "url": pr["url"], "title": pr["title"],
                "branch": pr["branch"], "opted_in": pr["opted_in"],
                "changed": pr["changed"],
                "head": pr["head"], "draft": pr["draft"],
                "mergeable_state": pr["mergeable_state"],
                "base": pr["base"],
                "judge_changed": not extra["approvable"],
                "docs_only": pr["docs_only"], "targets": pr["targets"],
                "ci": pr["ci"], "benchmark": pr["benchmark"],
                "rounds_used": max((e.get("round", 0) for e in pr["reviews"]),
                                   default=0)}
    if pr["mergeable_state"] == "unknown":
        decision["reason"] += ("; GitHub has not said yet whether the "
                               "branch conflicts with main")
    if len(state["auto"]) > 1:
        decision["others"] = state["auto"][1:]
        decision["reason"] += (f"; {len(state['auto']) - 1} more auto/ pull "
                               "requests are open: only one should be")
    waiting = [item for item in state["upstream"] if not item["covered_by"]]
    if waiting:
        decision["upstream"] = waiting
    return decision


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--upstream", help="check_upstream.py --json output")
    parser.add_argument("--repository", default=REPOSITORY)
    arguments = parser.parse_args()
    upstream = None
    if arguments.upstream:
        with open(arguments.upstream) as file:
            upstream = json.load(file)
    try:
        state = gather(Rest(), arguments.repository, upstream)
    except RestError as error:
        print(json.dumps({"action": "none", "pr": None,
                          "reason": f"error: {error}"}, indent=1))
        return 1
    now = datetime.datetime.now(datetime.timezone.utc)
    print(json.dumps(decide(state, now), indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

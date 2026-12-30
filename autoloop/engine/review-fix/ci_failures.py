"""Finds the CI failures the automation fixes, for next_step.py and
routine_fire.py. It only reads GitHub, through gh_rest.py.

Each job that failed in a run's latest attempt is one of these kinds:

  runner   no hosted runner took it, or GitHub lost the one that did in
           the middle of a step: rerun_unacquired_jobs.sh reruns it
  verdict  benchmark.yml's Report job failed at its verdict step (on a
           verdict against the change: not on incomplete): that is the
           benchmark's answer, which next_step.py's own step handles
  step     a step failed; "deterministic" when a rerun cannot change its
           outcome (formatting, clang-tidy, configuring, compiling), or
           the job ran out of time ("timed_out"), which a rerun on a
           faster runner can change

A job that runs out of time ends "cancelled", at the step it was running,
and so does its run, as when the owner cancels a run or a newer push
does: only the job's check-run annotation (TIMEOUT_NOTE) tells them apart.
So a job cancelled at a step failed only when it ran out of time, and a
cancelled run failed only when one of its jobs did. A job no runner took
never reached a step, and its run ends "failure".

A failing run is a target when it is the latest run of ci.yml on the head
of main or of an open pull request from this repository's branches (never
a fork's), or of benchmark.yml on the head of a pull request the
automation drives: an auto/ one, or one labeled OPT_IN_LABEL ("opted-in",
which auto-loop.yml gives every other one once it is ready for review).
Targets are fixed in this order: main, the driven pull requests (the
auto/fix-ci- and auto/fix-flake- ones first), then the other pull requests,
oldest first.
A target waits, with the reason in the decision's "ci_waiting", while:
  - its run, or a rerun of it, is still going, or rerun.yml is about to
    rerun it: attempt 1 with no deterministic failure, or only jobs no
    runner took or finished before attempt MAX_ATTEMPTS, finished less
    than RERUN_GRACE_MINUTES ago;
  - the fix agent posted CI_FIX_POST after the run: on the pull
    request, or for main on its head commit;
  - it is main, and an auto/fix-ci- pull request is open, or the one for
    its head was closed without merging (left to the owner);
  - it is a pull request that fails only jobs that main fails too, while
    main is red or running again after failing (main's fix covers it),
    unless it is main's fix itself;
  - it is another pull request: a draft, pushed to less than QUIET_MINUTES
    ago, or answered MAX_CI_FIXES times in the last day (left to the owner).

decide() puts the first target that does not wait before next_step.py's
own step, as fix-ci, except a merge: no CI runs on a pull request that
conflicts, so when the step is a merge only main's fix-ci comes before it,
the pull requests' wait, and the merge's own pull request's failure is
listed in its "also", so one push carries both; a merge left to the owner
holds its pull request's fix-ci. When none is due, the step stands,
except that while main is red, or running again after failing, no new pull
request starts from it (the step becomes none), and an auto/ pull request
whose run is about to be rerun is not fixed yet (a merge still is).

A flake is a ci job that failed at a step and then passed when its run was
rerun, in the last FLAKE_DAYS days. A platform and step that flaked on
main, or on two branches or more, is a fix-flake candidate while its latest
flake is newer than the newest auto/fix-flake- pull request, and no
CI_FIX_POST on that flake's head commit came after it (the agent found no
cause).

Reading GitHub here never stops next_step.py's step: what could not be
read is listed in "ci_errors", and that part of the scan is skipped.
"""

import datetime
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.PROJECT)
import project  # noqa: E402
from gh_rest import RestError  # noqa: E402

CI_WORKFLOW = ".github/workflows/ci.yml"
BENCHMARK_WORKFLOW = ".github/workflows/benchmark.yml"
WORKFLOWS = {CI_WORKFLOW: "ci", BENCHMARK_WORKFLOW: "benchmark"}
AUTO_PREFIX = "auto/"
# The label that has the automation drive a pull request that is not an
# auto/ one. Only an account with triage access can add it.
OPT_IN_LABEL = "auto-loop"
FIX_CI_PREFIX = "auto/fix-ci-"
FIX_FLAKE_PREFIX = "auto/fix-flake-"
CI_FIX_POST = "🛠️ **Implementation agent** · CI fix:"
# The account the agents post from in GitHub Actions: claude-code-action
# posts as the Claude GitHub App. Its tagged posts are the agents'; any other
# bot's post, and an untagged one of its, is a bot's.
AGENT_BOT = "claude[bot]"
# Who may speak for the owner on this public repository: GitHub's
# author_association of the post. Anyone else's post, tagged or not, is a
# stranger's: neither the owner's nor an agent's, so it cannot start a
# step, answer a review, or forge one. A post without the field (recorded
# test data; GitHub's API always sends it) is read as before.
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# benchmark.yml's Report job ends with this step, which fails on a verdict
# against the change. Runs from before 2026-12-04, and reruns of them, carry
# its old name, which failed on incomplete too.
VERDICT_STEP = "Fail on a verdict against the change"
VERDICT_STEPS = frozenset({VERDICT_STEP, 'Fail unless the verdict is "pass"'})
# The check the Report job posts on the head with the verdict. It is not a
# job, but GitHub lists it among the jobs of the run whose check suite it
# lands in: its own benchmark run's, or another run's on that commit. It has
# no steps, as a job no runner took has none, so classify() and
# scripts/rerun_unacquired_jobs.sh both leave it out by this name.
VERDICT_CHECK = "Benchmark verdict"
DETERMINISTIC_STEPS = project.DETERMINISTIC_STEPS
# GitHub's own steps around a job's: their failures are not the repository's.
GITHUB_STEPS = frozenset({"Set up job", "Complete job"})
RERUN_GRACE_MINUTES = 20
QUIET_MINUTES = 30
MAX_ATTEMPTS = 4  # rerun_unacquired_jobs.sh reruns before this attempt
MAX_CI_FIXES = 2
JOB_TOKEN = "github-actions[bot]"  # who a job's own token acts as
FLAKE_DAYS = 7
FLAKE_CHECKS = 3  # flake candidates whose head commit's comments are read
FAILED_RUN = {"failure", "timed_out", "startup_failure"}
# GitHub's annotation on a job that ran out of time: "The job has exceeded
# the maximum execution time of 1h30m0s".
TIMEOUT_NOTE = "has exceeded the maximum execution time"


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def parse_time(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def minutes_since(text, now):
    """Minutes since a GitHub time; an unknown time is long ago."""
    if not text:
        return float("inf")
    return (now - parse_time(text)).total_seconds() / 60


def opted_in(pull):
    return any(label.get("name") == OPT_IN_LABEL
               for label in pull.get("labels") or [])


def driven(pull, repository):
    """Whether the automation drives an open pull request: one from this
    repository's branches (never a fork's) on an auto/ branch, or labeled
    OPT_IN_LABEL."""
    return ((pull["head"].get("repo") or {}).get("full_name") == repository
            and (pull["head"]["ref"].startswith(AUTO_PREFIX) or
                 opted_in(pull)))


def is_fix(branch):
    return branch.startswith((FIX_CI_PREFIX, FIX_FLAKE_PREFIX))


def cancelled_at_step(job):
    """Whether a job was cancelled after it started: by its timeout, or by
    a cancel of its run."""
    return job.get("conclusion") == "cancelled" and bool(job.get("steps"))


def lost_runner(job):
    """Whether GitHub lost a job's runner: the job failed while its steps
    were still running or waiting, so none of them did. GitHub notices only
    after about 45 minutes. rerun_unacquired_jobs.sh has the same rule, and
    like it leaves out the benchmark's Report job, which it never reruns."""
    steps = job.get("steps") or []
    return (job.get("conclusion") == "failure" and
            job.get("name") != "Report" and
            any(step.get("conclusion") is None for step in steps) and
            all(step.get("conclusion") in (None, "success", "skipped")
                for step in steps))


def timeouts(jobs, annotations):
    """The ids of the jobs that ran out of time. annotations(job id) reads a
    job's check-run annotations (None when it cannot); only the jobs
    cancelled at a step are read."""
    return {job["id"] for job in jobs if cancelled_at_step(job) and any(
        TIMEOUT_NOTE in (note.get("message") or "")
        for note in annotations(job["id"]) or [])}


def classify(job, benchmark=False, timed_out=()):
    """A failed job's kind and step, or None for one that did not fail.
    timed_out holds the ids of the jobs that ran out of time (timeouts());
    another job cancelled at a step was cancelled with its run."""
    if job.get("conclusion") not in ("failure", "timed_out", "cancelled"):
        return None
    # The verdict is the Report job's, which its own step classifies.
    if job.get("name") == VERDICT_CHECK:
        return None
    failure = {"job": job["name"], "id": job["id"], "url": job.get("html_url"),
               "completed_at": job.get("completed_at")}
    steps = job.get("steps") or []
    if not steps or lost_runner(job):
        return {**failure, "kind": "runner", "step": None,
                "deterministic": False}
    late = job["id"] in timed_out
    if cancelled_at_step(job) and not late:
        return None
    # A job that hits its timeout ends with its running step cancelled.
    step = next((s["name"] for s in steps if s.get("conclusion") == "failure"),
                None) or next((s["name"] for s in steps if s.get("conclusion")
                               in ("cancelled", "timed_out")), None)
    if late:
        return {**failure, "kind": "step", "step": step,
                "deterministic": False, "timed_out": True}
    if benchmark and job["name"] == "Report" and step in VERDICT_STEPS:
        return {**failure, "kind": "verdict", "step": step,
                "deterministic": True}
    return {**failure, "kind": "step", "step": step,
            "deterministic": step in DETERMINISTIC_STEPS}


def failures(jobs, benchmark=False, timed_out=()):
    """The failed jobs among an attempt's, classified."""
    return [failure for failure in (classify(job, benchmark, timed_out)
                                    for job in jobs) if failure]


def run_failures(run, jobs, timed_out=()):
    """The failed jobs of a run's latest attempt, classified. A run that did
    not start has no jobs, and counts as one deterministic failure."""
    failed = failures(jobs, run.get("path") == BENCHMARK_WORKFLOW, timed_out)
    if not failed and run.get("conclusion") == "startup_failure":
        failed = [{"job": "(the workflow)", "id": None, "url": None,
                   "kind": "step", "step": "startup", "deterministic": True}]
    return failed


def failed_run(run, failed):
    """Whether a finished run failed, given its failures: its conclusion
    says so, or it was cancelled because a job ran out of time."""
    if run.get("conclusion") == "cancelled":
        return any(failure.get("timed_out") for failure in failed)
    return run.get("conclusion") in FAILED_RUN


def head_is_current(rest, base, run):
    """Whether the run's branch still points at its head. A rerun of an
    older head would cancel the branch's newer run in its concurrency
    group, and a fix for it is out of date. A run dispatched from main has
    main's commit as its head, so it stops being current once main moves."""
    branch = run.get("head_branch")
    if not branch:
        return False
    try:
        ref = rest.get(f"{base}/git/ref/heads/"
                       f"{urllib.parse.quote(branch, safe='/')}")
    except RestError:
        return False
    return isinstance(ref, dict) and (ref.get("object") or {}).get(
        "sha") == run["head_sha"]


def step_failures(failed):
    return [failure for failure in failed if failure["kind"] == "step"]


def rerun_may_fix(failed):
    """Whether a rerun of the failed jobs could pass: no failed step is one
    a rerun repeats."""
    steps = step_failures(failed)
    return bool(steps) and not any(f["deterministic"] for f in steps)


def on_main(run):
    """Whether a ci run is one of main's own: of a push, which ci.yml takes
    from main alone, or the one that merge_phase.py starts, since its merge
    starts none. Any branch can be dispatched. A pull request's run has the
    branch's name, and a fork may call that main."""
    if run.get("event") == "workflow_dispatch":
        return run.get("head_branch") == "main"
    return run.get("event") in (None, "push")


def newest(run):
    return (run.get("created_at") or "", run.get("id") or 0)


def latest(runs, path, event, branch=None):
    found = [run for run in runs if run.get("path") == path and
             run.get("event") == event and
             (branch is None or run.get("head_branch") == branch)]
    return max(found, key=newest) if found else None


def run_facts(run):
    return {"workflow": WORKFLOWS.get(run.get("path"), "ci"),
            "run": run.get("id"), "attempt": run.get("run_attempt") or 1,
            "head": run.get("head_sha") or "", "url": run.get("html_url"),
            "finished": run.get("updated_at"),
            "pending": run.get("status") != "completed"}


def agents_post(comment, starts):
    """Whether a comment starts so and comes from an agent (AGENT_BOT) or
    the owner's side, whose sessions post as the agents do. Anyone can copy
    an agent's first line, so a stranger's, or another bot's, says
    nothing."""
    if not (comment.get("body") or "").lstrip().startswith(starts):
        return False
    login = (comment.get("user") or {}).get("login") or ""
    if login.endswith("[bot]"):
        return login == AGENT_BOT
    association = comment.get("author_association")
    return association is None or association in TRUSTED


def fix_posts(comments):
    """When the fix agent posted CI_FIX_POST."""
    return sorted(c["created_at"] for c in comments
                  if agents_post(c, CI_FIX_POST))


class Scan:
    """One scan's reads; a read GitHub refuses is listed in errors."""

    def __init__(self, rest, repository):
        self.rest = rest
        self.base = f"repos/{repository}"
        self.errors = []
        self.attempts = {}

    def read(self, what, path, key=None, every=True):
        try:
            if every:
                return self.rest.get_all(f"{self.base}/{path}", key=key)
            data = self.rest.get(f"{self.base}/{path}")
            return data[key] if key else data
        except (RestError, KeyError, TypeError, ValueError) as error:
            self.errors.append(f"{what}: {error}")
            return None

    def timeouts(self, jobs):
        return timeouts(jobs, lambda job: self.read(
            f"job {job}'s annotations", f"check-runs/{job}/annotations"))

    def failed_jobs(self, run, attempt=None):
        """The failures of the run's latest attempt (or of attempt), or None
        when GitHub could not be read."""
        what = (f"run {run['id']}'s attempt {attempt}" if attempt else
                f"run {run['id']}'s jobs")
        attempt = attempt or run.get("run_attempt") or 1
        if (run["id"], attempt) not in self.attempts:
            jobs = self.read(what, f"actions/runs/{run['id']}/attempts/"
                             f"{attempt}/jobs", key="jobs")
            self.attempts[run["id"], attempt] = None if jobs is None else (
                run_failures(run, jobs, self.timeouts(jobs)))
        return self.attempts[run["id"], attempt]

    def red(self, run):
        """Whether a finished run failed (failed_run), or None when GitHub
        could not be read. Only a cancelled run's jobs are read for it."""
        if run.get("conclusion") != "cancelled":
            return run.get("conclusion") in FAILED_RUN
        failed = self.failed_jobs(run)
        return None if failed is None else failed_run(run, failed)


def scan_main(scan):
    """main's latest ci run (None when there is none) and, when the newest
    finished one is red, the jobs it fails at a step (main_failed). Both are
    None when GitHub could not be read, so next_step.py checks main itself.
    """
    runs = scan.read("main's ci runs", "actions/workflows/ci.yml/runs"
                     "?branch=main&per_page=30",
                     key="workflow_runs", every=False)
    if runs is None:
        return None, None
    runs = [run for run in runs if on_main(run)]
    # An owner's cancel, or a newer push, cancels a run: it says nothing.
    # A job's timeout cancels it too, and that is a failure. Only the runs
    # down to the newest finished one matter.
    live = []
    for run in sorted(runs, key=newest, reverse=True):
        if (run.get("status") == "completed" and
                run.get("conclusion") == "cancelled"):
            if any(r.get("status") == "completed" for r in live):
                continue
            red = scan.red(run)
            if red is None:
                return None, None
            if not red:
                continue
        live.append(run)
    if not live:
        return None, set()
    done = next((r for r in live if r.get("status") == "completed"), None)
    red = bool(done and scan.red(done))
    red_failed = []
    if red:
        red_failed = scan.failed_jobs(done)
        if red_failed is None:
            return None, None
    main_failed = {f["job"] for f in step_failures(red_failed)}
    run = live[0]
    target = {"target": "main", "pr": None, "branch": "main",
              **run_facts(run), "failed": [], "ci_fixes": [], "red": False}
    # A finished newest run is the newest finished one.
    if target["pending"] or not red:
        return target, main_failed
    comments = scan.read("main's head commit comments",
                         f"commits/{target['head']}/comments")
    return {**target, "red": True, "failed": red_failed,
            "ci_fixes": fix_posts(comments or [])}, main_failed


def scan_pull(scan, pull):
    """An open pull request's failing head, or None."""
    branch, head = pull["head"]["ref"], pull["head"]["sha"]
    runs = scan.read(f"#{pull['number']}'s runs",
                     f"actions/runs?head_sha={head}", key="workflow_runs")
    if not runs:
        return None
    auto = branch.startswith(AUTO_PREFIX)
    drive = auto or opted_in(pull)
    target = {"target": ("auto" if auto else "opted-in" if drive else
                         "pull-request"),
              "pr": pull["number"], "title": pull.get("title"),
              "branch": branch, "draft": bool(pull.get("draft")),
              "fix": is_fix(branch), "ci_fixes": []}
    pushes = [run["created_at"] for run in runs
              if run.get("head_branch") == branch]
    target["pushed"] = min(pushes) if pushes else None
    candidates = [latest(runs, CI_WORKFLOW, "pull_request", branch)]
    if drive:
        candidates.append(latest(runs, BENCHMARK_WORKFLOW, "pull_request",
                                 branch))
    for run in candidates:
        if not run:
            continue
        if run["status"] != "completed":
            if run["path"] == CI_WORKFLOW:
                return {**target, **run_facts(run), "failed": []}
            continue
        if not scan.red(run):
            continue
        failed = scan.failed_jobs(run)
        if failed is None or not [f for f in failed if f["kind"] != "verdict"]:
            continue
        comments = scan.read(f"#{pull['number']}'s comments",
                             f"issues/{pull['number']}/comments")
        return {**target, **run_facts(run), "failed": failed,
                "ci_fixes": fix_posts(comments or [])}
    return None


def platform(job):
    """The platform in a job's name: "OpenBSD 8.0" in "Release / OpenBSD
    8.0". A test that flakes on one platform tends to in each build."""
    return job.rpartition(" / ")[2]


def scan_flakes(scan, repository, now):
    """Every flake of the last FLAKE_DAYS days, grouped by platform and
    step; "count" is the runs it failed in."""
    since = (now - datetime.timedelta(days=FLAKE_DAYS)).date().isoformat()
    runs = scan.read("ci's recent runs", "actions/workflows/ci.yml/runs"
                     f"?status=success&created=%3E%3D{since}",
                     key="workflow_runs")
    seen = []
    for run in runs or []:
        if ((run.get("run_attempt") or 1) < 2 or
                not (on_main(run) or run.get("event") == "pull_request") or
                (run.get("head_repository") or {}).get("full_name") !=
                repository):
            continue
        for attempt in range(1, run["run_attempt"]):
            # The jobs no runner took, or whose runner GitHub lost, and the
            # ones cancelled with their run, are not flakes; a job that ran
            # out of time is.
            for failure in scan.failed_jobs(run, attempt) or []:
                if (failure["kind"] != "step" or
                        failure["step"] in GITHUB_STEPS):
                    continue
                seen.append({"job": failure["job"], "step": failure["step"],
                             "id": failure["id"], "url": failure["url"],
                             "run": run["id"], "attempt": attempt,
                             "head": run["head_sha"],
                             "branch": run.get("head_branch"),
                             "on_main": on_main(run),
                             "time": failure.get("completed_at") or
                             run["created_at"]})
    groups = {}
    for item in seen:
        groups.setdefault((platform(item["job"]), item["step"]),
                          []).append(item)
    flakes = []
    for (where, step), items in groups.items():
        items.sort(key=lambda i: i["time"], reverse=True)
        flakes.append({"platform": where, "step": step,
                       "jobs": sorted({i["job"] for i in items}),
                       "count": len({i["run"] for i in items}),
                       "on_main": any(i["on_main"] for i in items),
                       "branches": sorted({i["branch"] for i in items}),
                       "latest": items[0]["time"], "head": items[0]["head"],
                       "seen": items[:10]})
    flakes.sort(key=lambda f: (f["count"], f["latest"]), reverse=True)
    return flakes


def gather(rest, repository, pulls, now=None, flakes=True):
    """What next_step.py's decide passes to decide(): the targets, the
    flakes (unless flakes is false), and the fix pull requests, from the
    open pull requests."""
    now = now or utc_now()
    scan = Scan(rest, repository)
    own = [p for p in pulls if (p["head"].get("repo") or {}).get(
        "full_name") == repository]
    main, main_failed = scan_main(scan)
    targets = []
    order = sorted(own, key=lambda p: (not driven(p, repository),
                                       not is_fix(p["head"]["ref"]),
                                       p["number"]))
    for pull in order:
        target = scan_pull(scan, pull)
        if target:
            targets.append(target)
    recent = scan.read("recent pull requests", "pulls?state=all&sort=created"
                       "&direction=desc&per_page=50", every=False) or []
    fix_flakes = [p["created_at"] for p in recent
                  if p["head"]["ref"].startswith(FIX_FLAKE_PREFIX)]
    if main and main["red"]:
        main["rejected_by"] = [
            p["number"] for p in recent
            if p["head"]["ref"] == FIX_CI_PREFIX + main["head"][:7] and
            p["state"] == "closed" and not p.get("merged_at")]
    flakes = scan_flakes(scan, repository, now) if flakes else []
    cutoff = max(fix_flakes, default="") or None
    checked = 0
    for flake in flakes:
        if checked >= FLAKE_CHECKS:
            break
        if not flake_candidate(flake, cutoff, now):
            continue
        checked += 1
        comments = scan.read(f"{flake['head'][:7]}'s commit comments",
                             f"commits/{flake['head']}/comments")
        flake["answered"] = [t for t in fix_posts(comments or [])
                             if t > flake["latest"]]
    return {"main": main, "main_failed": sorted(main_failed or []),
            "pulls": targets, "flakes": flakes, "flake_cutoff": cutoff,
            "fix_prs": [p["number"] for p in own if is_fix(p["head"]["ref"])],
            "fix_ci_open": [p["number"] for p in own
                            if p["head"]["ref"].startswith(FIX_CI_PREFIX)],
            "fix_flake_open": [p["number"] for p in own if p["head"][
                "ref"].startswith(FIX_FLAKE_PREFIX)],
            "main_read": main_failed is not None, "errors": scan.errors}


def main_failing(ci):
    """Whether main is red, or running again after its newest finished run
    failed at a step."""
    main = ci["main"]
    return bool(main) and (main["red"] or (
        main["pending"] and bool(ci["main_failed"])))


def covered(target, ci):
    """Whether main's failing CI covers a pull request's failure."""
    names = {f["job"] for f in step_failures(target["failed"])}
    return (target["target"] != "main" and not target.get("fix") and
            main_failing(ci) and bool(names) and
            names <= set(ci["main_failed"]))


def rerun_coming(target, now):
    """Why the target's run is, or is about to be, run again, or None."""
    if target["pending"]:
        return "its CI run is still going"
    failed = target["failed"]
    recent = minutes_since(target["finished"], now) < RERUN_GRACE_MINUTES
    if not step_failures(failed):
        if target["attempt"] < MAX_ATTEMPTS and recent:
            return ("rerun_unacquired_jobs.sh reruns the jobs no runner took "
                    "or finished")
    elif target["attempt"] == 1 and rerun_may_fix(failed) and recent:
        return "rerun.yml reruns it once to see whether it is a flake"
    return None


def started_by_the_loop(run):
    """Whether the loop dispatched this run with its job's own token. GitHub
    starts no workflow for what that token does, the end of such a run
    included, so rerun.yml never hears of it. That holds for each attempt,
    whoever starts it: a run keeps its actor."""
    return (run.get("event") == "workflow_dispatch" and
            (run.get("actor") or {}).get("login") == JOB_TOKEN)


def repeat_coming(rest, repository, run, now=None):
    """Why a finished benchmark run whose verdict is incomplete is about to
    be run again, or None. A job that no runner took leaves the verdict
    incomplete. A whole new benchmark would then stop the repeat of that one
    job, since both are for one pull request and the newer run wins. Its
    answer has to be that of rerun_unacquired_jobs.sh and routine_fire.py,
    which do the rerun, or the gate waits for a repeat that does not come.

    A run that the loop started is repeated by the loop's own next run
    (routine_fire.py repeat), however late that comes. Main may have moved
    on by then: the pull request is what was measured, and the caller looks
    only at the run that the benchmark comment names for its head."""
    now = now or utc_now()
    base = f"repos/{repository}"
    target = run_facts(run)
    ours = started_by_the_loop(run)
    if ours:
        now = parse_time(target["finished"])
    if minutes_since(target["finished"], now) >= RERUN_GRACE_MINUTES:
        return None
    jobs = rest.get_all(f"{base}/actions/runs/{run['id']}/"
                        f"attempts/{target['attempt']}/jobs", key="jobs")
    failed = run_failures(run, jobs, timeouts(jobs, lambda job: rest.get_all(
        f"{base}/check-runs/{job}/annotations")))
    if not failed_run(run, failed) or all(
            failure["kind"] == "verdict" for failure in failed):
        return None
    coming = rerun_coming({**target, "failed": failed}, now)
    if coming and ours:
        return "the review loop repeats the failed jobs of the run it started"
    return coming if coming and head_is_current(rest, base, run) else None


def quiet_left(target, now):
    """The minutes before another pull request's head has been quiet for
    QUIET_MINUTES (0 for main and the pull requests the automation
    drives)."""
    if target["target"] != "pull-request" or not target.get("pushed"):
        return 0
    return max(0.0, QUIET_MINUTES - minutes_since(target["pushed"], now))


def wait_reason(target, ci, now):
    """Why a target is not fixed yet, or None."""
    coming = rerun_coming(target, now)
    if coming:
        return coming
    if any(time > (target["finished"] or "") for time in target["ci_fixes"]):
        return "the fix agent answered this run (CI fix)"
    if target["target"] == "main":
        if ci["fix_ci_open"]:
            return f"#{ci['fix_ci_open'][0]} fixes it"
        if target.get("rejected_by"):
            return (f"#{target['rejected_by'][0]}, its fix, was closed "
                    "without merging: left to the owner")
        return None
    if covered(target, ci):
        return "it fails only jobs main fails: main's fix covers it"
    if target["target"] == "pull-request":
        if target["draft"]:
            return "a draft: its author is still at it"
        if quiet_left(target, now) > 0:
            return (f"its head was pushed under {QUIET_MINUTES} minutes "
                    "ago: its author may still be at it")
        day = [t for t in target["ci_fixes"] if minutes_since(t, now) < 1440]
        if len(day) >= MAX_CI_FIXES:
            return (f"{len(day)} CI fixes on it in a day already: left to "
                    "the owner")
    return None


def known_flakes(ci, now):
    return {(f["platform"], f["step"]) for f in ci["flakes"]
            if minutes_since(f["latest"], now) < FLAKE_DAYS * 1440}


def cause(target, ci, now):
    """A hint at what made a target fail: runner, main, flaky, or
    pull-request (the pull request's own diff)."""
    steps = step_failures(target["failed"])
    if not steps:
        return "runner"
    names = {f["job"] for f in steps}
    if (target["target"] != "main" and not target.get("fix") and
            names & set(ci["main_failed"])):
        return "main"
    flaky = known_flakes(ci, now)
    if all((platform(f["job"]), f["step"]) in flaky for f in steps):
        return "flaky"
    return "main" if target["target"] == "main" else "pull-request"


def failure_of(target, ci, now):
    keys = ("target", "pr", "title", "branch", "draft", "workflow", "run",
            "attempt", "head", "url", "failed")
    failure = {key: target[key] for key in keys if key in target}
    failure["cause"] = cause(target, ci, now)
    if target["target"] == "main":
        failure["fix_branch"] = FIX_CI_PREFIX + target["head"][:7]
        failure["covers"] = [t["pr"] for t in ci["pulls"]
                             if not t["pending"] and covered(t, ci)]
    elif target["target"] == "pull-request":
        failure["head_quiet_minutes"] = int(
            minutes_since(target["pushed"], now)) if target["pushed"] else None
        failure["ci_fixes_today"] = len(
            [t for t in target["ci_fixes"] if minutes_since(t, now) < 1440])
    return failure


def flake_candidate(flake, cutoff, now):
    """Whether a flake is worth a fix-flake pull request, its head commit's
    comments aside."""
    return ((flake["on_main"] or len(flake["branches"]) > 1) and
            minutes_since(flake["latest"], now) < FLAKE_DAYS * 1440 and
            flake["latest"] > (cutoff or ""))


def pick_flake(ci, now):
    return next((flake for flake in ci["flakes"]
                 if flake_candidate(flake, ci["flake_cutoff"], now) and
                 flake.get("answered") == []), None)


def summary(step):
    return {key: step.get(key) for key in ("action", "pr", "reason")}


def fix_ci(target, ci, step, now):
    failure = failure_of(target, ci, now)
    where = ("main" if target["target"] == "main" else
             f"#{target['pr']} ({target['branch']})")
    jobs = ", ".join(sorted({f["job"] for f in failure["failed"]
                             if f["kind"] != "verdict"}))
    return {"action": "fix-ci", "pr": target["pr"],
            "reason": f"{target['workflow']} fails on {where}, attempt "
            f"{target['attempt']}: {jobs} (cause: {failure['cause']})",
            "failure": failure, "step": summary(step)}


def merge_wait(target, step):
    """Why a pull request's fix-ci waits for a merge, or None: a push to a
    pull request that conflicts runs no CI, so the step's merge
    (next_step.py's "merge") comes first, and a merge left to the owner
    ("merges_left") holds its own pull request's fix-ci."""
    if target["target"] == "main":
        return None
    if step.get("merge"):
        return f"#{step['pr']}'s merge comes first"
    if target["pr"] in step.get("merges_left", ()):
        return "it needs a merge, which is left to the owner"
    return None


def decide(ci, step, now):
    """next_step.py's step with the CI failures in: fix-ci before anything
    but a merge, which only main's fix-ci comes before, and which lists its
    own pull request's failure ("also"); while main fails and waits, no new
    pull request (the step's own, or a fix-flake) starts from it; fix-flake
    only when the step is none or implement."""
    if not ci:
        return step
    waiting = []
    result = folded = None
    main_red = bool(ci["main"] and ci["main"]["red"])
    for target in ([ci["main"]] if main_red else []) + ci["pulls"]:
        own = wait_reason(target, ci, now)
        why = own or merge_wait(target, step)
        if not own and step.get("merge") and target["pr"] == step["pr"]:
            folded = fix_ci(target, ci, step, now)
            why += ", and lists this failure"
        if not why:
            result = fix_ci(target, ci, step, now)
            break
        waiting.append({"target": target["target"], "pr": target["pr"],
                        "run": target["run"], "why": why})
    rerunning = next((t for t in ci["pulls"] if t["pr"] == step.get("pr")
                      and step.get("pr") is not None and
                      rerun_coming(t, now)), None)
    if (result is None and rerunning and step["action"] == "fix" and
            not step.get("merge") and
            (step.get("ci") or {}).get("state") == "failure"):
        result = {"action": "none", "pr": step["pr"],
                  "reason": f"#{step['pr']}: {rerun_coming(rerunning, now)}",
                  "step": summary(step)}
    if result is None and main_failing(ci) and step.get("pr") is None:
        why = (waiting[0]["why"] if main_red else "it runs again after "
               "failing")
        result = {"action": "none", "pr": None,
                  "reason": f"CI fails on main ({why}): no new pull request "
                  "starts from it", "step": summary(step)}
    if result is None:
        result = dict(step)
        if folded:
            result["reason"] += ((", and " if step.get("also") else
                                  "; also: ") + folded["reason"])
            result["also"] = step.get("also", []) + [folded["reason"]]
            result["failure"] = folded["failure"]
        flake = pick_flake(ci, now)
        if (flake and step["action"] in ("none", "implement") and
                not ci["fix_flake_open"]):
            where = ("main" if flake["on_main"] else
                     ", ".join(flake["branches"]))
            result = {"action": "fix-flake", "pr": None,
                      "reason": f"{', '.join(flake['jobs'])} failed at "
                      f"\"{flake['step']}\" and passed on a rerun, in "
                      f"{flake['count']} run(s) of the last {FLAKE_DAYS} "
                      f"days ({where})", "flake": flake,
                      "fix_branch": FIX_FLAKE_PREFIX + flake["head"][:7],
                      "step": summary(step)}
    if waiting:
        result["ci_waiting"] = waiting
    if ci["errors"]:
        result["ci_errors"] = ci["errors"]
        result["reason"] = (result.get("reason") or "") + (
            f"; the CI scan could not read {len(ci['errors'])} thing(s), "
            "so a CI failure there goes unseen")
    return result

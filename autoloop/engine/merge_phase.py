#!/usr/bin/env python3
"""Merges a phase of an approved design, so that the next one can start.

The owner approved the design with all of its phases (designs.py), and said
on 2026-12-30 that the automation may merge them. A phase's pull request is
merged when the review loop would leave it to the owner to merge
(review_step.WAITS_FOR_MERGE: the review agent's LGTM is on the head, CI is
green, the benchmark lets it go on, nothing is unanswered) and every check on
the head has passed, but for the jobs of a benchmark run that a later full one
replaced (replaced()). All else stays the owner's:
- a design, a correction of one, and every pull request that is no phase;
- a phase that changes a PROTECTED path, what every agent loads
  (AGENT_FILES) or the checks that judge it (project.CI_GATE), or that
  leaves what the owner approved (designs.departs). A pull request's CI runs
  its own copy of that check, so main's copy looks again here;
- a phase with a point that the reviewer left for the owner, or with a post
  of the owner's that came after the LGTM or was answered only after it: an
  answer without a new review does not take the owner's word back;
- a draft, and every phase while the variable AUTO_MERGE_PHASES is `off`.

It runs in the Record job, which no agent's output reaches as code, with that
job's own token. GitHub starts no workflow for what that token pushes, so
this starts main's CI, without which no phase starts, and does so again on a
later run when main's newest commit still has none. The end of a run that the
token started wakes nothing either: ci.yml does that itself (restart.py
main-ci), and what rerun.yml does for a failed run is done here (repeat()).

Usage:
  merge_phase.py
"""

import base64
import datetime
import os
import re
import subprocess
import sys

import coordinator
import designs
import loop_paths
from gh_rest import Rest, RestError

loop_paths.include(loop_paths.REVIEW, loop_paths.PROJECT)
import ci_failures  # noqa: E402
import project  # noqa: E402
import review_step  # noqa: E402
import routine_fire  # noqa: E402

REPOSITORY = coordinator.REPOSITORY
FINE = ("success", "skipped", "neutral")
# GitHub starts a push's own CI within seconds.
GRACE = datetime.timedelta(minutes=5)
# What Claude Code loads from the checkout before an agent's first step, or
# from any folder it works in: settings, whose hooks are commands that run
# beside its token, the servers it starts, and skills (.agents holds the same
# ones). CLAUDE.md is left out: a phase keeps it up to date, and it is text
# that the reviewer reads.
AGENT_FILES = re.compile(r"(^|/)(\.claude|\.agents)(/|$)"
                         r"|(^|/)(\.mcp|\.claude)\.json$")
RERUN = os.path.join(coordinator.ROOT, "scripts", "rerun_unacquired_jobs.sh")


def document(rest, base, path, commit):
    """The text of a file at a commit or on a branch."""
    data = rest.get(f"{base}/contents/{path}?ref={commit}")
    return base64.b64decode(data["content"]).decode()


def owner_spoke(state):
    """Whether the owner's last post came after the LGTM on the head, or was
    answered only after it, so that no review saw the answer."""
    lgtm = state["reviews"][-1]["time"]
    owner = max((when for when, who in state["posts"] if who == "owner"),
                default=None)
    return bool(owner) and not any(
        who == "implementation" and owner < when < lgtm
        for when, who in state["posts"])


def replaced(rest, base, state):
    """The head's checks that say nothing any more, each with its run: the
    jobs of its older benchmark runs, once a later full run passed. GitHub
    keeps them red on the commit, such as the Report of a run with another
    verdict, or a Measure job that no runner took. A job in which a step
    failed or ran out of time still counts, but for the Report: the head's
    server may have crashed or hung there, which a later pass does not
    disprove. The fix agent looks into such a job (ci_failures.py)."""
    benchmark, found = state["benchmark"], {}
    if benchmark["status"] != "pass":
        return found
    for run in rest.get_all(f"{base}/actions/runs?head_sha={state['head']}",
                            key="workflow_runs"):
        if (run["path"] != review_step.BENCHMARK_WORKFLOW or
                run["status"] != "completed" or
                run["id"] >= benchmark["run"]):
            continue
        jobs = rest.get_all(f"{base}/actions/runs/{run['id']}/jobs",
                            key="jobs")
        late = ci_failures.timeouts(jobs, lambda job: rest.get_all(
            f"{base}/check-runs/{job}/annotations"))
        failed = {failure["id"] for failure in ci_failures.failures(
            jobs, True, late) if failure["kind"] == "step" and
            failure["job"] != "Report"}
        # A job and its check have one id. The verdict's check is no job, and
        # a later run's may be listed here too.
        found.update({job["id"]: run["id"] for job in jobs
                      if job["id"] not in failed and
                      job["name"] != ci_failures.VERDICT_CHECK})
    return found


def left_to_the_owner(rest, pull, approved, now, repository=REPOSITORY):
    """Why this pull request is not merged now, or None when it is. `approved`
    is main's designs."""
    branch, number = pull["head"]["ref"], pull["number"]
    phase = designs.phase_of(branch)
    design = approved.get(phase[0]) if phase else None
    if (not design or design["problems"] or
            phase[1] not in [one["number"] for one in design["phases"]]):
        return "it is no phase of an approved design"
    base = f"repos/{repository}"
    names = review_step.changed_names(
        rest.get_all(f"{base}/pulls/{number}/files"))
    if designs.is_design(branch, names):
        return "a correction of the design is the owner's to approve"
    judges = coordinator.protected_paths(names) or sorted(
        {name for name in names if AGENT_FILES.search(name) or
         name.startswith(project.CI_GATE) and name not in project.CI_CASES})
    if judges:
        return f"it changes {', '.join(judges)}"
    path = f"{designs.FOLDER}/{phase[0]}.md"
    wrong = designs.departs(phase, names, *(
        document(rest, base, path, commit)
        for commit in ("main", pull["head"]["sha"])))
    if wrong:
        return "; ".join(wrong)
    state = review_step.pr_state(rest, repository, number, review_step.ROOT)
    if state["draft"]:
        return "it is a draft"
    if state["head"] != pull["head"]["sha"]:
        return "it has a new commit"
    _, reason, _ = review_step.decide_pr(state, now)
    if reason != review_step.WAITS_FOR_MERGE:
        return reason
    if owner_spoke(state):
        return "the owner commented, and no LGTM came after the answer"
    if state["left"]:
        return "the reviewer left a point for the owner"
    checks = rest.get_all(f"{base}/commits/{state['head']}/check-runs",
                          key="check_runs")
    red = [check for check in checks if check["conclusion"] not in FINE]
    old = replaced(rest, base, state) if red else {}
    wrong = sorted({check["name"] for check in red if check["id"] not in old})
    if wrong or not checks:
        return f"not passed: {', '.join(wrong) or 'no check ran'}"
    for run in sorted({old[check["id"]] for check in red}):
        print(f"#{number}: benchmark run {run}'s red checks do not count: run "
              f"{state['benchmark']['run']} passed later on the same commit")
    # GitHub calls it unstable for a red check, a replaced one too, and for
    # a commit status that did not pass.
    if state["mergeable_state"] == "unstable" and red:
        wrong = sorted(one["context"] for one in rest.get(
            f"{base}/commits/{state['head']}/status")["statuses"]
            if one["state"] != "success")
        return f"not passed: {', '.join(wrong)}" if wrong else None
    if state["mergeable_state"] != "clean":
        return f"GitHub calls it {state['mergeable_state']}"
    return None


def ci_for_main(rest, now, merged=False, repository=REPOSITORY):
    """What main's CI needs from here: `run`, a first run of its newest
    commit; the finished run of this token's for repeat() to look at; or
    None."""
    if merged:
        return "run"
    base = f"repos/{repository}"
    head = rest.get(f"{base}/commits/main")
    runs = [run for run in rest.get(
        f"{base}/actions/workflows/ci.yml/runs?head_sha={head['sha']}"
        "&per_page=30")["workflow_runs"] if ci_failures.on_main(run)]
    if not runs:
        at = review_step.parse_time(head["commit"]["committer"]["date"])
        return "run" if now - at > GRACE else None
    run = max(runs, key=ci_failures.newest)
    if (run["event"] == "workflow_dispatch" and
            run["conclusion"] not in (None, "success")):
        return run
    return None


def gh(*arguments):
    subprocess.run(["gh", *arguments], check=True)


def repeat(rest, run, now, repository=REPOSITORY):
    """What rerun.yml does for a run that did not pass, which the end of this
    token's run does not start. The script repeats jobs that no runner took.
    Else a first attempt's failed jobs run once more when that can pass, a
    job that ran out of time too, to see whether they are a flake."""
    if run["conclusion"] == "failure":
        subprocess.run([RERUN, str(run["id"])], check=True)
    # A dispatched run is never waited for, so there is nothing to sleep for.
    found = routine_fire.decide_run(rest, repository, run, lambda: now, None)
    print(f"main's CI run {run['id']}: {found['why']}")
    if found["do"] == "rerun":
        routine_fire.rerun(repository, run["id"], subprocess.run)


def main(now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    rest, merged = Rest(), False
    pulls = rest.get_all(f"repos/{REPOSITORY}/pulls?state=open&base=main")
    approved = designs.load()
    for pull in pulls:
        if (not pull["head"]["ref"].startswith(designs.PHASE_PREFIX) or
                (pull["head"].get("repo") or {}).get("full_name") !=
                REPOSITORY):
            continue
        number, head = pull["number"], pull["head"]["sha"]
        if os.environ.get("AUTO_MERGE_PHASES", "") == "off":
            print(f"#{number}: AUTO_MERGE_PHASES is off")
            continue
        try:
            why = left_to_the_owner(rest, pull, approved, now)
        except (RestError, KeyError, TypeError, ValueError) as error:
            why = f"error: reading it: {error}"
        if why:
            print(f"#{number}: {why}")
            continue
        try:
            # GitHub refuses it when the head moved since.
            gh("api", "-X", "PUT", f"repos/{REPOSITORY}/pulls/{number}/merge",
               "-f", "merge_method=squash", "-f", f"sha={head}", "--silent")
        except subprocess.CalledProcessError as error:
            print(f"::warning::GitHub did not merge #{number} (gh ended with "
                  f"{error.returncode})")
            continue
        merged = True
        print(f"::notice title=Merged a phase::#{number} at {head[:7]}: the "
              "review agent's LGTM is on it, every check that counts passed, "
              "and the owner approved its design")
        break                       # The next one is tested with it first.
    needed = ci_for_main(rest, now, merged)
    if needed == "run":
        gh("workflow", "run", "ci.yml", "--ref", "main")
    elif needed:
        repeat(rest, needed, now)
    return 0


if __name__ == "__main__":
    sys.exit(main())

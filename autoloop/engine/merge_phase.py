#!/usr/bin/env python3
"""Merges a phase of an approved design, so that the next one can start.

The owner approved the design with all of its phases (designs.py), and said
on 2026-12-30 that the automation may merge them. A phase's pull request is
merged when the review loop would leave it to the owner to merge
(review_step.WAITS_FOR_MERGE: the review agent's LGTM is on the head, CI is
green, the benchmark lets it go on, nothing is unanswered) and every check on
the head has passed. All else stays the owner's: a design, a correction of
one, what changes a PROTECTED path, and every pull request that is no phase.
The variable AUTO_MERGE_PHASES at `off` leaves the phases to them too, and so
does a comment of theirs until it is answered, or a change back to draft.

It runs in the Record job, which no agent's output reaches as code, with that
job's own token. GitHub starts no workflow for what that token pushes, so
this starts main's CI, without which no phase starts, and does so again on a
later run when main's newest commit still has none. The end of a run that the
token started wakes nothing either: ci.yml does that itself (restart.py
main-ci), and a job of it that no runner took is repeated here.

Usage:
  merge_phase.py
"""

import datetime
import os
import subprocess
import sys

import coordinator
import designs
import loop_paths
from gh_rest import Rest, RestError

loop_paths.include(loop_paths.REVIEW)
import ci_failures  # noqa: E402
import review_step  # noqa: E402

REPOSITORY = coordinator.REPOSITORY
FINE = ("success", "skipped", "neutral")
# GitHub starts a push's own CI within seconds.
GRACE = datetime.timedelta(minutes=5)
RERUN = os.path.join(coordinator.ROOT, "scripts", "rerun_unacquired_jobs.sh")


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
    names = [file["filename"] for file in
             rest.get_all(f"{base}/pulls/{number}/files")]
    if designs.is_design(branch, names):
        return "a correction of the design is the owner's to approve"
    _, _, protected = coordinator.pull_facts(rest, repository, number)
    if protected:
        return f"it changes {', '.join(protected)}"
    state = review_step.pr_state(rest, repository, number, review_step.ROOT)
    if state["draft"]:
        return "it is a draft"
    if state["head"] != pull["head"]["sha"]:
        return "it has a new commit"
    _, reason, _ = review_step.decide_pr(state, now)
    if reason != review_step.WAITS_FOR_MERGE:
        return reason
    checks = rest.get_all(f"{base}/commits/{state['head']}/check-runs",
                          key="check_runs")
    wrong = sorted({check["name"] for check in checks
                    if check["conclusion"] not in FINE})
    if wrong or not checks:
        return f"not passed: {', '.join(wrong) or 'no check ran'}"
    if state["mergeable_state"] != "clean":
        return f"GitHub calls it {state['mergeable_state']}"
    return None


def ci_for_main(rest, now, merged=False, repository=REPOSITORY):
    """What main's CI needs from here: `run`, a first run of its newest
    commit; the id of a run of this token's to repeat jobs of, which is up
    to rerun_unacquired_jobs.sh; or None."""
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
    if run["event"] == "workflow_dispatch" and run["conclusion"] == "failure":
        return run["id"]
    return None


def gh(*arguments):
    subprocess.run(["gh", *arguments], check=True)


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
        except (RestError, KeyError) as error:
            why = f"error: reading it: {error}"
        if why:
            print(f"#{number}: {why}")
            continue
        # GitHub refuses it when the head moved since.
        gh("api", "-X", "PUT", f"repos/{REPOSITORY}/pulls/{number}/merge",
           "-f", "merge_method=squash", "-f", f"sha={head}", "--silent")
        merged = True
        print(f"::notice title=Merged a phase::#{number} at {head[:7]}: the "
              "review agent's LGTM and every check are on it, and the owner "
              "approved its design")
        break                       # The next one is tested with it first.
    needed = ci_for_main(rest, now, merged)
    if needed == "run":
        gh("workflow", "run", "ci.yml", "--ref", "main")
    elif needed:
        subprocess.run([RERUN, str(needed)], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

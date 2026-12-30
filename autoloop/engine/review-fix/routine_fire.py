#!/usr/bin/env python3
"""Starts the cloud routine (README.md) when something it answers happens,
for rerun.yml and routine-fire.yml, and repeats what rerun.yml cannot.

  decide RUN_ID  rerun.yml, for a finished ci or benchmark run: reads it
                 and, when the routine should start for it, writes
                 fire=true and text=<payload> to GITHUB_OUTPUT:
    - a run that failed at attempt 1 with no failure a rerun repeats
      (ci_failures.DETERMINISTIC_STEPS) has its failed jobs rerun once
      instead, to see whether they are a flake. A job that ran out of
      time is one such failure, though its run ends "cancelled"; any
      other cancelled run (the owner's cancel, or a newer push's) says
      nothing;
    - jobs no runner took, or whose runner GitHub lost, are
      rerun_unacquired_jobs.sh's, and the benchmark's verdict is
      next_step.py's: neither fires;
    - any other failure fires "ci-failure" when ci_failures.py would fix it
      now: the run is the latest of main's head, or of an open pull
      request's from this repository. A pull request the automation does
      not drive is left alone as a draft, and first waits here until its
      head has been quiet for ci_failures.QUIET_MINUTES;
    - a passing run fires "gate-passed" when it completes the gate of an
      open pull request the automation drives (ci_failures.driven) on its
      head, as next_step.py's benchmark state sees it: its latest ci run
      has passed, and so has the benchmark run the benchmark comment names
      for the head (a run dispatched from main for it included), with a
      verdict in GATE_VERDICTS, unless only docs changed and no benchmark
      is needed. So the review or the final check starts without waiting
      for the schedule. An incomplete verdict passes the run but not the
      gate: next_step.py dispatches a full run on its schedule;
    - a passing ci run of main after a failing one fires "ci-failure" for
      the first pull request that main's failure held back and that is now
      due a fix;
    - a run on the head of a pull request the automation drives that fires
      none of these fires "conflict", as main-moved does, when one of them
      needs a merge.
  post           routine-fire.yml, for a review, a comment, a label, or a
                 change from draft to ready for review on a pull request
                 the automation drives (GITHUB_EVENT_NAME and
                 GITHUB_EVENT_PATH): fires "pr-event" for the owner's side's
                 untagged post, for a review agent's round or final check
                 that leaves fixes, for the OPT_IN_LABEL label, and for the
                 change to ready ("ready": the fix agent's turn
                 is done, or the owner's draft is ready, so the review is
                 due). A post waits POST_WAIT_SECONDS first, and fires only
                 if no newer post on the pull request fires, so a review and
                 its inline comments start one run. The change to ready
                 waits as long, so the runs of a push just before it start,
                 and fires only if the pull request is still ready, no post
                 that fires came less than POST_WAIT_SECONDS before it or
                 after it (that post's run starts after the change, and
                 reads it from GitHub: ready_post), and no ci or benchmark
                 run is running on its head: when one is, decide's
                 gate-passed fires at its end. The change back to draft
                 fires nothing: the review agent makes it in a run that
                 already took its step.
  main-moved SHA routine-fire.yml, for a push to main: waits
                 POST_WAIT_SECONDS, so a burst of merges starts one run and
                 GitHub has time to work out the pull requests'
                 mergeability, and does nothing if main has moved on from
                 SHA (the newer push's job decides). Then it reads each open
                 pull request next_step.py handles (ci_failures.driven),
                 asking again while GitHub has not said whether it
                 conflicts (review_step.MERGEABLE_TRIES), and fires "conflict"
                 once, for the first that needs a merge the agent makes: it
                 conflicts with its base, drafts included, its base
                 branch's pull request merged, or main changed a definition
                 that an improvement changes. One fire, not one per pull
                 request: the routine takes its step from next_step.py,
                 which puts a merge before every other step, and fires
                 seconds apart would race the routine's log, which has no
                 lock, and could start two agents on one branch. The others
                 follow one at a time: the merge's push runs CI on its pull
                 request, and when that run ends with nothing else to fire,
                 decide fires "conflict" for the next one.
  repeat         automation.yml's Record job: repeats the failed jobs of a
                 benchmark run that the loop dispatched, when rerun.yml
                 would have (ci_failures.repeat_coming). GitHub does not
                 tell rerun.yml that such a run ended.
  fire           posts TEXT to the routine at ROUTINE_FIRE_URL with
                 ROUTINE_FIRE_TOKEN; without them it only says so.

The payload is built only from numbers, a commit SHA, fixed words, and a
branch name that matches BRANCH, and fire checks it against PAYLOAD again:
the routine reads it as untrusted input, and only as a hint. Nothing here
prints the token, the URL, or the session the routine starts, and a
redirect is never followed, so the token goes nowhere else.

Environment: GITHUB_REPOSITORY, GH_TOKEN (for gh), GITHUB_OUTPUT. With
DRY_RUN=1, decide, post, main-moved, and repeat say what they would do and
do it not: no rerun, no wait, no outputs. With ROUTINE_FIRE_SET=false (the
workflows' secrets, or their ROUTINE_FIRE_ENABLED variable, are not set, so
fire starts nothing), they skip their waits. Until the owner sets that
variable to true, routine-fire.yml's jobs do not run, and rerun.yml's runs
only to rerun.

Usage: routine_fire.py decide RUN_ID | routine_fire.py main-moved SHA |
routine_fire.py post | routine_fire.py repeat | routine_fire.py fire
"""

import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.PROJECT)
import ci_failures  # noqa: E402
import project  # noqa: E402
import review_step  # noqa: E402
from gh_rest import Rest, RestError  # noqa: E402

REPOSITORY = project.REPOSITORY
BRANCH = r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}"
PAYLOAD = re.compile(r"((ci-failure|gate-passed) run \d{1,20} attempt "
                     r"\d{1,3} workflow (ci|benchmark)|pr-event pr \d{1,10} "
                     r"event (review|comment|labeled|ready)|"
                     r"conflict pr \d{1,10})"
                     rf" head [0-9a-f]{{40}}( branch {BRANCH})?")
SHA = re.compile(r"[0-9a-f]{40}")
FIRE_URL = re.compile(r"https://api\.anthropic\.com/v1/claude_code/routines/"
                      r"[A-Za-z0-9_-]{1,100}/fire")
FIRE_HEADERS = {"anthropic-version": "2023-06-01",
                "anthropic-beta": "experimental-cc-routine-2026-04-01",
                "Content-Type": "application/json"}
MAX_RETRY_WAIT = 120
# Who may start the routine with a post: the owner, and collaborators.
OWNER_SIDE = review_step.TRUSTED
# In a review a routine run posts: that run takes the next step itself.
ROUTINE_MARKER = "<!-- auto-research:routine -->"
# The review loop's table comment, which says nothing new.
TABLE_MARKER = "<!-- auto-research:review-loop -->"
POST_WAIT_SECONDS = 120
# The benchmark verdicts that meet the gate: those benchmark.yml's Report
# job passed on before it passed on incomplete too (2026-12-04), so the
# gate fires as it did then. none (a narrowed run) is one.
GATE_VERDICTS = frozenset({"pass", "pass-partial", "none"})
POST_EVENTS = {"issue_comment": "issue-comment",
               "pull_request_review": "review",
               "pull_request_review_comment": "review-comment"}


def safe_branch(branch):
    return bool(branch and re.fullmatch(BRANCH, branch)) and (
        ".." not in branch)


def payload(kind, run_id, attempt, workflow, head, branch):
    text = (f"{kind} run {int(run_id)} attempt {int(attempt or 1)} workflow "
            f"{workflow} head {head}")
    return checked(text, branch, f"run {run_id}")


def checked(text, branch, what):
    if safe_branch(branch):
        text += f" branch {branch}"
    if not PAYLOAD.fullmatch(text):
        raise RestError(f"{what} has an unexpected head SHA")
    return text


def target_payload(target):
    """A ci-failure payload for one of ci_failures.py's targets."""
    return payload("ci-failure", target["run"], target["attempt"],
                   target["workflow"], target["head"], target["branch"])


def outcome(do, why, text=None):
    return {"do": do, "why": why, **({"text": text} if text else {})}


def find_target(ci, run_id):
    main = ci["main"]
    targets = ([main] if main and main["red"] else []) + ci["pulls"]
    return next((t for t in targets if t["run"] == run_id), None)


def fire_when_due(rest, repository, run, clock, sleep):
    """The run's failure as ci_failures.py sees it, after a wait for a
    pull request's head to be quiet."""
    base = f"repos/{repository}"
    for look in (1, 2):
        pulls = rest.get_all(f"{base}/pulls?state=open")
        ci = ci_failures.gather(rest, repository, pulls, now=clock(),
                                flakes=False)
        target = find_target(ci, run["id"])
        if ci["errors"] and not target:
            raise RestError("; ".join(ci["errors"]))
        if not target:
            return outcome("nothing", "it is not the latest failing run of "
                           "main or of an open pull request from this "
                           "repository")
        left = ci_failures.quiet_left(target, clock())
        if look == 1 and left > 0 and not target.get("draft"):
            sleep(int(left * 60) + 30)
            continue
        why = ci_failures.wait_reason(target, ci, clock())
        if why:
            return outcome("nothing", why)
        where = "main" if target["pr"] is None else f"#{target['pr']}"
        return outcome("fire", f"CI fails on {where}",
                       target_payload(target))
    raise AssertionError("unreachable")


def passed(rest, repository, run, clock):
    """What a passing run fires, if anything."""
    if run.get("event") == "push":
        return recovered(rest, repository, run, clock)
    return gate(rest, repository, run)


def head_comment(rest, base, pull):
    """The benchmark comment on the pull request when it names a run for
    the pull request's head, else None."""
    comment = review_step.benchmark_comment(
        rest.get_all(f"{base}/issues/{pull['number']}/comments"))
    if comment and comment["run"] and review_step.same_commit(
            comment["head"], pull["head"]["sha"]):
        return comment
    return None


def docs_only(rest, base, number):
    """Whether the pull request changes only docs, as next_step.py checks:
    then no benchmark is needed."""
    files = rest.get_all(f"{base}/pulls/{number}/files")
    names = [f["filename"] for f in files] + [
        f["previous_filename"] for f in files if f.get("previous_filename")]
    return review_step.only_docs(names, review_step.ROOT)


def gate_pull(rest, repository, run):
    """The open pull request the automation drives whose head the run
    measured, with its benchmark comment for the head when it was read, or
    why there is none. A pull request's own run is on its head. A
    dispatched benchmark run is on main's commit, and its name
    (benchmark.yml's run-name, "Benchmark pull request #N") says which pull
    request it is for but not which head it measured: the benchmark
    comment, which its Report job posts before the run ends, says both."""
    base = f"repos/{repository}"
    if run.get("event") == "workflow_dispatch":
        if (run.get("path") != ci_failures.BENCHMARK_WORKFLOW or
                run.get("head_branch") != "main"):
            return "it passed"
        for pull in rest.get_all(f"{base}/pulls?state=open"):
            if not ci_failures.driven(pull, repository):
                continue
            comment = head_comment(rest, base, pull)
            if comment and comment["run"] == run["id"]:
                return pull, comment
        return ("no open pull request's benchmark comment names it for "
                "the pull request's head")
    if run.get("event") != "pull_request":
        return "it passed"
    branch = run.get("head_branch") or ""
    owner = repository.split("/")[0]
    pulls = rest.get_all(f"{base}/pulls?state=open&head={owner}:"
                         f"{urllib.parse.quote(branch, safe='/')}")
    pull = next((p for p in pulls if p["head"]["ref"] == branch), None)
    if not pull:
        return "no open pull request has its branch"
    if (pull["head"].get("repo") or {}).get("full_name") != repository:
        return "a fork's pull request"
    if not ci_failures.driven(pull, repository):
        return "it passed"
    if pull["head"]["sha"] != run["head_sha"]:
        return "the branch has moved on"
    return pull, None


def gate_benchmark(rest, base, pull, run, runs, comment):
    """The benchmark run that judges the pull request's head: a benchmark
    run still going on the head comes first (one benchmark.yml skips, off
    auto/, ends at once and measures nothing), then the run the benchmark
    comment names for the head, with that comment. None when only docs
    changed (no benchmark is needed); a string says why the gate is not met
    yet.

    It is not review_step.benchmark_state's choice: that one waits for the
    head's pull_request run and for a dispatch from main for this pull
    request (which is not on the head), and takes the comment's run only
    when it is one of those two. Here any benchmark run going on the head
    holds the fire, and the comment's run counts when it is a benchmark
    run. A fire only starts the routine, and next_step.py decides the step,
    so a fire this lets through that benchmark_state would not starts a run
    that waits or dispatches a new benchmark."""
    if docs_only(rest, base, pull["number"]):
        return None
    if any(r.get("path") == ci_failures.BENCHMARK_WORKFLOW and
           r.get("status") in review_step.RUNNING for r in runs):
        return "a benchmark run is still going on the head"
    comment = comment or head_comment(rest, base, pull)
    if not comment:
        return "the benchmark comment names no run for the head"
    if comment["run"] == run["id"]:
        return run, comment
    named = rest.get(f"{base}/actions/runs/{comment['run']}")
    if named.get("path") != ci_failures.BENCHMARK_WORKFLOW:
        return "the benchmark comment names a run of another workflow"
    return named, comment


def gate(rest, repository, run):
    """A passing run fires once it completes the gate of an open pull
    request the automation drives, on its head: the latest ci run there
    passed, and so did the benchmark run gate_benchmark finds, with a
    verdict in GATE_VERDICTS (review_step.comment_verdict reads it as
    next_step.py does), unless only docs changed. The one of the two that
    finished last fires."""
    base = f"repos/{repository}"
    found = gate_pull(rest, repository, run)
    if isinstance(found, str):
        return outcome("nothing", found)
    pull, comment = found
    head, branch = pull["head"]["sha"], pull["head"]["ref"]
    runs = rest.get_all(f"{base}/actions/runs?head_sha={head}",
                        key="workflow_runs")
    ci = ci_failures.latest(runs, ci_failures.CI_WORKFLOW, "pull_request",
                            branch)
    found = gate_benchmark(rest, base, pull, run, runs, comment)
    if isinstance(found, str):
        return outcome("nothing", found)
    benchmark, comment = found or (None, None)
    if not ci:
        return outcome("nothing", "no ci run on the head")
    if run["path"] == ci_failures.CI_WORKFLOW:
        if run["id"] != ci["id"]:
            return outcome("nothing", "a newer ci run judges the head")
    elif not benchmark:
        return outcome("nothing", "only docs changed, so no benchmark is "
                       "needed: the ci run fires")
    elif run["id"] != benchmark["id"]:
        return outcome("nothing", "the benchmark comment names another run "
                       "for the head")
    for each in (r for r in (ci, benchmark) if r):
        if each["status"] != "completed" or each["conclusion"] != "success":
            return outcome("nothing", f"{ci_failures.WORKFLOWS[each['path']]}"
                           " has not passed on the head")
    if benchmark:
        _, status = review_step.comment_verdict(rest, repository, comment)
        if status not in GATE_VERDICTS:
            return outcome("nothing",
                           f"the benchmark verdict on the head is {status}")
    last = max((r for r in (ci, benchmark) if r),
               key=lambda r: (r.get("updated_at") or "", r["id"]))
    if last["id"] != run["id"]:
        return outcome("nothing", "the other workflow's run fires")
    return outcome("fire", f"#{pull['number']} passes its gate", payload(
        "gate-passed", run["id"], run.get("run_attempt"),
        ci_failures.WORKFLOWS[run["path"]], head, branch))


def recovered(rest, repository, run, clock):
    """A passing ci run of main, after a failing one, fires for the first
    pull request that main's failure held back (ci_failures.covered) and
    is now due a fix: its own run still fails, and only a merge of main
    brings the fix in."""
    base = f"repos/{repository}"
    if run["path"] != ci_failures.CI_WORKFLOW or run.get(
            "head_branch") != "main":
        return outcome("nothing", "it passed")
    runs = rest.get(f"{base}/actions/workflows/ci.yml/runs?branch=main"
                    "&per_page=30")["workflow_runs"]
    before = sorted((r for r in runs if ci_failures.on_main(r) and
                     ci_failures.newest(r) < ci_failures.newest(run) and
                     r.get("status") == "completed"),
                    key=ci_failures.newest, reverse=True)
    # The newest finished run before it that says something: a cancelled
    # one does only when a job ran out of time.
    scan = ci_failures.Scan(rest, repository)
    failed_before = False
    for each in before:
        red = scan.red(each)
        if red is None:
            raise RestError("; ".join(scan.errors))
        if red or each.get("conclusion") != "cancelled":
            failed_before = red
            break
    if (run.get("run_attempt") or 1) == 1 and not failed_before:
        return outcome("nothing", "it passed")
    if not ci_failures.head_is_current(rest, base, run):
        return outcome("nothing", "main has moved on")
    pulls = rest.get_all(f"{base}/pulls?state=open")
    ci = ci_failures.gather(rest, repository, pulls, now=clock(),
                            flakes=False)
    if ci["errors"]:
        raise RestError("; ".join(ci["errors"]))
    for target in ci["pulls"]:
        if not ci_failures.wait_reason(target, ci, clock()):
            return outcome("fire", f"main passes again, and CI fails on "
                           f"#{target['pr']}", target_payload(target))
    return outcome("nothing", "main passes again, and no pull request's "
                   "failure is due a fix")


def post_fires(post, review=False):
    """Whether a post starts the routine: an untagged one, which is the
    owner's side's, or a review agent's round or final check that leaves
    fixes, unless a routine run posted it (ROUTINE_MARKER). Never a bot's,
    the fix agent's, the review loop's table, or a review agent's
    LGTM or "not ready", which leave the pull request to the owner. An
    empty review (a reply, or inline comments) fires through its
    comments."""
    user = post.get("user") or {}
    login = user.get("login") or ""
    body = post.get("body") or ""
    if (user.get("type") == "Bot" or login.endswith("[bot]") or
            post.get("author_association") not in OWNER_SIDE or
            ROUTINE_MARKER in body or TABLE_MARKER in body):
        return False
    who = review_step.poster(body, login)
    if who == "owner":
        return True
    if who != "review" or not review:
        return False
    events = review_step.review_events(
        [{**post, "commit_id": post.get("commit_id") or ""}])
    return bool(events) and (events[0]["kind"] == "round" or (
        events[0]["kind"] == "final" and not events[0]["not_ready"]))


def newest_post(rest, base, number):
    """The newest post on the pull request that starts the routine, as
    (time, kind, id), or None."""
    found = [(review["submitted_at"], "review", review["id"])
             for review in rest.get_all(f"{base}/pulls/{number}/reviews")
             if review.get("submitted_at") and post_fires(review, True)]
    for kind, path in (("issue-comment", f"issues/{number}/comments"),
                       ("review-comment", f"pulls/{number}/comments")):
        found += [(comment["created_at"], kind, comment["id"])
                  for comment in rest.get_all(f"{base}/{path}")
                  if post_fires(comment)]
    return max(found, default=None)


def not_driven(pull, repository):
    """Why the automation does not drive the pull request, or None."""
    if pull.get("state") != "open":
        return "the pull request is not open"
    if (pull["head"].get("repo") or {}).get("full_name") != repository:
        return "a fork's pull request"
    if not ci_failures.driven(pull, repository):
        return ("the automation does not drive it (not auto/, no "
                f"{ci_failures.OPT_IN_LABEL} label)")
    return None


def ready_post(rest, base, number, changed):
    """Whether a post that fires (newest_post) starts its run after the
    change to ready at changed (a GitHub time): it came less than
    POST_WAIT_SECONDS before the change, or after it. Its run reads the
    change from GitHub, so the change fires nothing of its own."""
    newest = newest_post(rest, base, number)
    if not newest or not changed:
        return False
    waited = datetime.timedelta(seconds=POST_WAIT_SECONDS)
    return (review_step.parse_time(newest[0]) + waited >
            review_step.parse_time(changed))


def gate_running(rest, base, head):
    """Whether a ci or benchmark run is running on head."""
    runs = rest.get_all(f"{base}/actions/runs?head_sha={head}",
                        key="workflow_runs")
    return any(run.get("path") in ci_failures.WORKFLOWS and
               run.get("status") in review_step.RUNNING for run in runs)


def decide_post(rest, repository, event_name, event, sleep=time.sleep):
    """What routine-fire.yml does for a review, a comment, a label, or a
    change from draft to ready for review."""
    base = f"repos/{repository}"
    mine = None
    if event_name == "pull_request":
        action = event.get("action")
        if action == "ready_for_review":
            number, word = event["pull_request"]["number"], "ready"
        elif action != "labeled" or (event.get("label") or {}).get(
                "name") != ci_failures.OPT_IN_LABEL:
            return outcome("nothing", "not the opt-in label, nor a change "
                           "to ready for review")
        else:
            number, word = event["pull_request"]["number"], "labeled"
    elif event_name in POST_EVENTS:
        kind = POST_EVENTS[event_name]
        post = event.get("review" if kind == "review" else "comment") or {}
        if kind == "issue-comment":
            if not (event.get("issue") or {}).get("pull_request"):
                return outcome("nothing", "a comment on an issue")
            number = event["issue"]["number"]
        else:
            number = event["pull_request"]["number"]
        if not post_fires(post, kind == "review"):
            return outcome("nothing", "a post that does not start the "
                           "routine")
        mine = (post.get("submitted_at") or post.get("created_at") or "",
                kind, post["id"])
        word = "review" if kind == "review" else "comment"
    else:
        return outcome("nothing", f"a {event_name} event")
    number = int(number)
    why = not_driven(rest.get(f"{base}/pulls/{number}"), repository)
    if why:
        return outcome("nothing", why)
    if mine:
        sleep(POST_WAIT_SECONDS)
        newest = newest_post(rest, base, number)
        if newest and newest[1:] != mine[1:] and newest > mine:
            return outcome("nothing", f"a newer post on #{number} starts "
                           "the routine")
    if word == "ready":
        sleep(POST_WAIT_SECONDS)
    pull = rest.get(f"{base}/pulls/{number}")
    why = not_driven(pull, repository)
    if why:
        return outcome("nothing", why)
    if word == "ready":
        if pull.get("draft"):
            return outcome("nothing", f"#{number} is a draft again")
        if ready_post(rest, base, number,
                      event["pull_request"].get("updated_at")):
            return outcome("nothing", f"a post on #{number} starts the "
                           "routine after the change to ready")
        if gate_running(rest, base, pull["head"]["sha"]):
            return outcome("nothing", f"CI or the benchmark runs on #{number}"
                           "'s head: its end starts the routine")
    text = f"pr-event pr {number} event {word} head {pull['head']['sha']}"
    return outcome("fire", f"#{number}: {word}", checked(
        text, pull["head"]["ref"], f"#{number}"))


def merge_scan(rest, repository, sleep):
    """The open pull requests next_step.py handles, an improvement that
    waits for its proofs included, that need a merge its fix agent makes,
    in next_step.py's order, as next_step.py checks them: one that
    conflicts with its base, drafts included, whose base branch's pull
    request merged, or whose definitions main changed too
    (review_step.merge_needed), and not one whose merge the
    agent left to the owner (review_step.MERGE_LEFT: then next_step.py's
    whole state for it decides). Also the pull requests GitHub has not said
    yet whether they conflict."""
    base = f"repos/{repository}"
    pulls = rest.get_all(f"{base}/pulls?state=open")
    order, _ = review_step.handled(pulls, repository)
    order += review_step.proving_drafts(rest, repository, pulls)
    merges, unknown = [], []
    for listed in order:
        number = int(listed["number"])
        pull = review_step.read_mergeable(rest, f"{base}/pulls/{number}", sleep)
        if not review_step.merge_needed(
                review_step.merge_state(rest, repository, pull)):
            if review_step.mergeable_unknown(pull):
                unknown.append(f"#{number}")
            continue
        comments = rest.get_all(f"{base}/issues/{number}/comments")
        if any((c.get("body") or "").startswith(review_step.MERGE_LEFT)
               for c in comments) and review_step.needs_merge(
                   review_step.pr_state(rest, repository, number,
                                      review_step.ROOT, sleep)) != "agent":
            continue
        merges.append(pull)
    return merges, unknown


def fire_merge(rest, repository, sleep):
    """Fires "conflict" for the first pull request merge_scan finds, and
    names the others."""
    merges, unknown = merge_scan(rest, repository, sleep)
    later = (f"; still unknown, for a later run: {', '.join(unknown)}"
             if unknown else "")
    if not merges:
        return outcome("nothing", "no pull request the automation drives "
                       f"needs a merge{later}")
    first = merges[0]
    number = int(first["number"])
    names = ", ".join(f"#{p['number']}" for p in merges)
    text = f"conflict pr {number} head {first['head']['sha']}"
    return outcome("fire", f"needing a merge: {names}{later}",
                   checked(text, first["head"]["ref"], f"#{number}"))


def decide_main(rest, repository, sha, sleep=time.sleep):
    """What routine-fire.yml does when main moves to sha: fire "conflict"
    for the first pull request that needs a merge (fire_merge), unless main
    has moved on."""
    base = f"repos/{repository}"
    sleep(POST_WAIT_SECONDS)
    ref = rest.get(f"{base}/git/ref/heads/{review_step.MAIN}")
    if (ref.get("object") or {}).get("sha") != sha:
        return outcome("nothing", "main has moved on: the newer push's job "
                       "decides")
    return fire_merge(rest, repository, sleep)


def driven_run(rest, repository, run):
    """Whether the run is a finished ci or benchmark run of a pull request
    the automation drives, one its agents push to, on its current head."""
    if (run.get("path") not in ci_failures.WORKFLOWS or
            run.get("status") != "completed" or
            run.get("event") != "pull_request" or
            (run.get("head_repository") or {}).get("full_name") !=
            repository or not run.get("head_branch")):
        return False
    base = f"repos/{repository}"
    branch = run["head_branch"]
    owner = repository.split("/")[0]
    pulls = rest.get_all(f"{base}/pulls?state=open&head={owner}:"
                         f"{urllib.parse.quote(branch, safe='/')}")
    return any(p["head"]["ref"] == branch and
               p["head"]["sha"] == run["head_sha"] and
               not not_driven(p, repository) for p in pulls)


def decide(rest, repository, run_id, clock=None, sleep=time.sleep):
    """What rerun.yml does for a finished run: nothing, rerun, or fire.
    When a run on a pull request the automation drives (driven_run) fires
    nothing, it fires "conflict" for the first one that needs a merge
    (fire_merge): a merge's push runs CI, so the merges a push to main
    calls for follow each other."""
    clock = clock or ci_failures.utc_now
    run = rest.get(f"repos/{repository}/actions/runs/{int(run_id)}")
    result = decide_run(rest, repository, run, clock, sleep)
    if result["do"] != "nothing" or not driven_run(rest, repository, run):
        return result
    merge = fire_merge(rest, repository, sleep)
    if merge["do"] != "fire":
        return result
    return outcome("fire", f"{result['why']}; {merge['why']}", merge["text"])


def decide_run(rest, repository, run, clock, sleep):
    """What decide does for the run itself."""
    base = f"repos/{repository}"
    if run.get("path") not in ci_failures.WORKFLOWS:
        return outcome("nothing", "not a ci or benchmark run")
    if (run.get("head_repository") or {}).get("full_name") != repository:
        return outcome("nothing", "a fork's run")
    if run.get("status") != "completed":
        return outcome("nothing", "it is running again")
    conclusion = run.get("conclusion")
    if conclusion == "success":
        return passed(rest, repository, run, clock)
    if conclusion not in ci_failures.FAILED_RUN | {"cancelled"}:
        return outcome("nothing", f"it ended {conclusion}")
    if not ci_failures.head_is_current(rest, base, run):
        return outcome("nothing", "the branch has moved on")
    attempt = run.get("run_attempt") or 1
    jobs = rest.get_all(f"{base}/actions/runs/{run['id']}/attempts/{attempt}"
                        "/jobs", key="jobs")
    timed_out = ci_failures.timeouts(jobs, lambda job: rest.get_all(
        f"{base}/check-runs/{job}/annotations"))
    failed = ci_failures.run_failures(run, jobs, timed_out)
    if not ci_failures.failed_run(run, failed):
        # The owner's cancel, or a newer push's.
        return outcome("nothing", "it was cancelled, and no job ran out of "
                       "time")
    if not ci_failures.step_failures(failed):
        return outcome("nothing", "only jobs no runner took or finished, or "
                       "the benchmark's verdict, failed")
    if attempt == 1 and ci_failures.rerun_may_fix(failed):
        return outcome("rerun", "no failed step is one a rerun repeats: "
                       "rerunning the failed jobs once")
    if run.get("event") not in ("push", "pull_request"):
        return outcome("nothing", f"a {run.get('event')} run: next_step.py "
                       "handles it")
    return fire_when_due(rest, repository, run, clock, sleep)


def rerun(repository, run_id, runner=subprocess.run):
    runner(["gh", "api", "-X", "POST", f"repos/{repository}/actions/runs/"
            f"{int(run_id)}/rerun-failed-jobs", "--silent"], check=True)


def unrepeated(rest, repository, now):
    """The benchmark runs whose failed jobs the loop has to repeat, as (pull
    request, run id, why): each open pull request's run that next_step.py
    waits for, the one its benchmark comment names, also when a later run
    ended without a comment. After STALE_HOURS next_step.py no longer waits,
    and has a new run started."""
    base = f"repos/{repository}"
    runs = rest.get(f"{base}/actions/workflows/benchmark.yml/runs"
                    "?event=workflow_dispatch&per_page=20")["workflow_runs"]
    title = re.compile(review_step.DISPATCH_TITLE.format(r"(\d{1,10})"))
    failed, running = [], set()
    for run in runs:
        name = title.fullmatch(run.get("display_title") or "")
        if not name:
            continue
        number = int(name[1])
        if run["status"] in review_step.RUNNING:
            # A dispatch from any branch is in the pull request's
            # concurrency group, where a repeat would cancel it.
            running.add(number)
        elif run["conclusion"] != "success":
            failed.append(number)
    found = []
    for number in dict.fromkeys(failed):
        if number in running:
            continue
        try:
            pull = rest.get(f"{base}/pulls/{number}")
            if pull["state"] != "open":
                continue
            head = pull["head"]["sha"]
            state = review_step.benchmark_state(
                rest, repository, number, head,
                rest.get_all(f"{base}/actions/runs?head_sha={head}",
                             key="workflow_runs"),
                runs, rest.get_all(f"{base}/issues/{number}/comments"))
        except RestError as error:
            print(f"::warning::#{number}: {error}")
            continue
        if state.get("repeat") and review_step.hours_since(
                state["started"], now) <= review_step.STALE_HOURS:
            found.append((number, state["run"], state["detail"]))
    return found


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would send the Authorization header on to where a redirect
    points; this makes a redirect an HTTPError instead."""

    def redirect_request(self, *arguments, **keywords):
        return None


def retry_wait(error):
    try:
        seconds = int(error.headers.get("Retry-After"))
    except (AttributeError, TypeError, ValueError):
        seconds = 60 if error.code == 429 else 30
    return max(1, min(seconds, MAX_RETRY_WAIT))


def fire(text, url, token, opener=None, sleep=time.sleep, say=print):
    """Starts the routine once, retrying once on 429 or a 5xx: the API has
    no idempotency key, so a request that may have arrived is not sent
    again. Returns the exit status."""
    if not url or not token:
        say("::notice::ROUTINE_FIRE_URL or ROUTINE_FIRE_TOKEN is not set: "
            "the routine is not started (see autoloop/README.md, "
            "\"Owner setup\")")
        return 0
    if not FIRE_URL.fullmatch(url):
        say("::error::ROUTINE_FIRE_URL is not a routine's fire URL")
        return 1
    if not PAYLOAD.fullmatch(text or ""):
        say("::error::The payload is not one decide, post, or main-moved "
            "builds")
        return 1
    opener = opener or urllib.request.build_opener(NoRedirect).open
    body = json.dumps({"text": text}).encode()
    for attempt in (1, 2):
        request = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Authorization": f"Bearer {token}", **FIRE_HEADERS})
        try:
            with opener(request, timeout=30) as response:
                response.read()  # names the session: never printed
            say(f"Started the routine: {text}")
            return 0
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            if status == 400:
                say("::warning::The routine refused the run (HTTP 400): it "
                    "may be paused")
                return 0
            if attempt == 1 and (status == 429 or status >= 500):
                wait = retry_wait(error)
                say(f"The routine's API answered HTTP {status}; trying "
                    f"again in {wait} s")
                sleep(wait)
                continue
            say(f"::error::The routine's API answered HTTP {status}")
            return 1
        except (urllib.error.URLError, OSError) as error:
            say("::error::Could not reach the routine's API "
                f"({type(error).__name__})")
            return 1
    return 1


def write_outputs(path, values):
    with open(path, "a") as file:
        for key, value in values.items():
            file.write(f"{key}={value}\n")


def main(argv=None, environ=None, rest=None, runner=subprocess.run,
         sleep=time.sleep, opener=None):
    argv = sys.argv[1:] if argv is None else argv
    environ = os.environ if environ is None else environ
    if argv == ["fire"]:
        return fire(environ.get("TEXT", ""), environ.get("ROUTINE_FIRE_URL"),
                    environ.get("ROUTINE_FIRE_TOKEN"), opener, sleep)
    if argv not in (["post"], ["repeat"]) and not (len(argv) == 2 and (
            (argv[0] == "decide" and argv[1].isdigit()) or
            (argv[0] == "main-moved" and SHA.fullmatch(argv[1])))):
        print(" ".join(__doc__.strip().splitlines()[-2:]), file=sys.stderr)
        return 2
    repository = environ.get("GITHUB_REPOSITORY", REPOSITORY)
    dry = environ.get("DRY_RUN") == "1"
    if dry:
        def sleep(seconds):  # noqa: F811
            print(f"Would wait {seconds} s")
    elif environ.get("ROUTINE_FIRE_SET") == "false":
        # Nothing can start the routine, so a wait would only hold a
        # runner.
        def sleep(seconds):  # noqa: F811
            print(f"Skipped a {seconds} s wait: the routine's secrets are "
                  "not set")
    what = {"post": "the event", "decide": f"run {argv[-1]}",
            "main-moved": f"main at {argv[-1][:7]}",
            "repeat": "the loop's own benchmark runs"}[argv[0]]
    try:
        if argv == ["repeat"]:
            status = 0
            for number, run, why in unrepeated(rest or Rest(), repository,
                                               ci_failures.utc_now()):
                print(f"#{number}: benchmark run {run}: {why}")
                if dry:
                    continue
                try:
                    rerun(repository, run, runner)
                except subprocess.CalledProcessError as error:
                    # The other pull requests' runs do not wait for it.
                    print(f"::error::#{number}: could not repeat benchmark "
                          f"run {run}: {error}")
                    status = 1
            return status
        if argv == ["post"]:
            with open(environ.get("GITHUB_EVENT_PATH") or "") as file:
                event = json.load(file)
            result = decide_post(rest or Rest(), repository,
                                 environ.get("GITHUB_EVENT_NAME", ""), event,
                                 sleep=sleep)
        elif argv[0] == "main-moved":
            result = decide_main(rest or Rest(), repository, argv[1],
                                 sleep=sleep)
        else:
            result = decide(rest or Rest(), repository, int(argv[1]),
                            sleep=sleep)
        print(f"{what[0].upper()}{what[1:]}: {result['do']}: {result['why']}")
        if dry:
            if result.get("text"):
                print(f"Would fire: {result['text']}")
            return 0
        if result["do"] == "rerun":
            rerun(repository, argv[1], runner)
        if result["do"] == "fire" and environ.get("GITHUB_OUTPUT"):
            write_outputs(environ["GITHUB_OUTPUT"],
                          {"fire": "true", "text": result["text"]})
    except (RestError, subprocess.CalledProcessError, KeyError, TypeError,
            ValueError, OSError) as error:
        print(f"::error::Could not decide for {what}: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

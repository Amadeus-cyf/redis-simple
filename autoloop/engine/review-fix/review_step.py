"""Read a PR's evidence, interpret review rounds and choose its next step.

The shared next_step.py routes between loops. This module handles existing
PRs and their CI or benchmark, never the choice of a new experiment.
"""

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
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.PROJECT)
import ci_failures  # noqa: E402
import designs  # noqa: E402
import project  # noqa: E402
import review_body  # noqa: E402
from gh_rest import RestError  # noqa: E402

ROOT = os.path.abspath(os.path.join(DIRECTORY, "../../.."))
REPOSITORY = project.REPOSITORY
BRANCH_PREFIX = "auto/"
# Review rounds by changed lines (additions plus deletions): 3 up to 300,
# 5 up to 1000, and MAX_ROUNDS above. With N rounds, a pull request gets at
# most N + 1 reviews and N fixes (counted()).
ROUNDS_BY_SIZE = ((300, 3), (1000, 5))
MAX_ROUNDS = 7
JUDGE_PATHS = project.JUDGE_PATHS
# What the compilers build ("built_code" in the decision). Narrower than
# the code that only_docs() asks about, which also counts what CI runs or
# reads (scripts/, .github/): a pull request that changes only scripts
# builds nothing, but still gets CI's whole matrix and a benchmark.
# Outside .claude/ and autoloop/, every path this matches is code to
# only_docs() too (next_step_test.py). Nothing builds what is under these
# two, so the script counts all of it as docs, even a .claude/tools/probe.cpp this matches.
BUILT_CODE = project.BUILT_CODE
CI_WORKFLOW = ".github/workflows/ci.yml"
BENCHMARK_WORKFLOW = ".github/workflows/benchmark.yml"
BENCHMARK_MARKER = "<!-- benchmark-workflow -->"
# benchmark.yml's run-name for a run dispatched for a pull request. The API
# does not show a run's inputs, so the name is the only sign of which pull
# request it measures. It does not say which ref was dispatched, and that
# ref's scripts measure and judge, so only a dispatch from main counts.
DISPATCH_TITLE = "Benchmark pull request #{}"
DISPATCH_BRANCH = "main"
LGTM_COMMENT = "🔍 **Review agent: LGTM**"
# On a design the reviewer is the design review agent (designs.REVIEWER).
LGTM_COMMENTS = (LGTM_COMMENT, "🧭 **Design review agent: LGTM**")
REVIEWER_TAG = r"(?:🔍 \*\*Review agent|🧭 \*\*Design review agent)\*\*"
# improve_step.BRANCH_PREFIX: the week's improvement to the agents, whose
# evaluations check for harm after the LGTM (improve_evals.py).
IMPROVE_PREFIX = "improve/"
# The week's fixes for the nits that came with an LGTM (nits.py).
NITS_PREFIX = "auto/nits-"
# Whose own nits it does not collect, so they are the owner's: its own, or
# each would bring the next, and the evaluation cases, which nobody may
# change once merged.
NITS_SKIPPED = (NITS_PREFIX, "cases/")


def next_after_lgtm(branch):
    """What an LGTM says comes next, on a pull request of `branch`."""
    return ("its evaluations come before the merge"
            if branch.startswith(IMPROVE_PREFIX) else "ready to merge")

# A run still pending this long after it started is stuck, not running.
STALE_HOURS = 12
# GitHub works out whether a pull request conflicts with its base only when
# it is asked, so the first answer after the base moves is "unknown": ask
# again.
MERGEABLE_TRIES = 5
MERGEABLE_WAIT_SECONDS = 3
MAIN = "main"
# The issue event GitHub records when it moves a pull request to another
# base itself, after deleting its base branch.
RETARGETED = "automatic_base_change_succeeded"
# How the fix agent's comment, or on a design the design agent's, starts when
# it cannot make a merge keeping both sides' intent: the merge is then the
# owner's.
MERGE_LEFT = ("🛠️ **Implementation agent** · cannot merge",
              "📐 **Design agent** · cannot merge")
# How the fix agent's comment starts when it drops (or, on a
# labeled pull request, reverts) the commit that lost an earlier head's
# gain: it spends that head's pass (passed_before).
LOST_GAIN = ("🛠️ **Implementation agent** · dropped ",
             "🛠️ **Implementation agent** · reverted ")
# How the fix agent's comment starts, before the head's short id, when it
# found no slowdown in the change behind the head's benchmark verdict: the
# head is then measured once more (measured_again).
NO_SLOWDOWN = "🛠️ **Implementation agent** · no slowdown in "
_NO_SLOWDOWN = re.compile(re.escape(NO_SLOWDOWN) + r"`?([0-9a-f]{7,40})\b")
# The comment change-eval.yml keeps with the model judge's scorecard
# (eval_change.pull_scorecard): the head it graded, and a row for each
# dimension, "⚠️" where a run flagged it. The fix agent answers the flags on
# a head once, in a comment that starts so (answers_flags).
JUDGE_BOT = "github-actions[bot]"
JUDGE_COMMENT = "<!-- change-eval -->"
_GRADED = re.compile(r"^### Change rubric on #\d+ at `([0-9a-f]{7,40})`$",
                     re.MULTILINE)
_FLAGGED = re.compile(r"^\| ([a-z]+) \|.*\| ⚠️ \d+ of \d+\b", re.MULTILINE)
_FLAGS_ANSWERED = re.compile(r"^🛠️ \*\*Implementation agent\*\* · "
                             r"flags on `?([0-9a-f]{7,40})\b")
WAITS_FOR_MERGE = "LGTM on the head: waits for the owner to merge"

FAILED = {"failure", "timed_out", "cancelled", "action_required",
          "startup_failure", "stale"}
RUNNING = {"queued", "in_progress", "waiting", "requested", "pending"}

_ROUND = re.compile("^" + REVIEWER_TAG + r" · round (\d+) of (\d+)"
                    r" · head ([0-9a-f]{7,40})(.*)")
_FINAL = re.compile("^" + REVIEWER_TAG + r" · final check"
                    r" · head ([0-9a-f]{7,40})(.*)")
_LGTM = re.compile("^" + REVIEWER_TAG +
                   r" · LGTM · head ([0-9a-f]{7,40})")
# What follows a round tag's head when the round raised no points.
_NO_POINTS = re.compile(r"^ · no points\b")
# How a round posted before that suffix existed said it, in the paragraph
# after its tag ("The new commit raises no new point.").
_NO_POINTS_TEXT = re.compile(r"\bno new points?\b", re.IGNORECASE)
# What a review body lists and checks is review_body.py's reading, the one
# review_loop.py's table uses too. A check whose status is one of these
# answered its point.
_DONE = ("verified", "accepted", "left for the owner")
# The first line of the review agent's inline comment that raises a point,
# any severity, as review_loop.py's _POINT reads it: to number a review's
# points as its table labels them (review_points()).
_POINT = re.compile("^" + REVIEWER_TAG + r" · \*\*(must-fix|should-fix|nit)"
                    r"\*\*", re.IGNORECASE)
# The first line of the review agent's inline comment that raises a point
# worth a round (auto-review.md; review_loop.py's _POINT reads the same),
# or of one posted before 2026-12-02 (`[review agent] should-fix: ...`). A
# nit's thread never holds a round: the final check lists it.
_BLOCKING_THREAD = re.compile("^(?:" + REVIEWER_TAG + r" · \*\*"
                              r"|\[review agent\] )(must-fix|should-fix)\b",
                              re.IGNORECASE)
# The review agent's reply that closes one of its inline threads.
_CLOSED = re.compile("^" + REVIEWER_TAG + r" · (verified in|accepted"
                     r"|left for the owner)")
_LEFT = re.compile("^" + REVIEWER_TAG + r" · left for the owner")
_VERDICT_LINE = re.compile(r"\*\*Verdict: ([a-z-]+)\*\*")
# The head a benchmark job's report names (benchmark.yml's "Write the
# report"): the only place a run dispatched from main keeps it.
_REPORT_HEAD = re.compile(r"against head `([0-9a-f]{7,40})`")
# A benchmark Measure job's platform: GitHub names the job for its matrix
# values, as in "Measure (Linux x86_64, cpu)" (benchmark.yml's measure job).
_MEASURE_JOB = re.compile(r"^Measure \(([^,]+), ")
# Reviews posted before 2026-12-02.
_LEGACY = "Automated review (daily automation, review agent)"
_LEGACY_MERGE_SECONDS = 600


def parse_time(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def first_line(body):
    return (body or "").strip().split("\n", 1)[0]


def same_commit(short, full):
    return bool(short) and bool(full) and full.startswith(short[:7])


def started_at(run):
    """When a run's latest attempt started. A re-run keeps created_at, so a
    run rerun a day after its first attempt is not stuck."""
    return run.get("run_started_at") or run["created_at"]


AGENT_BOT = ci_failures.AGENT_BOT
REVIEW_TAGS = ("🔍", "🧭", "[review agent]", "Automated review")
# The fix agent's posts, and on a design the design agent's (📐). The
# reviews above are the design review agent's there (🧭).
IMPLEMENTATION_TAGS = ("🛠", "📐", "[implementation agent]")
TRUSTED = ci_failures.TRUSTED


def poster(body, login, association=None):
    """Who wrote a post: "bot", "review", "implementation", "owner", None
    (an empty post, or a stranger's)."""
    if login.endswith("[bot]"):
        text = (body or "").lstrip()
        if login == AGENT_BOT and text.startswith(REVIEW_TAGS):
            return "review"
        if login == AGENT_BOT and text.startswith(IMPLEMENTATION_TAGS):
            return "implementation"
        return "bot"
    if association is not None and association not in TRUSTED:
        return None
    text = (body or "").lstrip()
    if not text:
        return None
    if text.startswith(REVIEW_TAGS):
        return "review"
    if text.startswith(IMPLEMENTATION_TAGS):
        return "implementation"
    return "owner"


def review_points(body, inline):
    """The severities of a review's points in the order review_loop.py's
    table labels them (<k>.1, <k>.2, ...): its inline points (`inline`,
    oldest first), then the ones only its body lists, must-fix first."""
    listed = review_body.body_points(body)
    points = list(inline)
    for severity in review_body.SEVERITIES:
        points += [severity] * (listed[severity] - inline.count(severity))
    return points


def open_points(body, earlier=None):
    """How many must-fix and should-fix points a review's body leaves open,
    read with review_body.py: those it lists itself, and those of earlier
    reviews it checks (under `**Round <k>, checked**` or `**Final check,
    checked**`) as not verified, accepted, or left for the owner. Nits do
    not count: they are never a round by themselves. A check that names
    its point by its label (`- 2.3: still open`, `- final.1: ...`) gives no
    severity: `earlier` maps a round's number, or "final", to the points of
    the latest such review (review_points()), and a label that names none
    of them counts."""
    listed = review_body.body_points(body)
    count = listed["must-fix"] + listed["should-fix"]
    for (review, severity, number), status in review_body.body_checks(
            body).items():
        if status in _DONE:
            continue
        if severity is None:
            points = (earlier or {}).get(review, [])
            severity = (points[number - 1] if 0 < number <= len(points)
                        else None)
        count += severity != "nit"
    return count


def raised_no_points(rest, body, earlier=None):
    """Whether a round left nothing to answer in its review: its tag ends
    " · no points" (an older round: the paragraph after its tag says "no
    new point"), and its body lists no point still open (open_points())."""
    if not _NO_POINTS.match(rest):
        paragraph = (body or "").replace("\r", "").strip().split(
            "\n", 1)[-1].strip().split("\n\n", 1)[0]
        if not _NO_POINTS_TEXT.search(paragraph):
            return False
    return open_points(body, earlier) == 0


def open_thread_ids(review_comments, severities=("must-fix", "should-fix"),
                    before=None):
    """Which of the review agent's must-fix and should-fix threads are
    open: those whose latest reply from the review agent does not close
    them. Replies from anyone else leave a thread as it is. A thread's
    replies name its first comment in in_reply_to_id. `before` leaves out
    what was posted from that time on."""
    threads = {}
    for index, comment in enumerate(sorted(
            review_comments, key=lambda c: c.get("created_at") or "")):
        if poster(comment.get("body"), comment["user"]["login"],
                  comment.get("author_association")) != "review":
            continue
        if before and (comment.get("created_at") or "") >= before:
            break
        root = comment.get("in_reply_to_id")
        if root is None:
            point = _BLOCKING_THREAD.match(first_line(comment["body"]))
            if point and point[1].lower() in severities:
                threads[comment.get("id", f"#{index}")] = False
        elif root in threads:
            threads[root] = bool(_CLOSED.match(first_line(comment["body"])))
    return [key for key, closed in threads.items() if not closed]


def open_threads(review_comments):
    return len(open_thread_ids(review_comments))


def left_for_owner(reviews, review_comments):
    """How many points the review agent left for the owner: its last reply
    in the point's thread says so, or its last check of the point in a
    review's body."""
    last = {comment.get("in_reply_to_id"): first_line(comment["body"])
            for comment in sorted(review_comments,
                                  key=lambda c: c.get("created_at") or "")
            if by_review_agent(comment)}
    checks = {}
    for review in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        if by_review_agent(review):
            checks.update(review_body.body_checks(review.get("body")))
    return sum(bool(_LEFT.match(line)) for root, line in last.items()
               if root) + list(checks.values()).count("left for the owner")


def design_events(events, posted, review_comments):
    """A design's reviews (review_events) with its one extra round: when its
    first final check left at most designs.EXTRA_POINTS must-fix points
    and it never had an LGTM, that check is marked `extra` and asks for a
    fix, as a round does, instead of ending the rounds. The points are the
    must-fix threads open before the next review or answer (`posted`:
    posts()), or the must-fix points the check itself raised when those are
    more, since its body may list one that has no thread. None are open
    when the reviewer has closed them since, before its next review."""
    first = next((index for index, event in enumerate(events)
                  if event["kind"] == "final" and event["not_ready"]), None)
    if first is None or any(e["kind"] == "lgtm" for e in events[:first]):
        return events
    check = events[first]
    later = [event["time"] for event in events[first + 1:]] + [
        when for when, who in posted
        if who == "implementation" and when > check["time"]]
    left = max(check["points"].count("must-fix"),
               len(open_thread_ids(review_comments, ("must-fix",),
                                   min(later, default=None))))
    if left > designs.EXTRA_POINTS:
        return events
    return [*events[:first], dict(check, extra=True, not_ready=False),
            *events[first + 1:]]


def by_review_agent(item):
    """Whether a review or an inline comment is the review agent's: tagged,
    and posted by claude[bot] or from the owner's side (poster()). A
    stranger's post with the same tag counts as no review."""
    login = (item.get("user") or {}).get("login") or ""
    return poster(item.get("body"), login,
                  item.get("author_association")) == "review"


def review_events(reviews, review_comments=()):
    """The review agent's tagged reviews, oldest first. A round says whether
    it raised no points (raised_no_points()). A tagged review lists its
    "points" (review_points()), so a check by label in a later body finds
    the point review_loop.py's table labels so: the review agent's inline
    points (review_comments) count toward the review whose
    pull_request_review_id they carry, or else the latest tagged one
    posted by then."""
    reviews = [review for review in reviews if by_review_agent(review)]
    review_comments = [comment for comment in review_comments
                       if by_review_agent(comment)]
    events = []
    tagged = []  # (event, review, what its round tag has after the head)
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
            tagged.append((events[-1], review, match[4]))
        elif match := _FINAL.match(line):
            events.append({"kind": "final", "head": match[1], "time": time,
                           "not_ready": "not ready" in match[2],
                           "out_of_rounds": "not ready after" in match[2]})
            tagged.append((events[-1], review, None))
        elif match := _LGTM.match(line):
            events.append({"kind": "lgtm", "head": match[1], "time": time})
            tagged.append((events[-1], review, None))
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
    inline = [[] for _ in tagged]
    by_id = {review["id"]: i for i, (_, review, _) in enumerate(tagged)
             if "id" in review}
    for comment in sorted(review_comments, key=lambda c: c.get("id") or 0):
        match = _POINT.match(first_line(comment.get("body")))
        if not match or comment.get("in_reply_to_id") or not tagged:
            continue
        index = by_id.get(comment.get("pull_request_review_id"))
        if index is None:
            index = max((i for i, (event, _, _) in enumerate(tagged)
                         if event["time"] <= comment["created_at"]),
                        default=0)
        inline[index].append(review_body.severity_name(match[1]))
    earlier = {}  # a round's number, or "final": its latest review's points
    for (event, review, rest), points in zip(tagged, inline):
        if rest is not None:
            event["no_points"] = raised_no_points(rest, review.get("body"),
                                                  earlier)
        event["points"] = review_points(review.get("body"), points)
        if event["kind"] != "lgtm":
            earlier[event.get("round", "final")] = event["points"]
    return events


def lgtm(pull, reviews, review_comments, issue_comments):
    """Whether the review loop's LGTM is on the pull request's head: the
    review agent's last tagged review is an LGTM on it, and its LGTM
    comment names it, as when decide_pr() leaves it to the owner to
    merge."""
    head = pull["head"]["sha"]
    events = review_events(reviews, review_comments)
    if (not events or events[-1]["kind"] != "lgtm" or
            not same_commit(events[-1]["head"], head)):
        return False
    return any((entry.get("body") or "").startswith(
        LGTM_COMMENTS) and head in entry["body"]
        for entry in issue_comments)


def answers_nothing(comment):
    """Whether a comment is the agent's word to the loop, which answers no
    review and no comment of the owner's: that it cannot make a merge
    (MERGE_LEFT), or that the change has no slowdown (NO_SLOWDOWN)."""
    return ci_failures.agents_post(comment, (*MERGE_LEFT, NO_SLOWDOWN))


def posts(reviews, issue_comments, review_comments):
    """(time, who) for every post on the pull request, oldest first, but
    the fix agent's word that it cannot make a merge
    (MERGE_LEFT): that answers nothing it owes, so a review round or the
    owner's comment still waits for the run that makes the merge once the
    owner hands it back (merge_left reads it on its own). Nor does its word
    that a verdict is no slowdown of the change (no_slowdown)."""
    found = []
    for review in reviews:
        who = poster(review.get("body"), review["user"]["login"],
                     review.get("author_association"))
        if who and review.get("submitted_at"):
            found.append((review["submitted_at"], who))
    for comment in issue_comments + review_comments:
        if answers_nothing(comment):
            continue
        who = poster(comment.get("body"), comment["user"]["login"],
                     comment.get("author_association"))
        if who:
            found.append((comment["created_at"], who))
    return sorted(found)


def ci_state(runs, check_runs):
    """The ci workflow's latest run on the head: success, failure, pending,
    or missing, with the names of failed jobs. The benchmark's verdict
    check is not one, though GitHub may list it in the ci run's check
    suite."""
    ci_runs = [run for run in runs if run.get("path") == CI_WORKFLOW]
    if not ci_runs:
        return {"state": "missing"}
    run = max(ci_runs, key=lambda r: (r["created_at"], r["id"]))
    state = {"run": run["id"], "url": run.get("html_url")}
    if run["status"] != "completed":
        return {**state, "state": "pending", "started": started_at(run)}
    if run["conclusion"] in ("success", "skipped", "neutral"):
        return {**state, "state": "success"}
    failed = sorted(check["name"] for check in check_runs
                    if check.get("check_suite", {}).get("id") ==
                    run.get("check_suite_id") and
                    check.get("name") != ci_failures.VERDICT_CHECK and
                    check.get("conclusion") in FAILED)
    return {**state, "state": "failure", "conclusion": run["conclusion"],
            "failed": failed}


def no_slowdown(issue_comments, head):
    """Whether the fix agent said of this head that the change has no
    slowdown (NO_SLOWDOWN)."""
    said = [_NO_SLOWDOWN.match(comment["body"].lstrip())
            for comment in issue_comments
            if ci_failures.agents_post(comment, NO_SLOWDOWN)]
    return any(one and same_commit(one[1], head) for one in said)


def answers_flags(body):
    """The short id of the graded head whose flags the comment `body`
    answers, or None."""
    said = _FLAGS_ANSWERED.match(body or "")
    return said and said[1]


def open_flags(issue_comments):
    """What the model judge flagged and the fix agent has not answered:
    {"head": the graded head's short id, "names": the dimensions}, or None.
    An answer names that head, so one written while a newer grading ran
    does not count for it."""
    for comment in issue_comments:
        body = (comment.get("body") or "").replace("\r", "")
        if (comment["user"]["login"] != JUDGE_BOT or
                not body.startswith(JUDGE_COMMENT)):
            continue
        graded, names = _GRADED.search(body), _FLAGGED.findall(body)
        if not graded or not names:
            return None
        for answer in issue_comments:
            said = answers_flags(answer.get("body"))
            if said and same_commit(said, graded[1]) and poster(
                    answer["body"], answer["user"]["login"],
                    answer.get("author_association")) == "implementation":
                return None
        return {"head": graded[1], "names": names}
    return None


def benchmark_comment(issue_comments):
    """The benchmark workflow's comment: (head, run id, status line)."""
    for comment in issue_comments:
        body = comment.get("body") or ""
        if (comment["user"]["login"] == "github-actions[bot]" and
                body.startswith(BENCHMARK_MARKER)):
            head = re.search(r"head `([0-9a-f]{7,40})`", body)
            run = re.search(r"\[run (\d+)\]", body)
            status = _VERDICT_LINE.search(body)
            return {"head": head and head[1], "run": run and int(run[1]),
                    "status": status and status[1]}
    return None


def read_verdict(rest, repository, run_id):
    """verdict.json from a run's verdict artifact; None if unreadable. An
    artifact that holds only verdict.md is a run the judge gave no verdict
    on: {"status": "error"} with the judge's message when it failed, and
    {"status": "none"} when the run was narrowed. A run keeps the artifacts
    of all its attempts, so the newest one is read."""
    try:
        return verdict_in(rest, repository, rest.get_all(
            f"repos/{repository}/actions/runs/{run_id}/artifacts",
            key="artifacts"))
    except (RestError, zipfile.BadZipFile, KeyError, ValueError):
        return None


def verdict_in(rest, repository, artifacts):
    """read_verdict's verdict from a run's list of artifacts; None when it
    has no verdict artifact. Raises what reading it raises."""
    verdicts = [a for a in artifacts if a["name"] == "verdict" and
                not a.get("expired")]
    if not verdicts:
        return None
    artifact = max(verdicts, key=lambda a: (a.get("created_at") or "",
                                            a["id"]))
    data = rest.download(
        f"repos/{repository}/actions/artifacts/{artifact['id']}/zip")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        if "verdict.json" in names:
            verdict = json.loads(archive.read("verdict.json"))
            return verdict if isinstance(verdict, dict) else None
        if "verdict.md" in names:
            line = first_line(archive.read("verdict.md").decode(
                errors="replace"))
            status = _VERDICT_LINE.search(line)
            if status:
                return {"status": status[1], "detail": line}
            return {"status": "none"}
    return None


def report_head(rest, repository, artifacts):
    """The head a run's report artifacts name (_REPORT_HEAD), at least its
    first 7 characters; None when none does."""
    for artifact in artifacts:
        if not artifact["name"].startswith("report-") or artifact.get(
                "expired"):
            continue
        data = rest.download(
            f"repos/{repository}/actions/artifacts/{artifact['id']}/zip")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in archive.namelist():
                head = _REPORT_HEAD.search(
                    archive.read(name).decode(errors="replace"))
                if head:
                    return head[1]
    return None


def linux_only(rest, repository, run_id):
    """Whether a benchmark run measured Linux alone (--platforms linux,
    which the API does not show): every platform its Measure jobs name, in
    any attempt, is a Linux one. A run whose jobs name none counts as a
    full one, so its "no-gain" is not measured again and again. A REST
    failure is raised, so the step is not decided on it."""
    platforms = {match[1] for job in rest.get_all(
        f"repos/{repository}/actions/runs/{run_id}/jobs?filter=all",
        key="jobs") if (match := _MEASURE_JOB.match(job.get("name") or ""))}
    return bool(platforms) and all(platform.startswith("Linux ")
                                   for platform in platforms)


def passed_before(rest, repository, pull, commits, line):
    """The newest earlier head of the pull request whose benchmark verdict
    was "pass" on the targets the body names (line): {"head", "run",
    "time"} (the run's creation), or None. Only a head still on the branch
    (commits) counts, not the head itself, and only a run that succeeded
    (a "pass", "pass-partial", or narrowed run) since the pull request was
    opened: the pull_request runs on its branch, whose head is on the run,
    and the dispatches from main for it (dispatched_from_main_for), whose
    head is the one their report names. Each is asked of GitHub narrowed to
    its event and branch, and checked again here. Artifacts GitHub has
    deleted (after 90 days) say nothing; a REST failure is raised, so the
    step is not decided on it."""
    base = f"repos/{repository}"
    number, branch = pull["number"], pull["head"]["ref"]
    since = f"&created=%3E%3D{pull['created_at'][:10]}"
    runs = [run for event, ref in (("pull_request", branch),
                                   ("workflow_dispatch", DISPATCH_BRANCH))
            for run in rest.get_all(
                f"{base}/actions/workflows/benchmark.yml/runs?status=success"
                f"&event={event}&branch={urllib.parse.quote(ref, safe='/')}"
                f"{since}", key="workflow_runs")]
    head = pull["head"]["sha"]
    earlier = [commit["sha"] for commit in commits if commit["sha"] != head]
    ours = [run for run in runs
            if (run.get("event") == "pull_request" and
                run.get("head_branch") == branch) or
            dispatched_from_main_for(run, number)]
    for run in sorted(ours, key=lambda r: (r["created_at"], r["id"]),
                      reverse=True):
        dispatched = run.get("event") == "workflow_dispatch"
        if not dispatched and run.get("head_sha") not in earlier:
            continue
        artifacts = rest.get_all(f"{base}/actions/runs/{run['id']}/artifacts",
                                 key="artifacts")
        try:
            measured = (report_head(rest, repository, artifacts)
                        if dispatched else run["head_sha"])
            sha = next((sha for sha in earlier
                        if same_commit(measured, sha)), None)
            verdict = sha and verdict_in(rest, repository, artifacts)
            passed = bool(verdict) and verdict.get("status") == "pass" and (
                sorted(t["target"] for t in verdict.get("targets") or [])
                == claimed_targets(line))
        except (zipfile.BadZipFile, KeyError, TypeError, ValueError):
            continue
        if passed:
            return {"head": sha, "run": run["id"], "time": run["created_at"]}
    return None


def comment_verdict(rest, repository, comment):
    """(verdict.json, status) for the run a benchmark comment names: the
    run's verdict artifact (read_verdict; None when unreadable), and the
    artifact's status, else the comment's verdict line, else "error"."""
    verdict = read_verdict(rest, repository, comment["run"])
    status = (verdict or {}).get("status") or comment["status"] or "error"
    return verdict, status


def dispatched_from_main_for(run, number):
    """Whether a benchmark run was dispatched from main for this pull
    request. A dispatch from another ref (the pull request's own branch
    included) gets the same name but measures and judges with that ref's
    scripts, so it is not counted."""
    return (run.get("event") == "workflow_dispatch" and
            run.get("head_branch") == DISPATCH_BRANCH and
            run.get("display_title") == DISPATCH_TITLE.format(number))


def dispatched_for(rest, repository, number, run_id):
    """Whether a run is the benchmark workflow's, dispatched from main for
    this pull request: asked of GitHub when the run is older than the
    dispatched runs already listed. Only GitHub's "not found" means it is
    not; any other failure is raised, so the step is not decided on it."""
    try:
        run = rest.get(f"repos/{repository}/actions/runs/{run_id}")
    except RestError as error:
        if "(HTTP 404)" in str(error):
            return False
        raise
    return (run.get("path") == BENCHMARK_WORKFLOW and
            dispatched_from_main_for(run, number))


def benchmark_state(rest, repository, number, head, runs, dispatched,
                    issue_comments):
    """The benchmark verdict for the head: pass, pass-partial, no-gain,
    regression, incomplete, judge-changed, error, none (a narrowed run),
    pending (also while a job that no runner took, or that ran out of time,
    is about to be repeated: with "repeat" when the loop has to do that
    itself), or missing. A pull_request run that
    benchmark.yml skipped (on a branch that is not this repository's auto/
    one) is no verdict."""
    # The pull_request run on the head. A dispatch on the head's commit
    # (from the pull request's branch) is not one: it judges with the
    # branch's scripts.
    on_head = [run for run in runs if run.get("path") == BENCHMARK_WORKFLOW
               and run.get("event") == "pull_request"]
    # A dispatched run measures a pull request from main's ref, so its head
    # is not on the run: only its name says which pull request it is for. A
    # dispatch for another pull request, the scan of main, or a dispatch from
    # another ref is not this one's.
    for_pull = [run for run in dispatched
                if dispatched_from_main_for(run, number)]
    # A run still going comes before the comment: it replaces the verdict
    # the comment shows, and a second dispatch would cancel it.
    running = [run for run in on_head + for_pull if run["status"] in RUNNING]
    if running:
        run = max(running, key=started_at)
        state = {"status": "pending", "run": run["id"],
                 "started": started_at(run)}
        if any(run["id"] == other["id"] for other in for_pull):
            state["dispatched"] = True
        return state
    comment = benchmark_comment(issue_comments)
    if comment and same_commit(comment["head"], head) and comment["run"]:
        on_pull = any(run["id"] == comment["run"] for run in on_head)
        from_dispatch = any(run["id"] == comment["run"] for run in for_pull)
        if not (on_pull or from_dispatch):
            from_dispatch = dispatched_for(rest, repository, number,
                                           comment["run"])
            if not from_dispatch:
                return {"status": "missing", "detail":
                        f"the benchmark comment names run {comment['run']}, "
                        "which is not a benchmark run of this pull request"}
        verdict, status = comment_verdict(rest, repository, comment)
        run = next((run for run in on_head + for_pull
                    if run["id"] == comment["run"]), None)
        if status == "incomplete" and run and (
                repeat := ci_failures.repeat_coming(rest, repository, run)):
            state = {"status": "pending", "run": run["id"],
                     "started": started_at(run), "detail": repeat}
            if ci_failures.started_by_the_loop(run):
                state["repeat"] = True
            return state
        state = {"status": status, "run": comment["run"],
                 "source": "artifact" if verdict else "comment"}
        if from_dispatch:
            state["dispatched"] = True
        for key in ("targets", "regressions", "missing", "unclear",
                    "detail"):
            if verdict and key in verdict:
                state[key] = verdict[key]
        return state
    return {"status": "missing"}


def only_docs(names, root):
    """scripts/only_docs_changed.sh's answer for these files. "Docs" there,
    and in the docs_only key, means the paths nothing is built from:
    Markdown, LICENSE, .claude/ and autoloop/. CI then runs only its Quality job, and
    the benchmark measures nothing."""
    script = os.path.join(root, "scripts", "only_docs_changed.sh")
    result = subprocess.run([script], input="\n".join(names) + "\n",
                            text=True, capture_output=True, check=False)
    return result.returncode == 0


def server_unchanged(names, root):
    """scripts/server_unchanged.sh's answer for these files: none of them
    can change the server the benchmark measures, or how it measures, so
    benchmark.yml measures nothing for the pull request and its gate needs
    no verdict. Docs-only pull requests are among them."""
    script = os.path.join(root, "scripts", "server_unchanged.sh")
    result = subprocess.run([script], input="\n".join(names) + "\n",
                            text=True, capture_output=True, check=False)
    return result.returncode == 0


def mergeable_unknown(pull):
    """Whether GitHub has not worked out yet if the pull request conflicts
    with its base."""
    return (pull.get("mergeable") is None or
            pull.get("mergeable_state") == "unknown")


def conflicts(pull):
    """Whether the pull request conflicts with its base. A draft's
    mergeable_state may say "draft", not "dirty", so GitHub's "cannot be
    merged" counts too."""
    return (pull.get("mergeable_state") == "dirty" or
            pull.get("mergeable") is False)


def read_mergeable(rest, path, sleep=time.sleep):
    """The pull request at path, read again while its mergeability is
    unknown, MERGEABLE_TRIES times at most."""
    pull = rest.get(path)
    for _ in range(MERGEABLE_TRIES - 1):
        if not mergeable_unknown(pull):
            break
        sleep(MERGEABLE_WAIT_SECONDS)
        pull = rest.get(path)
    return pull


def contains(rest, repository, head, sha):
    """Whether sha is in head's history."""
    compare = rest.get(f"repos/{repository}/compare/{sha}...{head}"
                       "?per_page=1")
    return compare.get("status") in ("ahead", "identical")


def base_merged(rest, repository, pull):
    """The merged pull request whose branch is this pull request's base,
    when the branch is still there, as {"number", "into": its base}, else
    None. A base whose pull request merged is usually gone, and GitHub then
    moves its pull requests on itself (delete_branch_on_merge; retargeted
    below). Only the one whose head the branch still points at counts, so
    an older pull request from a branch of the same name, or one before
    the branch was used again (its new commits move it), is not taken for
    it, while commits the base's pull request got after this branch last
    merged it do not hide it."""
    branch = pull["base"]["ref"]
    if branch == MAIN:
        return None
    base = f"repos/{repository}"
    quoted = urllib.parse.quote(branch, safe="/")
    owner = repository.split("/")[0]
    merged = [p for p in rest.get_all(
        f"{base}/pulls?state=closed&head={owner}:{quoted}")
        if p.get("merged_at") and p["head"]["ref"] == branch]
    if not merged:
        return None
    tip = next((ref["object"]["sha"] for ref in rest.get_all(
        f"{base}/git/matching-refs/heads/{quoted}")
        if ref.get("ref") == f"refs/heads/{branch}"), None)
    found = next((p for p in merged if p["head"]["sha"] == tip), None)
    return found and {"number": found["number"],
                      "into": found["base"]["ref"]}


def retargeted(rest, repository, pull):
    """The commit of its base the branch still has to merge, when GitHub
    moved the pull request to that base itself (RETARGETED, after deleting
    the base branch whose pull request merged), else None: the base's
    newest commit at that time, which the branch's history lacks. This
    repository merges by squash, so the merged pull request's commits are
    still in the branch and not in the base, and until a merge of the base
    the diff against it shows them, and with them this pull request's
    files and size, and whether it builds code or changes the judge."""
    base = f"repos/{repository}"
    moved = [e["created_at"] for e in rest.get_all(
        f"{base}/issues/{pull['number']}/events")
        if e.get("event") == RETARGETED]
    if not moved:
        return None
    branch = urllib.parse.quote(pull["base"]["ref"], safe="/")
    then = rest.get(f"{base}/commits?sha={branch}&until={max(moved)}"
                    "&per_page=1")
    if not then or contains(rest, repository, pull["head"]["sha"],
                            then[0]["sha"]):
        return None
    return then[0]["sha"]


def outdated(rest, repository, pull):
    """The agents' definitions that both an improve/ pull request and its
    base have changed since the branch left it. Its evaluations compare its
    copy with main's, so a copy without main's newer rules would look worse,
    or be proven without them."""
    if not pull["head"]["ref"].startswith(IMPROVE_PREFIX):
        return []
    base, into = f"repos/{repository}", pull["base"]["ref"]
    mine = {name for name in changed_names(rest.get_all(
        f"{base}/pulls/{pull['number']}/files"))
        if name.startswith(".claude/agents/")}
    if not mine:
        return []
    left = rest.get(f"{base}/compare/{into}...{pull['head']['sha']}"
                    "?per_page=1")["merge_base_commit"]["sha"]
    since = rest.get(f"{base}/compare/{left}...{into}?per_page=1")
    return sorted(mine & set(changed_names(since.get("files") or [])))


def merge_state(rest, repository, pull):
    """What merge_needed reads of the pull request: whether it conflicts
    with its base, whether its base branch's pull request merged, and what
    is outdated()."""
    return {"base": pull["base"]["ref"],
            "mergeable_state": pull.get("mergeable_state"),
            "mergeable_unknown": mergeable_unknown(pull),
            "conflict": conflicts(pull),
            "base_merged": base_merged(rest, repository, pull),
            "retargeted": retargeted(rest, repository, pull),
            "outdated": outdated(rest, repository, pull)}


def pr_state(rest, repository, number, root, sleep=time.sleep):
    base = f"repos/{repository}"
    pull = read_mergeable(rest, f"{base}/pulls/{number}", sleep)
    head = pull["head"]["sha"]
    files = rest.get_all(f"{base}/pulls/{number}/files")
    names = changed_names(files)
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
                     if (c.get("body") or "").startswith(LGTM_COMMENTS)]
    commits = branch_commits(rest.get_all(f"{base}/pulls/{number}/commits"))
    branch = pull["head"]["ref"]
    design = designs.is_design(branch, names)
    events = review_events(reviews, review_comments)
    posted = posts(reviews, issue_comments, review_comments)
    if design:
        events = design_events(events, posted, review_comments)
    line = targets[1].strip() if targets else ""
    benchmark = ({"status": "not-needed"}
                 if docs_only or server_unchanged(names, root) else
                 benchmark_state(rest, repository, number, head, runs,
                                 dispatched, issue_comments))
    # A "no-gain" from a run that measured Linux alone needs a full run
    # (no_gain), so earlier heads are looked up only for a full run's.
    closing = closes(benchmark, line)
    if closing and linux_only(rest, repository, benchmark["run"]):
        benchmark = {**benchmark, "platforms": "linux"}
        closing = False
    return {
        "number": number,
        "title": pull["title"],
        "url": pull["html_url"],
        "branch": branch,
        "opted_in": (not branch.startswith(BRANCH_PREFIX) and
                     ci_failures.opted_in(pull)),
        # Waits for its proofs, as proving_drafts says.
        "proving": (improve_draft(pull, repository) and
                    not events),
        "changed": (pull.get("additions") or 0) + (pull.get("deletions") or 0),
        "draft": pull["draft"],
        "head": head,
        "head_time": commit["committer"]["date"],
        **merge_state(rest, repository, pull),
        "merge_left": max((c["created_at"] for c in issue_comments
                           if ci_failures.agents_post(c, MERGE_LEFT)),
                          default=None),
        "judge_changed": any(JUDGE_PATHS.match(n) for n in names),
        "built_code": any(BUILT_CODE.search(n) for n in names),
        "docs_only": docs_only,
        "design": design,
        "targets": line,
        "reviews": events,
        # Its commits that its base lacks, for merge_only.
        "commits": commits,
        "posts": posted,
        "flags": open_flags(issue_comments),
        "open_threads": open_threads(review_comments),
        "left": left_for_owner(reviews, review_comments),
        "lgtm_comment": any(head in c["body"] for c in lgtm_comments),
        "ci": ci_state(runs, check_runs),
        "benchmark": benchmark,
        # Looked up only for the "no-gain" that closes (no_gain).
        "passed_before": (passed_before(rest, repository, pull, commits, line)
                          if closing else None),
        "lost_gain": max((c["created_at"] for c in issue_comments
                          if ci_failures.agents_post(c, LOST_GAIN)),
                         default=None),
        "no_slowdown": no_slowdown(issue_comments, head),
    }


def improve_draft(pull, repository):
    """Whether an open pull request is the week's improvement and was not
    marked ready yet: a draft on an IMPROVE_PREFIX branch of this
    repository, without the label auto-loop.yml gives a ready one."""
    return (pull["head"]["ref"].startswith(IMPROVE_PREFIX) and
            (pull["head"].get("repo") or {}).get("full_name") == repository and
            bool(pull.get("draft")) and not ci_failures.opted_in(pull))


def proving_drafts(rest, repository, pulls):
    """The open improvements that wait for their proofs (improve_evals.py),
    oldest first: an improve_draft without a review. With one, the owner
    took the label off, and it is theirs. The loop does not drive them yet,
    but it still merges their base: a conflict stops the CI that a script's
    proof waits for."""
    base = f"repos/{repository}"
    return [pull for pull in sorted(pulls, key=lambda p: p["number"])
            if improve_draft(pull, repository) and not review_events(
                rest.get_all(f"{base}/pulls/{pull['number']}/reviews"),
                rest.get_all(f"{base}/pulls/{pull['number']}/comments"))]


def handled(pulls, repository, max_auto=1):
    """The open pull requests the automation drives, as (the order they are
    handled in, the auto/ ones that count toward the limit of `max_auto`
    open auto/ pull requests). Only the oldest `max_auto` are handled."""
    driven = sorted((p for p in pulls if ci_failures.driven(p, repository)),
                    key=lambda p: p["number"])
    fixes = [p for p in driven if ci_failures.is_fix(p["head"]["ref"])]
    auto = [p for p in driven if p["head"]["ref"].startswith(BRANCH_PREFIX)
            and not p["head"]["ref"].startswith(NITS_PREFIX)
            and p not in fixes]
    opted = [p for p in driven if p not in fixes and p not in auto]
    return fixes + opted + auto[:max_auto], auto


def add_ci(state, rest, repository, pulls):
    """The CI scan. A failing scan never stops the step."""
    try:
        state["ci"] = ci_failures.gather(rest, repository, pulls)
    except Exception as error:  # listed in the decision, below
        state["ci"] = None
        state["ci_error"] = f"{type(error).__name__}: {error}"


def hours_since(text, now):
    return (now - parse_time(text)).total_seconds() / 3600


def claimed_targets(line):
    """The targets a Benchmark-Targets line names, as the judge names them
    in its verdict (judge_benchmark.py's --targets)."""
    return sorted(part.strip() for part in line.split(";") if part.strip())


def judged_targets(benchmark):
    """The targets the verdict judged, as claimed_targets names them; None
    when they are unknown (only the comment was read)."""
    if "targets" not in benchmark:
        return None
    return sorted(target["target"] for target in benchmark["targets"])


def closes(benchmark, line):
    """Whether the verdict is a "no-gain" on the targets the body's
    Benchmark-Targets line names, the one that closes the pull request
    when a full run gave it (pr_state asks linux_only)."""
    return (benchmark["status"] == "no-gain" and
            judged_targets(benchmark) == claimed_targets(line))


def idle_round(pr):
    """Whether the head's latest review is a round that left nothing to
    answer (its no_points, and no thread open): it waits only for the gate,
    and then for the review agent's next check, not for a fix."""
    events = pr["reviews"]
    last = events[-1] if events else None
    return bool(last and last["kind"] == "round" and last.get("no_points") and
                same_commit(last["head"], pr["head"]) and
                not pr["open_threads"])


def changed_names(files):
    """The paths a pull request changes, from pulls/<n>/files, with the ones
    it renamed them from."""
    return [f["filename"] for f in files] + [
        f["previous_filename"] for f in files if f.get("previous_filename")]


def branch_commits(commits):
    """pulls/<n>/commits as merge_only reads them: each one's sha and its
    parents' shas."""
    return [{"sha": c["sha"],
             "parents": [p["sha"] for p in c.get("parents") or []]}
            for c in commits]


def asks_fix(event, open_threads=0):
    """Whether a review asks the fix agent for fixes: a round
    that raised points (not its no_points), or a final check that did not
    leave the pull request to the owner. A round that raised none asks for
    one too while one of the review agent's must-fix or should-fix threads
    is open (open_threads, the pull request's count, given for its last
    review only), as review_answer() then asks for its answer (idle_round)."""
    if event["kind"] == "round":
        return not event.get("no_points") or open_threads > 0
    return event["kind"] == "final" and not event["not_ready"]


def last_asks_fix(pr):
    """Whether the pull request's last review asks for fixes (asks_fix)."""
    events = pr["reviews"]
    return bool(events) and asks_fix(events[-1], pr["open_threads"])


def merge_only(commits, since, head):
    """Whether head adds only merge commits (two parents or more) to since,
    or nothing, among the pull request's commits that its base lacks
    (pr_state's "commits"): the ones head reaches and since does not. A
    commit missing from them (a force-push dropped it, or GitHub lists
    only 250) adds more than merges."""
    parents = {c["sha"]: c["parents"] for c in commits}

    def reached(short):
        start = next((sha for sha in parents if same_commit(short, sha)),
                     None)
        seen, stack = set(), [start] if start else []
        while stack:
            sha = stack.pop()
            if sha in parents and sha not in seen:
                seen.add(sha)
                stack.extend(parents[sha])
        return seen if start else None

    old, new = reached(since), reached(head)
    if old is None or new is None:
        return False
    return all(len(parents[sha]) > 1 for sha in new - old)


def rechecks_merge(pr, before, head):
    """Whether a review of head after the review before it only re-checks
    merges of the base after an LGTM (merge_only), or finishes an LGTM on
    its head: such a review does not count toward the cap."""
    return bool(before) and before["kind"] == "lgtm" and merge_only(
        pr["commits"], before["head"], head)


def tally(pr, max_rounds):
    """For each review, whether it counts toward the N + 1 reviews, and
    whether the fix it asked for counts toward the N fixes (N: max_rounds).
    A review counts unless it re-checks only merges after an LGTM
    (rechecks_merge), or it is a final check a later round follows (the
    end of the rounds of a smaller N: grown_past). A fix counts for a
    review that asked for one (asks_fix) and that the fix agent
    posted after before the next review, up to N: past them, the
    automation answers no review (fix_capped), so a later post (a merge's,
    or a CI fix's) answers none. Nor does one after a round that raised no
    points, which asked for none."""
    events = pr["reviews"]
    answers = [when for when, who in pr["posts"] if who == "implementation"]
    marks, fixes = [], 0
    for index, event in enumerate(events):
        before = events[index - 1] if index else None
        after = events[index + 1] if index + 1 < len(events) else None
        review = not rechecks_merge(pr, before, event["head"]) and not (
            event["kind"] == "final" and after and after["kind"] == "round")
        asks = asks_fix(event, 0 if after else pr["open_threads"])
        fix = (asks and fixes < max_rounds and
               any(event["time"] < when and
                   (not after or when < after["time"]) for when in answers))
        fixes += fix
        marks.append((review, fix))
    return marks


def counted(pr, max_rounds):
    """(reviews, fixes) the pull request has used of its caps (tally)."""
    marks = tally(pr, max_rounds)
    return sum(r for r, _ in marks), sum(f for _, f in marks)


def fix_capped(pr, max_rounds):
    """Whether the last review asks for a fix past the N the pull request
    gets: it is then left to the owner, whatever comes after it."""
    if not last_asks_fix(pr):
        return False
    return sum(f for _, f in tally(pr, max_rounds)[:-1]) >= max_rounds


def without_agreement(pr):
    """Whether the end of the pull request's rounds closes it: a design
    (designs.py) that never had an LGTM. With one the owner has seen it and
    may have asked for what the rounds ended on, so it is left to them, as
    any other pull request is."""
    return pr["design"] and all(e["kind"] != "lgtm" for e in pr["reviews"])


def owner_goes_on(pr):
    """Whether the owner commented on a design after the final check that
    ended its rounds, or while it ran, so that nobody had answered when it
    was posted: they want it to go on, so what they asked for gets a final
    check of its own instead of closing it. That one ends it again."""
    events = pr["reviews"]
    if not (without_agreement(pr) and events and
            events[-1]["kind"] == "final" and events[-1]["not_ready"]):
        return False
    answered = max((when for when, who in pr["posts"]
                    if who == "implementation" and
                    when < events[-1]["time"]), default="")
    return last_posts(pr).get("owner", "") > answered


def grown_past(pr, max_rounds):
    """Whether the last review is a not-ready final check that ended the
    rounds of a smaller N ("not ready after <k> rounds", once round k of k
    was posted), and N has grown since (rounds_for): the loop then goes on
    with round k + 1, which raises what that check left. A design's extra
    round (design_events) is no growth: it ends with its final check."""
    events = pr["reviews"]
    if not events or not events[-1].get("out_of_rounds") or any(
            event.get("extra") for event in events):
        return False
    rounds = [e for e in events if e["kind"] == "round"]
    if not rounds or not rounds[-1].get("of"):
        return False
    used = max(e["round"] for e in rounds)
    return rounds[-1]["of"] <= used < max_rounds


def review_capped(pr, max_rounds):
    """Whether the pull request had the N + 1 reviews it gets (counted), and
    the next one would count (it does not only re-check merges after an
    LGTM: rechecks_merge)."""
    events = pr["reviews"]
    if not events or owner_goes_on(pr):
        return False
    reviews, _ = counted(pr, max_rounds)
    return reviews >= max_rounds + 1 and not rechecks_merge(
        pr, events[-1], pr["head"])


def automation_draft(pr, max_rounds):
    """Whether the pull request, as a draft, is the fix agent's
    turn, so it marks it ready: any one before its first review (an auto/
    one opened as a draft, an opted-in one, or any other draft --pr names,
    such as a session's: whoever implemented it, the automation or another
    session, marks it ready once the initial implementation is done, and
    the label is the owner's go-ahead), or one whose last review asked for
    fixes (asks_fix: the review agent changed it to draft), or ended the
    rounds of a smaller N (grown_past). Never one the owner made a draft
    after an LGTM or a round that raised no points, which leave it ready,
    or one a not-ready final check or the fix cap left to the owner. A
    draft the owner made while the last review asks for fixes counts as the
    automation's, so it is marked ready again: the owner pauses a pull
    request by closing it, or by removing the label from an opted-in
    one."""
    events = pr["reviews"]
    if not events:
        return True
    if grown_past(pr, max_rounds) or owner_goes_on(pr):
        return True
    return last_asks_fix(pr) and not fix_capped(pr, max_rounds)


def review_answer(pr, posts_by):
    """The fix the review agent's last post on the head asks for, while the
    fix agent has not answered it, else None. A final check that
    left the pull request to the owner asks for none, nor does a round that
    raised no points (idle_round), or a review past the fix cap
    (fix_capped)."""
    events = pr["reviews"]
    last = events[-1] if events else None
    if (not last or last["kind"] == "lgtm" or fix_capped(pr, rounds_for(pr))
            or
            not same_commit(last["head"], pr["head"]) or
            posts_by.get("implementation", "") > last["time"] or
            idle_round(pr)):
        return None
    if last["kind"] == "final":
        return None if last["not_ready"] else "the final check left a must-fix"
    rounds = max(e.get("round", 0) for e in events)
    return f"review round {rounds} is not answered"


def owner_answer(posts_by):
    if posts_by.get("owner", "") > posts_by.get("implementation", ""):
        return "the owner commented after the last answer"
    return None


def base_name(pr):
    return MAIN if pr["base"] == MAIN else f"its base {pr['base']}"


def merge_needed(pr):
    """What a pull request needs merged, from merge_state: (reason, what
    it merges: {"branch", and "retarget" when it moves to that branch
    first}), or None."""
    merged = pr["base_merged"]
    if merged:
        into = merged["into"]
        return (f"the base branch's PR #{merged['number']} merged into "
                f"{into}: retarget to {into}, then merge origin/{into}",
                {"branch": into, "retarget": True})
    if pr["conflict"]:
        return (f"the branch conflicts with {base_name(pr)}: merge "
                f"origin/{pr['base']}", {"branch": pr["base"]})
    if pr["retargeted"]:
        return (f"GitHub moved the pull request to {pr['base']} when its "
                "base branch's pull request merged, and the branch has not "
                f"merged {pr['retargeted'][:7]} since, so its diff still "
                "shows that pull request's commits: merge "
                f"origin/{pr['base']}", {"branch": pr["base"]})
    if pr.get("outdated"):
        return (f"the agents' rules changed on {pr['base']} too "
                f"({', '.join(pr['outdated'])}), and the evaluations compare "
                f"the branch's copy with them: merge origin/{pr['base']}",
                {"branch": pr["base"]})
    return None


def merge_fix(pr, posts_by):
    """The fix for a pull request that needs a merge (merge_needed), as
    (reason, the answers it owes its posts ("also"), what it merges), so
    that one run does them all: CI cannot run on a conflicted pull request,
    and the merge's push runs CI and the benchmark again. None when no
    merge is needed."""
    needed = merge_needed(pr)
    if not needed:
        return None
    reason, merge = needed
    also = [a for a in (owner_answer(posts_by), review_answer(pr, posts_by))
            if a]
    if also:
        reason += "; also: " + ", and ".join(also)
    return reason, also, merge


def last_posts(pr):
    """The time of each side's last post on the pull request."""
    posts_by = {}
    for when, who in pr["posts"]:
        posts_by[who] = when
    return posts_by


def merge_left(pr, posts_by):
    """Whether the fix agent said it cannot make the merge
    (MERGE_LEFT) after the head's commit and the owner's last post: the
    merge is then the owner's, and a push or a comment of theirs hands it
    back."""
    left = pr["merge_left"]
    return bool(left and left > pr["head_time"] and
                left >= posts_by.get("owner", ""))


def full_run(reason, extra):
    """A fix step whose whole work is a full benchmark run for the head. It
    carries "dispatch": "benchmark", so the coordinator in GitHub Actions
    starts the run itself: the agents' token (the Claude GitHub App's) may
    not start workflows."""
    return "fix", reason, {**extra, "dispatch": "benchmark"}


def measured_again(verdict, extra):
    """The step for a verdict against the head in whose change the fix
    agent found no slowdown (no_slowdown): one more full run. The
    coordinator starts only one for a head, so a verdict that is no better
    after it is the owner's."""
    return full_run(f"{verdict}, and the fix agent found no slowdown in the "
                    "change: dispatch a full run for the head, which "
                    "measures it again", {**extra, "no_slowdown": True})


def target_missed(target):
    """Whether a judged target is known not to show its gain, and not only
    left undecided by the benchmark's other machines."""
    platforms = (target.get("platforms") or {}).values()
    return not target.get("met") and (not platforms or any(
        not entry.get("met") and not entry.get("undecided")
        for entry in platforms))


def no_gain(pr, benchmark, extra):
    """The step for a "no-gain" on the targets the body names: close, or
    fix when an earlier head passed on them (passed_before) and no commit
    was dropped or reverted for it since its run (lost_gain): a later
    commit lost the gain, and is dropped. One whose targets are unknown,
    or from a run that measured Linux alone, is measured again by a full
    run."""
    if judged_targets(benchmark) is None:
        return full_run("the no-gain verdict's targets could not be read (its "
                "verdict artifact): dispatch a full run for the head", extra)
    missed = "; ".join(target["target"] for target in benchmark["targets"]
                       if target_missed(target))
    verdict = "the benchmark verdict is no-gain" + (
        f" ({missed} not met)" if missed else "")
    if benchmark.get("platforms") == "linux":
        return full_run(f"{verdict} from a run that measured Linux alone: "
                "dispatch a full run for the head", extra)
    passed = pr.get("passed_before")
    if not passed:
        return "close", f"{verdict}: close it", extra
    extra = {**extra, "passed_before": passed}
    if (pr.get("lost_gain") or "") > passed["time"]:
        return ("close", f"{verdict}, and a commit was dropped or reverted "
                f"since {passed['head'][:7]} passed (run {passed['run']}): "
                "close it", extra)
    return ("fix", f"{verdict}, but the earlier head {passed['head'][:7]} "
            f"passed (run {passed['run']}): drop the commit that lost the "
            "gain", extra)


def decide_pr(pr, now):
    """The action for the open pull request, and why. What the model judge
    flagged (open_flags) comes before a review, and after an LGTM: the fix
    agent checks each flag, and fixes it or says why it is wrong. The step
    it comes before is kept in "then" (without_flags). A fix that is due
    anyway answers the flags too. They wait for CI and the benchmark as a
    review does.

    They stay the owner's on a draft that is not the fix agent's to mark
    ready (the owner's, or an improvement's that waits for its proofs), and
    once the pull request had every review it gets: no one would review the
    commit that fixes them, and an LGTM would no longer be on the head."""
    action, reason, extra = due_step(pr, now)
    flags = pr["flags"]
    if (not flags or extra.get("dispatch") or
            extra["reviews_used"] >= extra["max_reviews"] or
            (pr["draft"] and not extra["mark_ready"])):
        return action, reason, extra
    said = f"the model judge flagged {', '.join(flags['names'])}"
    if action == "fix":
        return action, f"{reason}; also: {said}", {**extra, "flags": flags}
    said += ", not answered yet"
    if reason == WAITS_FOR_MERGE:
        return "fix", said, {**extra, "flags": flags}
    if action not in ("review", "final-check", "ready"):
        return action, reason, extra
    extra = dict(extra)
    then = {"action": action, "round": extra.pop("round"), "reason": reason}
    return ("fix", f"{said}; then: {reason}",
            {**extra, "flags": flags, "then": then})


def without_flags(decision):
    """The decision as it was before the model judge's flags came first
    (decide_pr's "then"). A grading often ends while a review runs, and that
    review is still due."""
    if not decision.get("then"):
        return decision
    return {**{key: value for key, value in decision.items()
               if key not in ("flags", "then")}, **decision["then"]}


def due_step(pr, now):
    """decide_pr() without the model judge's flags."""
    ci, benchmark = pr["ci"], pr["benchmark"]
    approvable = not pr["judge_changed"] and benchmark["status"] != (
        "judge-changed")
    max_rounds = rounds_for(pr)
    reviews, fixes = counted(pr, max_rounds)
    extra = {"approvable": approvable, "max_rounds": max_rounds,
             "max_reviews": max_rounds + 1, "max_fixes": max_rounds,
             "reviews_used": reviews, "fixes_used": fixes,
             "mark_ready": (pr["draft"] and not pr["proving"] and
                            automation_draft(pr, max_rounds) and
                            not review_capped(pr, max_rounds))}
    posts_by = last_posts(pr)
    events = pr["reviews"]
    last = events[-1] if events else None
    # The head's latest review is a round that left nothing to answer: it
    # waits only for the gate, and then for the review agent's next check.
    idle = idle_round(pr)

    def ended(why):
        """The rounds ended without an LGTM on the head: the owner decides,
        but a design the agents never agreed on does not reach them."""
        if without_agreement(pr):
            return "close", ("the design's rounds ended without agreement: "
                             "close it, and say what was left open"), extra
        return "none", why, extra

    def wait(what, otherwise):
        if not idle:
            return "none", otherwise, extra
        return ("none", f"round {last['round']} raised no points; waiting "
                f"for {what} on {pr['head'][:7]} before the final check",
                extra)

    if fix := merge_fix(pr, posts_by):
        reason, also, merge = fix
        if merge_left(pr, posts_by):
            return "none", (f"{reason.split('; also: ')[0]}: the "
                            "fix agent could not, so it is left "
                            "to the owner"), extra
        return "fix", reason, {**extra, "merge": merge,
                               **({"also": also} if also else {})}
    if pr["proving"]:
        return ("none", "an improvement whose proofs come before its review "
                "(improve_evals.py): only a merge comes before them", extra)
    if answer := owner_answer(posts_by):
        return "fix", answer, extra
    if ci["state"] == "failure":
        return ("fix", "CI fails on the head: " +
                (", ".join(ci["failed"]) or ci["conclusion"]), extra)
    if ci["state"] == "pending":
        if hours_since(ci["started"], now) > STALE_HOURS:
            return ("fix", f"the CI run has not finished in {STALE_HOURS} "
                    "hours: cancel it and rerun it", extra)
        return wait("CI", "CI is pending on the head")
    if ci["state"] == "missing":
        # ci.yml runs on pull requests into main only: on one into another
        # branch no commit starts CI, and an empty commit would only move
        # the head, so that the same fix came back 12 hours later. Its
        # base branch's pull request merging moves it (merge_needed), and
        # that merge's push starts CI.
        if pr["base"] != MAIN:
            return ("none", f"no CI runs on a pull request into "
                    f"{pr['base']} (ci.yml runs only on pull requests into "
                    "main): it waits for its base branch's pull request to "
                    "merge", extra)
        # Nothing to rerun: only a new commit (or reopening) starts CI.
        if hours_since(pr["head_time"], now) > STALE_HOURS:
            return ("fix", f"no CI run on the head {STALE_HOURS}+ hours "
                    "after it was committed: start one with an empty commit",
                    extra)
        return wait("CI", "CI is missing on the head")
    status = benchmark["status"]
    if status == "pending":
        if hours_since(benchmark["started"], now) > STALE_HOURS:
            return full_run("the benchmark run has not finished in "
                    f"{STALE_HOURS} hours: cancel it and dispatch a full "
                    "run for the head", extra)
        return wait("the benchmark", benchmark.get("detail") or
                    "the benchmark is still running")
    if status == "missing":
        detail = f" ({benchmark['detail']})" if benchmark.get("detail") else ""
        return full_run(f"no benchmark verdict for the head{detail}: dispatch "
                "the benchmark workflow for it", extra)
    if status == "none":
        return full_run("the latest benchmark run was narrowed: dispatch a "
                "full one for the head", extra)
    if status in ("incomplete", "pass-partial"):
        missing = benchmark.get("missing") or []
        rows = (f" (missing: {'; '.join(missing[:3])}"
                f"{', …' if len(missing) > 3 else ''})" if missing else "")
        return full_run(f"the benchmark verdict is {status}{rows}: dispatch "
                "a full run for the head", extra)
    if status == "unclear":
        # Rows not shown within their tolerance, even on both measurements
        # when their jobs measured them again. The first time, a full run
        # measures them again; after a full run dispatched for the head, the
        # rows are likely a slowdown near its tolerance, so the next step
        # is to find out why, not to dispatch again. Nothing found, they
        # are measured one last time.
        unclear = [f"{row['platform']}, {row['tool']}, {row['label']}"
                   for row in benchmark.get("unclear") or []]
        rows = (f" ({'; '.join(unclear[:3])}"
                f"{', …' if len(unclear) > 3 else ''})" if unclear else "")
        if benchmark.get("dispatched"):
            if pr["no_slowdown"]:
                return measured_again(
                    f"the benchmark verdict is unclear{rows}", extra)
            return ("fix", f"the benchmark verdict is unclear{rows} after a "
                    "full run dispatched for the head: find out why (each "
                    "row's interval and tolerance are in the verdict)",
                    extra)
        return full_run(f"the benchmark verdict is unclear{rows}: dispatch "
                "a full run for the head, which measures those rows again",
                extra)
    # Both depend on the targets the judge was given: one that judged others
    # than the body now names says nothing about the claim.
    judged = judged_targets(benchmark)
    if (status in ("pass", "no-gain") and judged is not None and
            judged != claimed_targets(pr["targets"])):
        return ("fix", "the body's Benchmark-Targets line is not what "
                f"the {status} verdict judged "
                f"({'; '.join(judged) or 'no target'}): dispatch a full "
                "run for the head", extra)
    if status == "no-gain":
        return no_gain(pr, benchmark, extra)
    if status == "regression" and pr["no_slowdown"]:
        return measured_again("the benchmark verdict is regression", extra)
    if status not in ("pass", "not-needed", "judge-changed"):
        detail = f" ({benchmark['detail']})" if benchmark.get("detail") else ""
        return ("fix", f"the benchmark verdict is {status}{detail}: find "
                "out why", extra)

    if not events:
        due = "review", "ready for its first review", 1
    else:
        current = same_commit(last["head"], pr["head"])
        answered = not current or posts_by.get("implementation", "") > (
            last["time"])
        rounds = max((e.get("round", 0) for e in events), default=0)
        # Not answered, yet no fix is due: the round raised no points
        # (idle_round), and the gate it waited for is known.
        done = "was answered" if answered else (
            "raised no points and the gate is known")
        if last["kind"] == "lgtm":
            if current and pr["lgtm_comment"]:
                return "none", WAITS_FOR_MERGE, extra
            due = ("final-check", "the LGTM on the head is not finished (its "
                   "comment)" if current else "new commits since the LGTM",
                   "final")
        elif fix_capped(pr, max_rounds):
            return ended("left to the owner: the last review asks for "
                         f"more fixes than the {max_rounds} it gets")
        elif grown_past(pr, max_rounds):
            due = ("final-check", f"the final check ended its {rounds} "
                   f"rounds, and it now gets {max_rounds}", rounds + 1)
        elif last["kind"] == "final" and not answered and last["not_ready"]:
            return ended("the final check left it to the owner")
        elif answer := review_answer(pr, posts_by):
            return "fix", answer, extra
        elif last["kind"] == "round" and rounds < max_rounds:
            due = "final-check", f"round {rounds} {done}", rounds + 1
        else:
            due = ("final-check", f"round {rounds} of {max_rounds} {done}: "
                   "only the final check is left", "final")
    action, reason, round_ = due
    if review_capped(pr, max_rounds):
        return ended(f"left to the owner: it had the {max_rounds + 1} "
                     "reviews it gets")
    if pr["draft"]:
        if extra["mark_ready"]:
            return ("ready", f"{reason}, but it is a draft: mark it ready for "
                    "review", {**extra, "round": round_})
        return ("none", "a draft the owner made, or one left to them: "
                "reviewed once they mark it ready", extra)
    return action, reason, {**extra, "round": round_}


def needs_merge(pr):
    """Whether the pull request needs a merge, and whose it is: "agent",
    "owner" (merge_left), or None."""
    posts_by = last_posts(pr)
    if not merge_fix(pr, posts_by):
        return None
    return "owner" if merge_left(pr, posts_by) else "agent"


def rounds_for(pr):
    """Review rounds, by changed lines (ROUNDS_BY_SIZE, MAX_ROUNDS), for
    every pull request; once a round is posted, never fewer than the
    largest N a round was tagged with ("round k of N"): N never shrinks as
    fixes change the pull request, but grows with it, or with a larger
    table. A design gets designs.ROUNDS, whatever its length, and one more
    after a final check that left it little to fix (design_events)."""
    if pr["design"]:
        return designs.ROUNDS + any(e.get("extra") for e in pr["reviews"])
    size = next((rounds for most, rounds in ROUNDS_BY_SIZE
                 if pr["changed"] <= most), MAX_ROUNDS)
    tagged = max((e["of"] for e in pr["reviews"]
                  if e["kind"] == "round" and e.get("of")), default=0)
    return min(max(tagged, size), MAX_ROUNDS)


def step_for_pr(state, pr, now):
    """Attach the PR and gate evidence to a review or repair decision."""
    action, reason, extra = decide_pr(pr, now)
    decision = {"action": action, "pr": pr["number"], "reason": reason,
                **extra, "url": pr["url"], "title": pr["title"],
                "branch": pr["branch"], "opted_in": pr["opted_in"],
                "changed": pr["changed"],
                "head": pr["head"], "draft": pr["draft"],
                "mergeable_state": pr["mergeable_state"],
                "base": pr["base"],
                "judge_changed": not extra["approvable"],
                "docs_only": pr["docs_only"], "design": pr["design"],
                "targets": pr["targets"],
                "ci": pr["ci"], "benchmark": pr["benchmark"],
                "open_threads": pr["open_threads"],
                "rounds_used": max((e.get("round", 0) for e in pr["reviews"]),
                                   default=0)}
    if pr["mergeable_unknown"]:
        decision["reason"] += ("; GitHub has not said yet whether the "
                               f"branch conflicts with {base_name(pr)}")
    limit = state.get("max_auto", 1)
    if len(state["auto"]) > limit:
        decision["others"] = state["auto"][limit:]
        decision["reason"] += (f"; {len(state['auto']) - limit} more auto/ "
                               f"pull requests are open: at most {limit} "
                               "should be")
    waiting = [item for item in state["upstream"] if not item["covered_by"]]
    if waiting:
        decision["upstream"] = waiting
    if state.get("unchecked"):
        decision["unchecked"] = state["unchecked"]
    return decision


def main_fix(state):
    """A fix-ci step for main from its latest finished run (main_ci, which
    next_step.main_ci reads apart from the CI scan) when the CI scan could
    not read main, as scan_main() leaves it to: without one, a red main
    would stall both loops, since research waits for green CI. None when
    main is not known to fail."""
    main = state.get("main_ci")
    if not main or main["conclusion"] not in FAILED:
        return None
    return {"action": "fix-ci", "pr": None,
            "reason": f"CI fails on main at {main['head'][:7]}, and the CI "
            "scan could not read it: fix it",
            "failure": {"target": "main", "pr": None, "branch": "main",
                        "head": main["head"], "url": main.get("url"),
                        "failed": [], "covers": [],
                        "cause": "the CI scan could not read main's jobs",
                        "fix_branch": ci_failures.FIX_CI_PREFIX +
                        main["head"][:7]}}


def decide(state, now, fallback=None):
    """Prefer conflicts, then the first actionable PR. Check CI priorities
    before returning. Only the legacy combined CLI supplies a fallback."""
    ci = state.get("ci")
    if ci and ci["main_read"]:
        state = {**state, "main_ci": None}
    merges = {pr["number"]: needs_merge(pr) for pr in state["prs"]}
    merging = [pr for pr in state["prs"] if merges[pr["number"]] == "agent"]
    step, waiting = None, []
    for pr in merging[:1] or state["prs"]:
        step = step_for_pr(state, pr, now)
        if step["action"] != "none":
            break
        waiting.append({"pr": pr["number"], "reason": step["reason"]})
    if merging[1:]:
        step["merges_waiting"] = [pr["number"] for pr in merging[1:]]
    if step is None or step["action"] == "none":
        # Only the combined CLI's fallback opens new work, which needs a free
        # research slot. main_fix's auto/fix-ci- pull request takes no slot,
        # so it comes at any capacity.
        room = len(state["auto"]) < state.get("max_auto", 1)
        quiet = None if fallback else main_fix(state)
        if quiet is None and (step is None or room):
            quiet = (fallback(state) if fallback else
                     {"action": "none", "pr": None,
                      "reason": "no review or repair is due"})
        if quiet is not None:
            step = quiet
            if waiting:
                step["prs_waiting"] = waiting
    left = [number for number, whose in merges.items() if whose == "owner"]
    if left:
        step["merges_left"] = left
    decision = ci_failures.decide(ci, step, now)
    if state.get("ci_error"):
        decision["ci_errors"] = [state["ci_error"]]
    return decision

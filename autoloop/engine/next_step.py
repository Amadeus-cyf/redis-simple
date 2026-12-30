#!/usr/bin/env python3
"""Decides the automation's next step from GitHub, and prints it as JSON.

The research workflow passes --loop research to open new work. The review
workflow passes --loop review to maintain existing PRs and repair CI.
Without --loop, show the combined queue for older callers and diagnostics.

  action        what the run does
  fix-ci        before any other step: CI fails on main's head or an open
                pull request's from this repository (never a fork's), and
                no rerun or earlier answer is due: the fix agent
                fixes it ("failure" says where, and a hint at the cause)
  fix-flake     instead of none or implement: a ci job failed and then
                passed on a rerun, on main or on two branches, in the last
                week: the fix agent looks for its cause
  upgrade       a research slot is free (fewer open auto/ pull requests
                than --max-auto) and a tracked dependency
                (check_upstream.py's --json, given with --upstream) is
                behind: the research agent moves to it (with --loop
                research, once CI passed on main's head, as for implement)
  implement     with capacity and green main CI, the research agent
                can open one new PR for a feature or optimization
  fix           the open pull request needs its fix agent: CI
                fails, the benchmark verdict is not "pass" (a "no-gain"
                only when it measured Linux alone, or an earlier head
                passed: "passed_before"), it needs a merge (it conflicts
                with its base, its base branch's pull request merged, or
                main changed a definition that an improvement changes),
                a review round with points or the owner's comment is
                unanswered, or the model judge flagged its change to the
                agents ("flags": the head it graded and what it flagged)
                and no answer names that head ("then": the step they came
                before, if any). "mark_ready": it marks the draft ready
                once done
  close         a full benchmark run's verdict on the open pull request's
                head is "no-gain" on the targets its body names, and no
                earlier head passed on them (or one did, and a commit was
                dropped or reverted for it since): the fix agent
                closes it, an auto/ one or a labeled one. Or the rounds
                of a design that never had an LGTM ended: the design agent
                closes it (designs.py)
  ready         a review is due, but the pull request is a draft whose turn
                is the fix agent's (mark_ready: before its first
                review, an opted-in one's too, or after a review that asks
                for fixes): the fix agent marks it ready for
                review
  review        the open pull request, ready for review (not a draft), is
                ready for its first review
  final-check   the open pull request, ready for review, answered a review
                round, its round raised no points and the gate is known, or
                it changed after an LGTM: the review agent checks the fixes
                ("round" is the round it posts, or "final" once no round is
                left)
  none          nothing to do: CI or the benchmark is still running (after a
                round that raised no points too), no CI runs on the pull
                request (one into another branch than main waits for its
                base branch's pull request to merge), or it waits for the
                owner (an LGTM, a draft the owner made after an LGTM or a
                round that raised no points, a final check that left it to
                them, or the review and fix caps)

A round raised no points when it left the fix agent nothing to
answer: its tag ends " · no points" (a round posted before that suffix
existed: its body says "no new point"), its body lists no must-fix or
should-fix point and none still open, and none of the review agent's
must-fix or should-fix inline threads is open (a nit's thread never holds a
round). The body is read with review_body.py, as review_loop.py's table
reads it; a check that names an earlier point by its label (`- 1.3: still
open`) takes the severity of the point the table labels so, and one that
names no known point counts. A thread is open until the review agent's
latest reply in it is "verified in", "accepted", or "left for the owner".
Such a round is not answered by a fix: it waited only for CI and the
benchmark, so the review agent checks the head again once they are done,
and a merge's "also" does not list it (idle_round). It asks for no fix
(asks_fix), so it leaves the pull request ready: a draft after it is the
owner's, and a post after it (a merge's, a CI fix's) is not one of the N
fixes.

The pull requests the automation drives are its auto/ ones from this
repository, and any other from this repository labeled
ci_failures.OPT_IN_LABEL ("opted_in"): auto-loop.yml labels each once it is
ready for review, and only the owner's side can add or remove the label.
An auto/fix-ci- or auto/fix-flake- pull request (ci_failures.py), the
week's nits (auto/nits-, nits.py) and an opted-in one do not count toward
the --max-auto auto/ pull requests below. They are handled first (fixes,
then the nits' and opted-in pull requests, oldest first), then the auto/
ones, each when the ones before it have nothing to do.
--loop review also reads the week's improvement while it waits for its
proofs (an unlabeled improve/ draft with no review,
review_step.proving_drafts), only to merge its base: a conflict stops the
CI a proof waits for. Its other steps wait for improve_evals.py.
--loop review ends there, or at main's fix-ci when the CI scan could not
read main (review_step.main_fix, at any number of open auto/ pull
requests); --loop research reads none of them, and gives upgrade or
implement whenever a research slot is free; without --loop, upgrade or
implement follows when nothing else is due and a slot is free.

A draft is the fix agent's turn, and a pull request ready for
review the review agent's: review and final-check are only for one that
is not a draft, and a draft gets fix and ready steps only. Whoever
implements a pull request (the research agent, the fix agent or a session
that opened it, labeled or not) opens it as a draft and marks it ready
once the initial implementation is done, never waiting for CI, and the
fix agent marks it ready after each fix; the review agent
changes it back to draft when a review leaves points to fix, and leaves it
ready with an LGTM. So a draft before its first review is always the
fix agent's turn: an auto/ one's, an opted-in one's
(mark_ready: the label is the owner's go-ahead), or any other draft --pr
names, such as a session's. A draft after an LGTM or a round that
raised no points, which the owner made a draft, or one a not-ready final
check or the caps left to the owner (mark_ready false) waits until the
owner marks it ready. Making a draft does not pause one whose last review
asks for fixes: the next fix or ready step marks it ready again, so the
owner pauses it by closing it, or by removing the label from an opted-in
one. A fix-ci decision (ci_failures.py) carries no mark_ready: its fix
leaves the draft state, and since its comment answers the review before
it, the next run's ready step marks the draft ready (the fix
agent answers that review's points first).

A pull request gets review rounds N by its size (ROUNDS_BY_SIZE: its added
and deleted lines), whatever it changes; once a round is posted, N is
never less than the largest its rounds were tagged with ("round k of N"),
so it never shrinks, but grows with the size or a larger table
(rounds_for), and a loop the rounds of a smaller N ended goes on
(grown_past). With N rounds, it gets at most N + 1 reviews (N rounds and
the final check) and N fixes of what reviews asked for (counted); past
them, it is left to the owner. A review that only re-checks merges of the
base after an LGTM (merge_only) does not count, nor does a fix that only
merges the base, fixes CI or the benchmark, or answers the owner's
comment. An LGTM on the head ends the loop. A design (designs.py) gets three
rounds at any length, and one more when its final check leaves at most two
must-fix points (design_events). One that never had an LGTM is closed when
they end, not left to the owner, unless the owner comments on it: the
design agent answers, and one more final check follows (owner_goes_on).

A merge comes before every other step, on any pull request: the first one
in that order that needs a merge (merge_fix) is handled before the others'
steps, and before ci_failures.py's fix-ci for any pull request, its own
failure included, which the merge's fix lists; only main's fix-ci comes
first, since a merge would bring main's failure in. A pull request needs
one when it conflicts with its base, a draft too (its mergeable_state may
say "draft", so mergeable is read as well), since no CI runs on a
conflicted pull request. It needs one too when its base branch's pull
request merged: with the branch kept it moves to that pull request's base
(base_merged), and when GitHub deleted the branch and moved it there
itself, it merges that base until it has (retargeted), since a squash
merge leaves the base's commits in its diff. And an improvement needs one
when main changed an agent's definition that it changes too (outdated),
since its evaluations compare its copy with main's. The reason also lists
the answers the pull request owes its posts ("also"), so one run merges and
answers. GitHub works out mergeability only when asked, so while it has
not ("mergeable" null, or "unknown") it is asked again a few times
(MERGEABLE_TRIES). When the fix agent cannot make a merge, it
says so in a comment (MERGE_LEFT) and pushes nothing; until the head
moves or the owner posts after it, that merge is left to the owner
(merge_left): the pull request gets "none", it is listed in
"merges_left", and the next pull request's merge or step comes first (the
routine's run asks again and starts it as its second agent, since no push
follows). That comment answers nothing (posts), so what the pull request
owes still waits for the run that makes the merge. routine_fire.py starts
the routine for a pull request that needs a merge when main moves, and
again when CI ends on a pull request it drives, so the merges a push to
main calls for follow each other.

At most --max-auto auto/ pull requests are open at a time (1 by default;
the coordinator passes its MAX_AUTO, 2); with more, the oldest are handled
and the others are listed. --alternatives N
prints a list: the step, then the steps that would come next with each
earlier step's pull request left out, from the state already gathered,
for a second agent to take at the same time; --pr decides for one given pull request,
on any branch, instead of the driven ones (of the CI scan, only its own
failure and main's count).
benchmark.yml skips a branch that is not an auto/ one, so there a change
that is not docs only reads "missing" until a dispatch measures it. Pull
request state always comes from GitHub, never from notes. Only REST calls
(`gh api`) are made, since GraphQL is blocked in the cloud sandbox. The
script only reads.

JSON is always printed. When the step cannot be decided (GitHub refuses, a
response has an unexpected shape), the action is "none", the reason starts
"error:", and the exit status is 1. An --upstream file that cannot be read
does not stop the decision: "upstream_error" and the reason say so. Items
check_upstream.py could not check are listed as "unchecked".

A pull_request workflow runs the pull request's own copy of benchmark.yml,
which could leave its judge-changed check out, so this script checks the
changed files itself, from main's code: a pull request that touches the
measurement scripts or the workflow is never approvable by the automation.
A verdict holds only for what it judged: editing the body's
Benchmark-Targets line starts no run, so a "pass" or "no-gain" that judged
other targets than the body now names needs a new run, and so does a
"no-gain" whose targets are unknown (only the comment was read).

A full run's "no-gain" on the targets the body names closes the pull
request (close), whoever opened it: the change does not pay off, and
nothing is tried to make it. A run that measured Linux alone (--platforms
linux; linux_only, from its Measure jobs) is judged as well and can say
"no-gain", but it is a quick look, not the gate's evidence: like its
"pass-partial", it needs a full run (fix), whose own verdict decides. A run
narrowed to some workloads gives no verdict ("none"). The one exception is
a gain a later commit lost: when an earlier head still on the branch had a
"pass" on the same targets (passed_before, the newest such head; looked up
only on a "no-gain" that closes), the step is fix, which drops that commit
(reverts it on a labeled pull request), once per passing head: a post of
the fix agent's that it dropped or reverted a commit
(LOST_GAIN), after that head's run, spends it, and the next "no-gain"
closes. When the commit cannot be dropped (the owner's, a merge of main, or
a correctness fix: one that answers a review's must-fix, fixes a bug its
message names, or adds a test that fails without it, so the gain was never
real), the agent closes the pull request instead, and says what that commit
costs. A pull_request run's head is on the run; one dispatched from main
has main's commit there, so its head is read from its report artifact
("against head `<sha7>`"). The workflow's comment counts only when the run
it names is a benchmark run of this pull request: the pull_request run on
its head, or one dispatched from main for it. A dispatch from another ref
measures and judges with that ref's scripts.

A "regression", or an "unclear" that a full run dispatched for the head gave
too, is the fix agent's to explain. When it finds no slowdown in the change,
it says so in a comment that names the head (NO_SLOWDOWN) and pushes nothing;
the step is then a full run that measures the head again (measured_again).
The coordinator starts one for a head (AGAIN_LIMIT), and a verdict that is no
better after it goes to the owner.

An upgrade is named once per release: a pull request closed without merging
that names the dependency and its latest release (the fix agent
closes one whose regression it cannot fix, or on a "no-gain" when it claims
a gain) marks that release rejected, and
the dependency is named again when upstream releases a newer one.

Usage: autoloop/engine/next_step.py [--upstream FILE] [--repository R]
                                       [--pr N]
"""

import argparse
import datetime
import json
import sys
import time
import traceback

from gh_rest import Rest, RestError
import loop_paths

loop_paths.include(loop_paths.RESEARCH, loop_paths.REVIEW,
                   loop_paths.PROJECT)
import research_step  # noqa: E402
import ci_failures  # noqa: E402
import review_step  # noqa: E402


def main_ci(rest, repository):
    """The conclusion, link, and head of main's latest finished ci run, which
    both loops read: research waits for it to pass, and the review loop
    falls back on it when the CI scan cannot read main (review_step.main_fix).
    A newer push cancels an older run, so cancelled runs say nothing about
    main."""
    runs = rest.get(f"repos/{repository}/actions/workflows/ci.yml/runs"
                    "?branch=main&per_page=30")["workflow_runs"]
    done = [run for run in runs if ci_failures.on_main(run) and
            run["status"] == "completed" and run["conclusion"] != "cancelled"]
    if not done:
        return None
    run = max(done, key=lambda r: r["created_at"])
    return {"conclusion": run["conclusion"], "url": run.get("html_url"),
            "head": run["head_sha"]}


def gather(rest, repository, upstream=None, root=review_step.ROOT, sleep=time.sleep,
           number=None, max_auto=1, loop=None):
    """What the decision reads: the driven pull requests' states, in the
    order they are handled (review_step.handled(), and with loop "review"
    the improvement that waits for its proofs after them), or with number,
    that pull request's alone (any branch's)."""
    pulls = rest.get_all(f"repos/{repository}/pulls?state=open")
    order, auto = review_step.handled(pulls, repository, max_auto)
    if loop == "review":
        upstream = None
        if number is None:
            order += review_step.proving_drafts(rest, repository, pulls)
    if loop == "research":
        # Research needs capacity, main's health and duplicate checks.
        # A large review queue or a broken PR API must not choose its task.
        order = []
    # "auto" counts toward the --max-auto auto/ pull requests; "prs" is the
    # order the pull requests are handled in. With number, that pull
    # request is both, alone, so no upgrade or implement step follows it.
    counted = [p["number"] for p in auto]
    numbers = [p["number"] for p in order]
    if number is not None:
        counted, numbers = [number], [number]
    state = {"auto": counted, "max_auto": max_auto,
             "upstream": research_step.mark_covered(upstream, pulls),
             "unchecked": research_step.unchecked(upstream),
             "prs": [review_step.pr_state(rest, repository, n, root, sleep)
                     for n in numbers]}
    if loop != "review" and len(counted) < max_auto and number is None:
        state["main_ci"] = main_ci(rest, repository)
        if loop == "research":
            state["main_head"] = rest.get(
                f"repos/{repository}/git/ref/heads/main")["object"]["sha"]
        if any(not item["covered_by"] for item in state["upstream"]):
            research_step.mark_rejected(state["upstream"], rest.get_all(
                f"repos/{repository}/pulls?state=closed"))
    if loop:
        state["loop"] = loop
    if loop == "review" and number is None:
        # The CI scan reads main too; this read is what main_fix() falls
        # back on when it cannot.
        state["main_ci"] = main_ci(rest, repository)
    if loop != "research":
        review_step.add_ci(state, rest, repository, pulls)
    return state


def combined_fallback(state):
    """Retain the diagnostic queue's old behavior when --loop is omitted."""
    if state.get("main_ci") and state["main_ci"]["conclusion"] in review_step.FAILED:
        return {"action": "implement", "pr": None,
                "reason": "CI fails on main: fix it",
                "main_ci": state["main_ci"]}
    return research_step.choose(state)


def decide(state, now):
    """A scoped run can only take work from its own loop."""
    if state.get("loop") == "research":
        return research_step.decide(state)
    if state.get("loop") == "review":
        return review_step.decide(state, now)
    return review_step.decide(state, now, fallback=combined_fallback)


def leave_out(state, gone):
    """The state without the pull requests that `gone(number, head)` names:
    neither their steps nor their failures in the CI scan, whose fix-ci
    would come before every other pull request's step."""
    left = {**state, "prs": [pr for pr in state["prs"]
                             if not gone(pr["number"], pr.get("head"))]}
    scan = state.get("ci")
    if scan and scan.get("pulls"):
        left["ci"] = {**scan, "pulls": [
            target for target in scan["pulls"]
            if not gone(target["pr"], target.get("head"))]}
    return left


def alternatives(state, now, count):
    """decide()'s step, then the steps that would come next with each
    earlier step's pull request left out, up to `count` in all: what a
    second agent may take at the same time. After a step with no pull
    request (a CI fix the scan found, or new work), the next is decided
    once more without the CI scan's steps, so the pull requests' steps
    behind it show. No request is made again: the gathered state is
    decided anew."""
    if state.get("loop") == "research":
        return [decide(state, now)]
    decisions, skip, quiet = [], set(), False
    for _ in range(count):
        current = leave_out(state, lambda number, _: number in skip)
        if quiet:
            current.update(ci=None, main_ci=None)
        decision = decide(current, now)
        if decisions and ((decision.get("action"), decision.get("pr")) ==
                          (decisions[-1].get("action"),
                           decisions[-1].get("pr"))):
            break
        decisions.append(decision)
        if decision.get("pr") and decision["pr"] not in skip:
            skip.add(decision["pr"])
        elif quiet:
            break
        else:
            quiet = True
    return decisions


def read_upstream(path):
    """check_upstream.py's --json output, and why it could not be read."""
    try:
        with open(path) as file:
            upstream = json.load(file)
    except (OSError, ValueError) as error:
        return None, f"{path}: {error}"
    if not isinstance(upstream, dict):
        return None, f"{path}: not check_upstream.py --json output"
    return upstream, None


def skipped(pull, head, skips):
    """Whether a --skip "N" or "N@SHA" names pull request `pull` at its
    `head`: a new head is a new step, so the pull request counts again."""
    for skip in skips:
        number, _, sha = skip.partition("@")
        if (number.isdigit() and int(number) == pull and
                (head or "").startswith(sha)):
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--loop", choices=("research", "review"),
                        help="restrict decisions to new work or review and repair")
    parser.add_argument("--upstream", help="check_upstream.py --json output")
    parser.add_argument("--repository", default=review_step.REPOSITORY)
    parser.add_argument("--skip", action="append", default=[],
                        metavar="N[@SHA]", help="leave out pull request N "
                        "while its head starts with SHA (any head when no "
                        "SHA is given): one the coordinator handed to the "
                        "owner, so it does not hold up the others")
    parser.add_argument("--pr", type=int, help="decide for this pull "
                        "request (any branch) instead of the oldest open "
                        "auto/ one")
    parser.add_argument("--max-auto", type=int, default=1,
                        help="open auto/ pull requests allowed (default 1)")
    parser.add_argument("--alternatives", type=int, default=0,
                        help="print a list of up to N steps, each leaving "
                        "out the earlier ones' pull requests")
    arguments = parser.parse_args()
    if arguments.loop == "research" and arguments.pr:
        parser.error("--pr belongs to the review loop")
    upstream, upstream_error = None, None
    if arguments.upstream and arguments.loop != "review":
        upstream, upstream_error = read_upstream(arguments.upstream)
    # The routine reads this output to choose its agent, so whatever goes
    # wrong still prints a decision: one that starts nothing.
    try:
        state = gather(Rest(), arguments.repository, upstream,
                       number=arguments.pr, max_auto=arguments.max_auto,
                       loop=arguments.loop)
        # With --pr, another pull request's fix-ci is no answer: Record
        # would take it for progress on this one.
        state = leave_out(state, lambda number, head: (
            arguments.pr not in (None, number) or
            skipped(number, head, arguments.skip)))
        now = datetime.datetime.now(datetime.timezone.utc)
        if arguments.alternatives > 0:
            print(json.dumps(alternatives(state, now, arguments.alternatives),
                             indent=1, ensure_ascii=False))
            return 0
        decision = decide(state, now)
    except Exception as error:  # pylint: disable=broad-except
        if not isinstance(error, RestError):
            traceback.print_exc()
            error = f"{type(error).__name__}: {error}"
        print(json.dumps({"action": "none", "pr": None,
                          "reason": f"error: {error}"}, indent=1,
                         ensure_ascii=False))
        return 1
    if upstream_error:
        decision["upstream_error"] = upstream_error
        decision["reason"] += ("; the upstream check could not be read, so "
                               f"no upgrade is seen ({upstream_error})")
    print(json.dumps(decision, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

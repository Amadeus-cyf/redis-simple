"""Read only terminal quota signals from the action's execution file.

Return None for a normal run, zero for a limit with an unknown reset, or
the reported reset in Unix seconds. A tool reading the ledger can mention
a limit anywhere in the transcript. That alone must never stop the queue.

The same file carries the service's own count of the week's quota with
every turn (weekly). The coordinator holds the agents while that count
runs ahead of an even pace (pace), so the quota lasts until its reset: a
week's quota used up in three days stopped every agent for the other four
(2026-12-18 to 2026-12-22).

automation.yml also runs this file on its own (`python3 -I`), where no
module beside it is found: import those only in the functions that use
them.
"""

import datetime
import json
import os
import re
import sys

FALLBACK = datetime.timedelta(minutes=30)
LONG_WAIT = datetime.timedelta(hours=1)
WEEK = datetime.timedelta(days=7)
# The share of a week's quota the agents may use ahead of an even pace: a
# backlog can be worked off as a week starts, and what is left is spread
# evenly up to the reset.
HEAD_START = 0.2


def rejection(events):
    if not isinstance(events, list) or not events:
        return None
    last = events[-1]
    if not isinstance(last, dict):
        return None
    if last.get("type") == "result" and last.get("is_error") is False:
        return None
    for event in reversed(events):
        if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
            continue
        info = event.get("rate_limit_info")
        if isinstance(info, dict) and info.get("status") == "rejected":
            reset = info.get("resetsAt")
            return reset if type(reset) is int and 0 < reset < 10**11 else 0
        break
    # Older transcripts may have only a terminal error.
    if last.get("type") == "result" and last.get("is_error") is True:
        message = last.get("result")
        if isinstance(message, str) and re.search(
                r"usage limit|hit your [a-z0-9-]+ limit|rate_limit_error",
                message, re.IGNORECASE):
            return 0
    return None


def share(value):
    """A share of a quota, 0 to 1, or None for what is not one. At a limit
    the service reports 1 or a little more (1.01 on 2026-12-17), which is
    all of it."""
    if type(value) in (int, float) and 0 <= value <= 2:
        return min(float(value), 1.0)
    return None


def weekly(events):
    """The transcript's last reading of the week's quota: the share of it
    that is used (0 to 1) and its reset in Unix seconds, or None when the
    transcript holds none. Every rate limit event carries both windows
    (`unifiedWindows`); one about the weekly window alone counts too."""
    if not isinstance(events, list):
        return None
    for event in reversed(events):
        if (not isinstance(event, dict) or
                event.get("type") != "rate_limit_event"):
            continue
        info = event.get("rate_limit_info")
        if not isinstance(info, dict):
            continue
        windows = info.get("unifiedWindows")
        window = None
        if isinstance(windows, dict):
            window = windows.get("seven_day")
        elif info.get("rateLimitType") == "seven_day":
            window = dict(info)
            if info.get("status") == "rejected":
                window["utilization"] = 1
        if not isinstance(window, dict):
            continue
        used, reset = share(window.get("utilization")), window.get("resetsAt")
        if used is not None and type(reset) is int and 0 < reset < 10**11:
            return used, reset
    return None


def pace(reading, now):
    """When the agents may next start under the week's pace: None for now,
    else the time from which the pace allows what `reading` (weekly's)
    says is used.

    The pace is a straight line from HEAD_START as the week's window opens
    to the whole quota at its reset. A reading of a window that has ended,
    or of none, holds nothing: the first agent of a week reads the new
    one."""
    if not reading:
        return None
    used, reset = reading
    end = reset_time(reset, now)
    if end is None:
        return None
    elapsed = min(max(1 - (end - now) / WEEK, 0), 1)
    if used <= HEAD_START + (1 - HEAD_START) * elapsed:
        return None
    return end - WEEK * (1 - min((used - HEAD_START) / (1 - HEAD_START), 1))


def reset_time(value, start):
    """Reject stale, implausibly distant or malformed reset timestamps."""
    if type(value) is int and start.timestamp() < value <= (
            start + datetime.timedelta(days=8)).timestamp():
        return datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
    return None


def daily_limit(value):
    """A positive explicit cap opts in. Empty, invalid and zero stay off."""
    return int(value) if re.fullmatch(r"[1-9]|1[0-2]", value) else 0


def available(limit, today, key, *, issued=()):
    """Stop after an unavailable fallback, or one attempt per step per day."""
    # A request that went stale after upload may already have started.
    used = [row for row in today if row.get("provider") == "codex" and
            (row.get("outcome") != "fallback-stale" or row.get("run") in issued)]
    return len(used) < limit and not any(
        row.get("outcome") == "fallback-unavailable" or row.get("key") == key
        for row in used)


def main():
    try:
        with open(os.environ["TRANSCRIPT"], encoding="utf-8") as file:
            reset = rejection(json.load(file))
    except (KeyError, OSError, ValueError):
        return
    if reset is not None:
        print("limit=true")
        print(f"reset={reset}")


def judge_changed(step):
    """The trusted file check also catches a changed judge reporting a pass."""
    return (bool(step.get("judge_changed")) or
            step.get("benchmark", {}).get("status") == "judge-changed")


def review_gates_pass(step):
    """Both reviewers can report findings on a judge change. Neither can
    sign off on it, even if the changed workflow reports a pass."""
    approvable = not judge_changed(step)
    return (step.get("approvable") is approvable and
            step.get("ci", {}).get("state") == "success" and
            step.get("benchmark", {}).get("status") in ("pass", "not-needed", "judge-changed"))


def eligible(step, head, branch, main):
    """Only handle steps whose exact destination can be checked again, and
    no design or phase of one (designs.py): Codex is not told of the design
    and cannot change it."""
    import designs  # Not found when the workflow runs this file on its own.
    action, pr = step.get("action"), step.get("pr")
    if step.get("dispatch") or step.get("merge") or step.get("ci_errors"):
        return False
    if step.get("phase") or (branch or "").startswith(designs.BRANCHES):
        return False
    if step.get("flags"):       # Codex's context leaves the scorecard out.
        return False
    if pr is None:
        if action == "fix-ci":
            failure = step.get("failure", {})
            return (failure.get("target") == "main" and failure.get("head") == main
                    and failure.get("fix_branch") == "auto/fix-ci-" + main[:7])
        if action == "fix-flake":
            source = step.get("flake", {}).get("head", "")
            return (bool(re.fullmatch("[0-9a-f]{40}", source)) and
                    step.get("fix_branch") == "auto/fix-flake-" + source[:7])
        # Each upgrade needs a file outside the fallback publisher's allowlist.
        # Wait for Claude before spending an attempt on an unpublishable patch.
        return action == "implement" and not step.get("main_ci")
    target = step.get("failure", {}) if action == "fix-ci" else step
    if (not head or target.get("head") != head or not branch or
            target.get("branch") != branch or branch in ("main", "auto-research-state")
            or step.get("base", "main") != "main"):
        return False
    # Only opted-in PRs get the judge-change exception. An auto/ branch
    # cannot change its own judge, even if it carries the opt-in label.
    if judge_changed(step) and (branch.startswith("auto/") or step.get("opted_in") is not True
                                or step.get("approvable") is not False or action == "close"):
        return False
    if action in ("review", "final-check"):
        return (not step.get("draft") and step.get("open_threads") == 0 and
                step.get("base") == "main" and review_gates_pass(step))
    if action == "ready":
        return bool(step.get("draft") and step.get("mark_ready"))
    if action == "close":
        verdict = step.get("benchmark", {})
        return (verdict.get("status") == "no-gain" and
                verdict.get("platforms") != "linux" and bool(verdict.get("targets")))
    if action == "fix-ci":
        return (target.get("pr") == pr and
                target.get("target") in ("auto", "opted-in"))
    return action == "fix" and step.get("base") == "main"


if __name__ == "__main__":
    main()

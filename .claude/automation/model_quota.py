"""Read only terminal quota signals from the action's execution file.

Return None for a normal run, zero for a limit with an unknown reset, or
the reported reset in Unix seconds. A tool reading the ledger can mention
a limit anywhere in the transcript. That alone must never stop the queue.
"""

import datetime
import json
import os
import re
import sys

FALLBACK = datetime.timedelta(minutes=30)
LONG_WAIT = datetime.timedelta(hours=1)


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


def reset_time(value, start):
    """Reject stale, implausibly distant or malformed reset timestamps."""
    if type(value) is int and start.timestamp() < value <= (
            start + datetime.timedelta(days=8)).timestamp():
        return datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
    return None


def daily_limit(value):
    """A positive explicit cap opts in. Empty, invalid and zero stay off."""
    return int(value) if re.fullmatch(r"[1-9]|1[0-2]", value) else 0


def available(limit, today, key):
    """Stop after an unavailable fallback, or one attempt per step per day."""
    # A run that found its step stale started no model and spent nothing.
    used = [row for row in today if row.get("provider") == "codex" and
            row.get("outcome") != "fallback-stale"]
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


def eligible(step, head, branch, main):
    """Only handle steps whose exact destination can be checked again."""
    action, pr = step.get("action"), step.get("pr")
    if step.get("dispatch") or step.get("merge") or step.get("ci_errors"):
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
            or step.get("base", "main") != "main" or step.get("judge_changed")):
        return False
    if action in ("review", "final-check"):
        return (not step.get("draft") and step.get("open_threads") == 0 and
                step.get("approvable") is True and step.get("base") == "main" and
                step.get("ci", {}).get("state") == "success" and
                step.get("benchmark", {}).get("status") in ("pass", "not-needed"))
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

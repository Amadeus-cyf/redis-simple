"""Read only terminal quota signals from the action's execution file.

Return None for a normal run, zero for a limit with an unknown reset, or
the reported reset in Unix seconds. A tool reading the ledger can mention
a limit anywhere in the transcript. That alone must never stop the queue.

The same file carries the service's own count of the week's quota with
every turn (weekly). The coordinator holds the agents while that count
runs ahead of an even pace (pace), so the quota lasts until its reset: a
week's quota used up in three days stopped every agent for the other four
(2026-12-18 to 2026-12-22).

automation.yml also runs this file on its own (`python3 -I`).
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
# The share up to which the phases of an approved design are built ahead of
# that pace. The rest is for the reviews and fixes of what they opened, and
# for the owner.
APPROVED_SHARE = 0.8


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


def main():
    try:
        with open(os.environ["TRANSCRIPT"], encoding="utf-8") as file:
            reset = rejection(json.load(file))
    except (KeyError, OSError, ValueError):
        return
    if reset is not None:
        print("limit=true")
        print(f"reset={reset}")


if __name__ == "__main__":
    main()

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

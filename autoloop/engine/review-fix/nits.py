"""The nits that a review left when it gave its LGTM.

    python3 autoloop/engine/review-fix/nits.py --log runs.jsonl

A nit never holds up a merge, so those of the last review are still there
once the pull request is merged. Once a week the review loop's fix agent
fixes them together, in one pull request on an auto/nits- branch
(`fix-nits`). pending() lists them, the oldest merge first: those the LGTM's
body lists, and the inline ones that nobody answered. The run log remembers
which pull requests an agent has been through (`nits`), so no nit comes
twice, fixed or not. Beyond MAX_NITS the rest is due as soon as that pull
request is merged (`nits_left`), not a week later.

Left out are the pull requests for nits themselves, or each would bring the
next, and the evaluation cases, which nobody may change once merged.

Prints the step, or why there is none. It only reads.
"""

import argparse
import datetime
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import loop_paths

loop_paths.include(loop_paths.REVIEW, loop_paths.IMPROVE)
import improve_step
import next_step
import review_body
import review_loop
import review_step
from gh_rest import Rest, RestError

ACTION = "fix-nits"
PREFIX = review_step.NITS_PREFIX
SKIPPED = (PREFIX, "cases/")
# One small pull request: what a review of it still reads with care.
MAX_NITS = 20
# A week, less the hours by which a turn can come earlier in the day.
SPACING = datetime.timedelta(days=6, hours=12)
# How far back a turn looks. Later, most nits no longer fit the code.
WINDOW = datetime.timedelta(days=14)
TEXT = 1500
# A body's line that only points to the inline nit it is about: by its label
# in the review's table (`1.2: ...`), or in so many words.
POINTER = re.compile(r"\W*(?:\d+|LGTM|Final)\.\d+\b|.*\(inline\)",
                     re.IGNORECASE)
# An agent that ended so has been through its list.
TAKEN = frozenset({"success", "rejected"})


def turns(log):
    """The run log's lines of the turns that went through their list."""
    return [row for row in log if row.get("action") == ACTION and
            row.get("outcome") in TAKEN]


def due(log, now):
    """Whether a week has passed since the last turn, or it left some."""
    last = max(turns(log), key=lambda row: row["time"], default=None)
    return (last is None or bool(last.get("nits_left")) or
            improve_step.moment(last["time"]) <= now - SPACING)


def of_pull(reviews, comments):
    """The nits that the LGTM on a merged pull request left, each with its
    text and, for an inline one, its file."""
    ours = sorted((row for row in reviews if review_step.by_review_agent(row)),
                  key=lambda row: row.get("submitted_at") or "")
    tagged = [(review_loop.parse_tag(row["body"]), row) for row in ours]
    tagged = [(tag, row) for tag, row in tagged if tag]
    if not tagged or tagged[-1][0]["kind"] != "lgtm":
        return []
    inline = []
    answered = {row.get("in_reply_to_id") for row in comments
                if review_loop.poster(row.get("body"), row["user"]["login"],
                                      row.get("author_association"))}
    for row in comments:
        point = (not row.get("in_reply_to_id") and
                 review_step.by_review_agent(row) and
                 review_step._POINT.match(review_step.first_line(row["body"])))
        if (point and review_body.severity_name(point[1]) == "nit" and
                row["id"] not in answered):
            text = row["body"].split("\n", 1)[-1]
            inline.append({"nit": improve_step.clip(text, TEXT),
                           "file": row["path"], "url": row.get("html_url")})
    return [{"nit": improve_step.clip(text, TEXT)}
            for severity, text in review_body.listed(tagged[-1][1]["body"])
            if severity == "nit" and not (inline and POINTER.match(text))
            ] + inline


def merged(rest, now, repository):
    """The pull requests into main merged within WINDOW, from the
    repository's own branches, the oldest merge first."""
    found, page = [], 1
    while page <= 5:
        rows = rest.get(f"repos/{repository}/pulls?state=closed&base=main"
                        f"&sort=updated&direction=desc&per_page=100"
                        f"&page={page}")
        found += rows
        if (len(rows) < 100 or
                improve_step.moment(rows[-1]["updated_at"]) < now - WINDOW):
            break
        page += 1
    return sorted((pull for pull in found if pull.get("merged_at") and
                   improve_step.moment(pull["merged_at"]) > now - WINDOW and
                   (pull["head"].get("repo") or {}).get("full_name") ==
                   repository and
                   not pull["head"]["ref"].startswith(SKIPPED)),
                  key=lambda pull: pull["merged_at"])


def pending(rest, log, now, repository):
    """(The week's step, why), or (None, why there is none)."""
    if not due(log, now):
        return None, "done this week"
    try:
        for pull in rest.get_all(f"repos/{repository}/pulls?state=open"):
            if pull["head"]["ref"].startswith(PREFIX):
                return None, f"#{pull['number']} is still open"
        ci = next_step.main_ci(rest, repository)
        head = rest.get(f"repos/{repository}/git/ref/heads/main"
                        )["object"]["sha"]
        if not ci or ci["conclusion"] != "success" or ci["head"] != head:
            return None, "waiting for green CI on main"
        seen = {number for row in turns(log) for number in row["nits"]}
        found, pulls, left = [], [], 0
        for pull in merged(rest, now, repository):
            number = pull["number"]
            if number in seen:
                continue
            if len(found) >= MAX_NITS:
                left += 1
                continue
            base = f"repos/{repository}/pulls/{number}"
            nits = of_pull(rest.get_all(f"{base}/reviews"),
                           rest.get_all(f"{base}/comments"))
            pulls.append(number)
            found += [{"pr": number, **nit} for nit in nits]
    except (RestError, KeyError, TypeError, ValueError) as error:
        return None, f"GitHub could not say: {improve_step.clip(error, 200)}"
    if not found:
        return None, "no merged pull request left a nit"
    count = len({nit["pr"] for nit in found})
    reason = (f"{len(found)} nit{'s' * (len(found) != 1)} that came with the "
              f"LGTM of {count} merged pull request{'s' * (count != 1)}")
    return {"action": ACTION, "pr": None, "reason": reason, "nits": found,
            "nits_from": pulls, "nits_left": left}, reason


def main():
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n", maxsplit=1)[0])
    parser.add_argument("--log", required=True, help="a run log (runs.jsonl)")
    parser.add_argument("--repository", default=improve_step.REPOSITORY)
    arguments = parser.parse_args()
    with open(arguments.log, encoding="utf-8") as file:
        log = [json.loads(line) for line in file if line.strip()]
    step, why = pending(
        Rest(), [row for row in log if (row.get("ref") or "main") == "main"],
        datetime.datetime.now(datetime.timezone.utc), arguments.repository)
    print(json.dumps(step or {"action": "none", "reason": why}, indent=1,
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""What the loops that open new work still owe, research and self-improve,
whatever ended the runs that were to do it.

No run hands its work to the next one in a message, since a message is lost
with the run that carries it: when main's CI is red, GitHub cannot answer,
or a newer run takes the place of one that waits. Every wake works it out
again, from what outlasts a run:

- the owner's dispatches, which GitHub keeps as the workflow's runs;
- the run log, which says what an agent has taken since;
- main's designs and the open pull requests (designs.py).

Each piece of work is named by the hint that asks for it, as a dispatch
would: `design:<feature or design>`, or TURN for the loop's ordinary turn.
"""

import datetime
import re

import loop_paths

loop_paths.include(loop_paths.REVIEW)
import ci_failures  # noqa: E402
import designs  # noqa: E402

TURN = ""
RESEARCH, SELF_IMPROVE = "research", "self-improve"
WORKFLOWS = {RESEARCH: "auto-research.yml", SELF_IMPROVE: "self-improve.yml"}
# Their run-names for a dispatch.
TITLE = re.compile(r"(?:Research|Self-improve) loop: "
                   r"(?:design (?P<design>.+)|started by hand)")
# How long a request is remembered. GitHub keeps its runs for longer.
WINDOW = datetime.timedelta(days=30)
# An agent that ended so has taken its turn, or has lost one try of TRIES.
TAKEN = frozenset({"success", "rejected", "no-progress", "dry-run"})
LOST = frozenset({"failure", "cancelled", "unverified"})
TRIES = 3
# Its work is saved, and the next run goes on from it (unfinished.py).
CUT_SHORT = frozenset({"usage-limit", "refused", "unfinished"})


def moment(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def name_of(hint):
    """What makes two hints one: `design:pub/sub` is `design:pub-sub`."""
    asked = designs.requested(hint)
    return f"design:{designs.slug(asked)}" if asked else hint


def hint_of(row):
    """What a line of the run log was asked for. An older line does not say
    it (`asked`): its step does."""
    if "asked" in row:
        return name_of(row["asked"])
    if row.get("phase"):
        return f"design:{row['phase'].split('/')[0]}"
    return TURN


def runs_of(log, loop=RESEARCH, track=None):
    """The lines of that loop's runs that had an agent, or of one of its
    tracks (improve_step.TRACKS). The older lines of an improvement say
    `research` and no track: it took a turn of that loop until 2026-12, and
    fixes came first in it."""
    return [row for row in log if row.get("loop") in WORKFLOWS and
            row.get("agent") and
            (row.get("action") == "improve") == (loop == SELF_IMPROVE) and
            track in (None, row.get("track", "fixes"))]


def done(rows):
    """Whether these runs of one piece of work have ended it."""
    return (any(row.get("outcome") in TAKEN for row in rows) or
            sum(row.get("outcome") in LOST for row in rows) >= TRIES)


def cut_short(log):
    """[The hint of the last run], when it stopped with its work saved: it
    is finished before anything else begins."""
    last = next(reversed(runs_of(log)), {})
    return [hint_of(last)] if last.get("outcome") in CUT_SHORT else []


def timed_out(rest, base, job):
    """Whether a cancelled job ran out of time. Only its annotation says so
    for the whole WINDOW: GitHub forgets an older job's steps."""
    return job.get("conclusion") == "cancelled" and any(
        ci_failures.TIMEOUT_NOTE in (note.get("message") or "") for note in
        rest.get_all(f"{base}/check-runs/{job['id']}/annotations"))


def withdrawn(rest, repository, run, rows):
    """Whether the owner cancelled a run that was at work on a request: the
    dispatch itself, `run`, or a later one, a line of `rows`. GitHub cancels
    two others: one that waits when a newer one comes, which has no job yet,
    and one whose job ran out of time, which is a failed try."""
    base = f"repos/{repository}"
    numbers = [run["id"]] if run.get("conclusion") == "cancelled" else []
    numbers += [row["run"] for row in rows
                if row.get("outcome") == "cancelled" and row.get("run")]
    for number in dict.fromkeys(numbers):
        jobs = rest.get_all(f"{base}/actions/runs/{number}/jobs", key="jobs")
        if jobs and not any(timed_out(rest, base, job) for job in jobs):
            return True
    return False


def requests(rest, repository, log, now, loop=RESEARCH, track=None):
    """The hints of the owner's dispatches of a loop that no agent, or none
    on that track, has answered since, the oldest first. restart.py's are
    the bot's, and ask for nothing."""
    owner = repository.split("/")[0]
    runs = rest.get(f"repos/{repository}/actions/workflows/"
                    f"{WORKFLOWS[loop]}/runs"
                    f"?event=workflow_dispatch&branch=main&actor={owner}"
                    "&per_page=100")["workflow_runs"]
    open_ = {}
    for run in sorted(runs, key=lambda run: run["created_at"]):
        title = TITLE.fullmatch(run.get("display_title") or "")
        at = moment(run["created_at"])
        if not title or at < now - WINDOW:
            continue
        hint = f"design:{title['design']}" if title["design"] else TURN
        since = [row for row in runs_of(log, loop, track)
                 if moment(row["time"]) >= at and
                 (hint_of(row) == name_of(hint) or
                  # A design's older lines do not name what was asked for.
                  "asked" not in row and row["action"] == "design" and
                  hint.startswith("design:"))]
        open_.pop(name_of(hint), None)
        if not done(since) and not withdrawn(rest, repository, run, since):
            open_[name_of(hint)] = hint
    return list(open_.values())

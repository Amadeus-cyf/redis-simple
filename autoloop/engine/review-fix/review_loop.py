#!/usr/bin/env python3
"""Keeps one "Review loop" comment on a pull request: a table of the review
agent's rounds and the fix agent's fixes, rendered again from
GitHub on every run and edited in place.

The review agent runs it after posting a round, a final check, or the LGTM,
or editing one in place, and the fix agent after answering a
round. It reads only the posts the agents in .claude/agents/ tag:

  pulls/<n>/reviews    a review whose first line is the review agent's
                       round, final check, or LGTM tag is a row; its body
                       checks the points an earlier round's or final
                       check's body alone listed, in a list under
                       `**Round <k>, checked**` or `**Final check,
                       checked**` (`- Nit 2: verified in <commit>`, or by
                       label: `- **Final.1**: verified`)
  pulls/<n>/comments   an inline comment whose first line is
                       `🔍 **Review agent** · **<severity>**` is a point of
                       its review; replies in its thread say how it was
                       answered (`🛠️ **Implementation agent**`, or on a
                       design `📐 **Design agent**`) and checked
                       (`🔍 **Review agent** · verified in` / `accepted:` /
                       `left for the owner`)
  issues/<n>/comments  the fix agent's answer to a round, the LGTM
                       comment, and this table's own comment
  pulls/<n>/commits    what each fix pushed, in the branch's order

Point i of round k is `k.i`: the review's inline points in id order, then
the ones its body alone lists, which it marks by severity (a `**Nits**`
heading over a list, or `- **nit** ...` items), either one maybe saying more
after it (`**Nits, left for the owner**`, `- **Nit, in the body:** ...`).
review_body.py reads those lists and the checks above, and is what
next_step.py imports to read them too. A fix row says which points
the fix agent fixed or declined: in their threads, or in its
comment on the pull request by name (`nit 2: fixed`) or as numbered items
under a severity heading.

The `Now:` line says what the loop waits for, from the reviews and answers
alone (CI, the benchmark, and a conflict are next_step.py's), then what the
review agent has checked so far for its next review. The review agent posts
from the owner's account, so GitHub shows no approval: an LGTM row's verdict
is `✅ **LGTM**`, and once the LGTM comment names the head `Now:` reads
`✅ **LGTM** at <sha7>, ready to merge`, with `once the owner marks it ready
(draft)` after it while the pull request is a draft. A draft is the
fix agent's turn and a pull request ready for review the review
agent's (next_step.py): where a review is due on a draft, `Now:` reads
`waiting for the fix agent to mark it ready for review round
<k>` (or `for the final check`); after an LGTM, a draft is the owner's, so
there it waits for the owner to mark it ready. A design whose rounds ended
without an LGTM waits for the design agent to close it.

The review agent may edit a review in place, as when a not-ready final check
becomes the LGTM. GitHub's REST API keeps neither the earlier body nor the
time of the edit, so the table's comment keeps them: a hidden line under
the stamp holds what each tagged review said (its tag, its points by
severity, its body's checks, and when it started). An edit that keeps the
verdict (a corrected head, or `of 3` made `of 4`) only updates that; one
that changes it keeps the earlier version's row, whose review link says
`since edited`, and adds a row for the new one. That row starts when a run
first sees it, but never after the next tagged review, and never before the
row it follows. A review edited before any run saw it keeps no earlier row,
and so does one whose comment a run of an older review_loop.py rewrote,
without the line. Two runs at once both write the comment, and the last
write wins.

The table is only a summary. next_step.py decides each step from the same
tags, never from this comment, so a failure here blocks nothing: it exits 1
with one line starting `error:`. The comment starts with 🔍, so next_step.py
counts it as the review agent's post, never as one of the owner's comments,
which the fix agent would have to answer. A pull request with no
tagged review yet gets no comment. Only REST calls (`gh api`) are made, since
GraphQL is blocked in the cloud sandbox.

Usage: autoloop/engine/review-fix/review_loop.py <pr-number> [--dry-run]
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.PROJECT)
import designs  # noqa: E402
import project  # noqa: E402
import review_step  # noqa: E402
from gh_rest import Rest, RestError  # noqa: E402
from review_body import (CHECKS, HEADING, SEVERITIES,  # noqa: E402
                         TAGGED_ITEM, body_checks, body_points,
                         severity_name)

REPOSITORY = project.REPOSITORY
# Not the agent kit's `<!-- review-loop -->`: a session's own loop may keep
# that comment on the same pull request, and neither must edit the other's.
MARKER = "<!-- auto-research:review-loop -->"
# The comment's hidden line holding what each tagged review said (versions),
# so a review edited in place keeps the row its earlier tag had.
VERSIONS = "<!-- auto-research:review-loop-versions "
TITLE = "🔍 **Review loop**"
# The second is where the script was, in the comments of older pull requests.
EDITED = tuple(f"<sub>Edited in place by `{folder}/" for folder in (
    "autoloop", ".claude/automation"))
STAMP = (EDITED[0] + "engine/review-fix/review_loop.py` from "
         "this pull request's tagged reviews and replies, {time} UTC.</sub>")
REVIEW_PREFIXES = ("🔍", "🧭", "[review agent]", "Automated review")
IMPLEMENTATION_PREFIXES = ("🛠", "📐", "[implementation agent]")
LGTM_COMMENTS = review_step.LGTM_COMMENTS
# The review agent posts as the pull request's author, so GitHub lets it
# comment but never approve: the table marks its LGTM unmistakably.
LGTM_VERDICT = "✅ **LGTM**"
# What the review agent's check says (CHECKS: checked_status, body_checks),
# and how an answer begins (answer_status), in the order the table lists
# them.
ANSWERS = ("fixed", "declined", "answered", "no reply")
WRITE_TIMEOUT_SECONDS = 120

_BY = "^" + review_step.REVIEWER_TAG
# The review agent's tags (.claude/agents/auto-review.md). next_step.py reads
# the first three too; review_loop_test.py checks both accept the same lines.
_ROUND = re.compile(_BY + r" · round (\d+) of (\d+)"
                    r" · head ([0-9a-f]{7,40})")
_FINAL = re.compile(_BY + r" · final check"
                    r" · head ([0-9a-f]{7,40})(.*)")
_LGTM = re.compile(_BY + r" · LGTM · head ([0-9a-f]{7,40})")
_POINT = re.compile(_BY + r" · \*\*(must-fix|should-fix|nit)"
                    r"\*\*", re.IGNORECASE)
_CHECKED = re.compile(_BY + r" · (verified in|accepted"
                      r"|left for the owner)")
# How the fix agent's answer to a point begins.
_FIXED = re.compile(r"\b(?:fixed|done|dropped|removed)\b", re.IGNORECASE)
_DECLINED = re.compile(r"\b(?:declin\w*|not fix\w*|won't fix|will not fix"
                       r"|(?:left|leave) (?:it )?(?:for|to) the owner"
                       r"|no change)\b", re.IGNORECASE)
# "Nit 2", "should-fix #1": a point named in the fix agent's
# comment on the pull request, or a numbered item under a severity heading.
_MENTION = re.compile(r"\b(must-fix|should-fix|nits?)\s*#?\s*(\d+)\b",
                      re.IGNORECASE)
_NUMBERED = re.compile(r"^ ?(\d+)[.)]\s+(.*)")
# A time as GitHub gives one, which a stored version's must be.
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def first_line(body):
    return (body or "").strip().split("\n", 1)[0].rstrip("\r")


def same_commit(short, full):
    return bool(short) and bool(full) and full.startswith(short[:7])


def parse_tag(body):
    """A review's tag: {"kind": "round", "round", "of", "head"},
    {"kind": "final", "head", "not_ready", "judge"}, {"kind": "lgtm",
    "head"}, or None for any other review."""
    line = first_line(body)
    if match := _ROUND.match(line):
        return {"kind": "round", "round": int(match[1]),
                "of": int(match[2]), "head": match[3]}
    if match := _FINAL.match(line):
        rest = match[2]
        return {"kind": "final", "head": match[1],
                "not_ready": "not ready" in rest,
                "judge": "not ready" in rest and "judge" in rest}
    if match := _LGTM.match(line):
        return {"kind": "lgtm", "head": match[1]}
    return None


def named_answers(body):
    """{(severity, number): text} for the points a comment answers by name
    (`**Nit 2**: fixed`), as numbered items under a severity heading, or as
    list items that start with their severity (`4. **nit**, ...: fixed`,
    the second nit item being nit 2)."""
    found = {}
    tagged_items = dict.fromkeys(SEVERITIES, 0)
    section = None
    after_blank = True
    for line in (body or "").replace("\r", "").split("\n"):
        if not line.strip():
            after_blank = True
            continue
        if heading := HEADING.match(line.strip()):
            section = severity_name(heading[1])
        elif tagged := TAGGED_ITEM.match(line):
            severity = severity_name(tagged[1])
            tagged_items[severity] += 1
            found.setdefault((severity, tagged_items[severity]), tagged[2])
        elif section and (item := _NUMBERED.match(line)):
            found.setdefault((section, int(item[1])), item[2])
        elif after_blank and not line.startswith((" ", "\t")):
            section = None
        for match in _MENTION.finditer(line):
            found.setdefault((severity_name(match[1]), int(match[2])),
                             line[match.end():])
        after_blank = False
    return found


def answer_status(text):
    """fixed, declined, or answered: what an answer's opening says."""
    fixed, declined = _FIXED.search(text), _DECLINED.search(text)
    if declined and (not fixed or declined.start() <= fixed.start()):
        return "declined"
    return "fixed" if fixed else "answered"


def answer_opening(body):
    """The fix agent's tag line, without the tag, and the first
    paragraph after it: where an answer says fixed or declined."""
    text = (body or "").replace("\r", "").strip()
    line, _, rest = text.partition("\n")
    paragraph = rest.strip().split("\n\n", 1)[0]
    return line.split("**", 2)[-1] + "\n" + paragraph


def checked_status(body):
    """What the review agent's reply in a point's thread says."""
    match = _CHECKED.match(first_line(body))
    if not match:
        return "still open"
    return {"verified in": "verified", "accepted": "accepted"}.get(
        match[1], match[1])


def review_version(tag, body, time):
    """What a review with this tag and body says, as the table keeps it."""
    listed = body_points(body)
    return {"tag": tag, "time": time,
            "listed": {s: n for s, n in listed.items() if n},
            "checks": [list(key) + [status]
                       for key, status in body_checks(body).items()]}


# The fields of each kind of tag besides "kind" and "head" (parse_tag()).
_TAG_FIELDS = {"round": {"round": int, "of": int},
               "final": {"not_ready": bool, "judge": bool}, "lgtm": {}}


def _verdict(tag):
    """A tag but for what a reviewer corrects in place: its head, and the
    rounds a round says there are (`of 3` to `of 4`)."""
    return {key: value for key, value in tag.items()
            if key not in ("head", "of")}


def _valid_time(text):
    if not (isinstance(text, str) and _TIME.fullmatch(text)):
        return False
    try:
        _seconds(text)
    except ValueError:
        return False
    return True


def _valid_version(version):
    """Whether a stored version has the fields and types the table reads,
    so that a hand edit of the hidden line cannot make a run fail."""
    tag = version.get("tag") if isinstance(version, dict) else None
    if not (isinstance(tag, dict) and isinstance(tag.get("kind"), str) and
            tag["kind"] in _TAG_FIELDS and
            isinstance(tag.get("head"), str) and
            _valid_time(version.get("time"))):
        return False
    fields = _TAG_FIELDS[tag["kind"]]
    if set(tag) != {"kind", "head", *fields} or not all(
            isinstance(tag[field], kind) for field, kind in fields.items()):
        return False
    listed, checks = version.get("listed"), version.get("checks")
    return (isinstance(listed, dict) and
            all(s in SEVERITIES and isinstance(n, int)
                for s, n in listed.items()) and
            isinstance(checks, list) and
            all(isinstance(c, list) and len(c) == 4 and
                (c[0] == "final" or isinstance(c[0], int)) and
                (c[1] is None or c[1] in SEVERITIES) and
                isinstance(c[2], int) and c[3] in CHECKS for c in checks))


def generated_table(comment, publisher=None):
    """Only a trusted table may supply history. Edit only our own table."""
    login = (comment.get("user") or {}).get("login")
    if not login or (publisher is not None and login != publisher):
        return False
    if (login not in (review_step.AGENT_BOT, REPOSITORY.split("/")[0]) and
            (login.endswith("[bot]") or comment.get("author_association") not in review_step.TRUSTED)):
        return False
    lines = (comment.get("body") or "").rstrip().splitlines()
    return (len(lines) >= 7 and lines[0] == TITLE and lines[-1] == MARKER
            and lines[-2].startswith(VERSIONS) and lines[-2].endswith(" -->")
            and lines[-3].startswith(EDITED)
            and "| Round | Head | Verdict | Points | Review |" in lines)


def stored_versions(comments):
    """{review id: [version, ...]} from the hidden line of the table's
    comment (the oldest with the marker, the one update() edits); {} when
    there is none or it cannot be read. A review's versions that are not
    all readable are dropped."""
    tables = sorted((c for c in comments if generated_table(c)),
                    key=lambda c: (c["created_at"], c["id"]))
    lines = (tables[0]["body"] or "").replace("\r", "").split("\n") if (
        tables) else []
    line = next((line.strip() for line in lines
                 if line.startswith(VERSIONS)), "")
    try:
        found = json.loads(line[len(VERSIONS):].removesuffix("-->"))
    except (ValueError, RecursionError):  # nested too deep for the parser
        return {}
    if not isinstance(found, dict):
        return {}
    return {key: versions for key, versions in found.items()
            if isinstance(versions, list) and versions and
            all(_valid_version(v) for v in versions)}


def poster(body, login, association=None):
    """review, implementation, owner, or None (a bot, an empty review, this
    table, a stranger's post): next_step.py's reading, which decides whose
    turn it is."""
    text = (body or "").lstrip()
    if not text or MARKER in text:
        return None
    if (not login.endswith("[bot]") and association is not None and
            association not in review_step.TRUSTED):
        return None
    if login.endswith("[bot]"):
        # In GitHub Actions the agents post as the Claude GitHub App
        # (review_step.AGENT_BOT): its tagged posts are theirs.
        if login == "claude[bot]" and text.startswith(REVIEW_PREFIXES):
            return "review"
        if login == "claude[bot]" and text.startswith(
                IMPLEMENTATION_PREFIXES):
            return "implementation"
        return None
    if text.startswith(REVIEW_PREFIXES):
        return "review"
    if text.startswith(IMPLEMENTATION_PREFIXES):
        return "implementation"
    return "owner"


def label_list(labels):
    """`1.1–1.4, 2.1`: point labels, with runs of three or more joined."""
    keys = []
    for label in labels:
        prefix, _, number = label.rpartition(".")
        keys.append((prefix, int(number)))
    parts = []
    i = 0
    while i < len(keys):
        j = i
        while (j + 1 < len(keys) and keys[j + 1][0] == keys[i][0] and
               keys[j + 1][1] == keys[j][1] + 1):
            j += 1
        if j - i >= 2:
            parts.append(f"{labels[i]}–{labels[j]}")
        else:
            parts.extend(labels[i:j + 1])
        i = j + 1
    return ", ".join(parts)


def by_status(statuses, order):
    """`1.1–1.3 fixed; 1.4 declined` from {label: status}."""
    groups = []
    for status in order:
        labels = [label for label, value in statuses.items()
                  if value == status]
        if labels:
            groups.append(f"{label_list(labels)} {status}")
    return "; ".join(groups)


def severity_counts(points):
    counts = [(severity, sum(p["severity"] == severity for p in points))
              for severity in SEVERITIES]
    return ", ".join(f"{n} {severity}" for severity, n in counts if n)


class Loop:
    """The rows of one pull request's review loop."""

    def __init__(self, data, repository, now):
        self.repository = repository
        self.pull = data["pull"]
        self.head = self.pull["head"]["sha"]
        self.commits = [c["sha"] for c in data["commits"]]
        self.issue_comments = sorted(data["issue_comments"],
                                     key=lambda c: (c["created_at"], c["id"]))
        self.review_comments = sorted(data["review_comments"],
                                      key=lambda c: c["id"])
        self.versions = {}  # review id (a string): its versions, oldest first
        self.events = self._events(
            data["reviews"], stored_versions(data["issue_comments"]),
            now.astimezone(datetime.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"))
        self.points = {}  # inline root comment id -> point
        # The review agent's thread replies after its last review: checks
        # for the review it has not posted yet.
        self.pending = {}
        # The pull request as next_step.py reads it, and N, which grows past
        # a tag's `of` with the size (rounds_for).
        self.pr = facts(data)
        self.rounds = (counts(data) or (0, 0))[1]
        if self.events:
            self._points()
            self.posts = self._posts(data["reviews"])

    def _events(self, reviews, stored, now):
        """An event for each version of each tagged review: the versions the
        table's comment kept, then what the review says now. An edit that
        keeps the verdict (the tag but for its `of` and head) only updates
        its version. One that changes it (a not-ready final check edited to
        the LGTM) adds a version. GitHub's REST API gives no edit time, so
        the new version starts at `now`, the first run that sees it, but
        never after the next tagged review, which the edit came before, and
        never before the version it follows."""
        reviews = sorted((r for r in reviews if r.get("submitted_at") and
                          review_step.by_review_agent(r)),
                         key=lambda r: (r["submitted_at"], r["id"]))
        tagged = [r for r in reviews if parse_tag(r.get("body")) or
                  str(r["id"]) in stored]
        following = {r["id"]: after["submitted_at"]
                     for r, after in zip(tagged, tagged[1:])}
        events = []
        for review in reviews:
            body = review.get("body") or ""
            versions = list(stored.get(str(review["id"]), []))
            tag = parse_tag(body)
            if tag and versions and _verdict(versions[-1]["tag"]) == (
                    _verdict(tag)):
                versions[-1] = review_version(tag, body, versions[-1]["time"])
            elif tag and versions:
                start = min(now, following.get(review["id"], now))
                versions.append(review_version(
                    tag, body, max(versions[-1]["time"], start)))
            elif tag:
                versions.append(review_version(tag, body,
                                               review["submitted_at"]))
            if versions:
                self.versions[str(review["id"])] = versions
            for i, version in enumerate(versions):
                events.append({**version["tag"], "id": review["id"],
                               "time": version["time"],
                               "url": review.get("html_url"),
                               "listed": {**dict.fromkeys(SEVERITIES, 0),
                                          **version["listed"]},
                               "checks": version["checks"],
                               "edited": not tag or i + 1 < len(versions),
                               "points": [], "checked": {}})
        events.sort(key=lambda event: event["time"])
        seen = {}
        for event in events:
            label = {"round": str(event.get("round")), "final": "final",
                     "lgtm": "LGTM"}[event["kind"]]
            seen[label] = seen.get(label, 0) + 1
            event["label"] = label if seen[label] == 1 else (
                f"{label} ({seen[label]})")
            event["prefix"] = label if seen[label] == 1 else (
                f"{label}-{seen[label]}")
        return events

    def _event_at(self, time):
        """The index of the last event at or before a time (or the first)."""
        index = 0
        for i, event in enumerate(self.events):
            if event["time"] <= time:
                index = i
        return index

    def _points(self):
        # A review's inline comments came with its first version.
        by_id = {}
        for i, event in enumerate(self.events):
            by_id.setdefault(event["id"], i)
        for comment in self.review_comments:
            match = _POINT.match(first_line(comment.get("body")))
            if not match or comment.get("in_reply_to_id"):
                continue
            index = by_id.get(comment.get("pull_request_review_id"))
            if index is None:
                index = self._event_at(comment["created_at"])
            severity = severity_name(match[1])
            points = self.events[index]["points"]
            point = {"event": index, "severity": severity,
                     "comment": comment["id"],
                     "number": 1 + sum(p["severity"] == severity
                                       for p in points)}
            points.append(point)
            self.points[comment["id"]] = point
        for index, event in enumerate(self.events):
            listed = event["listed"]
            for severity in SEVERITIES:
                inline = sum(p["severity"] == severity
                             for p in event["points"])
                for number in range(inline + 1, listed[severity] + 1):
                    event["points"].append(
                        {"event": index, "severity": severity,
                         "comment": None, "number": number})
            for i, point in enumerate(event["points"], 1):
                point["label"] = f"{event['prefix']}.{i}"
        # The review agent checks earlier points in the run that posts its
        # next review: a reply belongs to the nearest later event, or waits
        # for that review when it is not posted yet.
        for comment in self.review_comments:
            point = self.points.get(comment.get("in_reply_to_id"))
            if not point or poster(
                    comment.get("body"), comment["user"]["login"],
                    comment.get("author_association")) != "review":
                continue
            later = range(point["event"] + 1, len(self.events))
            if not later:
                self.pending[point["label"]] = checked_status(comment["body"])
                continue
            index = min(later, key=lambda i: abs(
                _seconds(self.events[i]["time"]) -
                _seconds(comment["created_at"])))
            self.events[index]["checked"][point["label"]] = checked_status(
                comment["body"])
        # A point only its review's body lists has no thread: a later
        # review checks it in its own body. Inline points count only from
        # their threads.
        for index, event in enumerate(self.events):
            for review, severity, n, status in event["checks"]:
                if point := self._body_point(index, review, severity, n):
                    event["checked"][point["label"]] = status

    def _body_point(self, index, review, severity, n):
        """The point listed only in the body that event `index`'s body
        checks, or None: in the last round `review` (or final check, for
        "final") before it, point `<severity> n`, or with no severity its
        n-th point."""
        wanted = ("final", None) if review == "final" else ("round", review)
        for event in reversed(self.events[:index]):
            if (event["kind"], event.get("round")) != wanted:
                continue
            points = event["points"]
            if severity is None:
                point = points[n - 1] if 0 < n <= len(points) else None
            else:
                point = next((p for p in points if p["comment"] is None and
                              (p["severity"], p["number"]) == (severity, n)),
                             None)
            return point if point and point["comment"] is None else None
        return None

    def _posts(self, reviews):
        """(time, who, kind, item) for every tagged or owner post."""
        found = []
        for review in reviews:
            who = poster(review.get("body"), review["user"]["login"],
                         review.get("author_association"))
            if who and review.get("submitted_at"):
                found.append((review["submitted_at"], who, "review", review))
        for kind, items in (("issue", self.issue_comments),
                            ("inline", self.review_comments)):
            for item in items:
                who = poster(item.get("body"), item["user"]["login"],
                             item.get("author_association"))
                if who:
                    found.append((item["created_at"], who, kind, item))
        return sorted(found, key=lambda post: (post[0], post[1]))

    def full_sha(self, short):
        for sha in self.commits:
            if same_commit(short, sha):
                return sha
        return short

    def commit_link(self, sha):
        full = self.full_sha(sha)
        return (f"[{full[:7]}](https://github.com/{self.repository}/commit/"
                f"{full})")

    def _pushed(self, start, until):
        """The commits after `start` up to and including `until` (or the
        head), or None when either is no longer on the branch."""
        index = next((i for i, sha in enumerate(self.commits)
                      if same_commit(start, sha)), None)
        end = len(self.commits) - 1
        if until:
            end = next((i for i, sha in enumerate(self.commits)
                        if same_commit(until, sha)), None)
        if index is None or end is None or end < index:
            return None
        return self.commits[index + 1:end + 1]

    def review_row(self, event):
        points = event["points"]
        checked = event["checked"]
        open_severities = {self._point(label)["severity"]
                           for label, status in checked.items()
                           if status == "still open"}
        severities = {p["severity"] for p in points} | open_severities
        if event["kind"] == "lgtm":
            verdict = LGTM_VERDICT
        elif event["kind"] == "final":
            verdict = ("owner judges" if event["judge"] else
                       "not ready" if event["not_ready"] else "must-fix")
        elif "must-fix" in severities:
            verdict = "must-fix"
        elif "should-fix" in severities or open_severities:
            verdict = "points to fix"
        elif points:
            verdict = "nits only"
        else:
            verdict = "no points"
        parts = []
        counts = severity_counts(points)
        if event["kind"] == "lgtm":
            # Its nits are fixed with the week's others (nits.py), but on
            # a branch that nits.py skips.
            skipped = (self.pull["head"]["ref"] or "").startswith(
                review_step.NITS_SKIPPED)
            small = [p for p in points
                     if p["severity"] == "nit" and not skipped]
            left = severity_counts([p for p in points if p not in small])
            parts.append(f"{left or 'nothing'} left for the owner")
            if small:
                parts.append(f"{severity_counts(small)} for the weekly fix")
        elif counts:
            parts.append(counts)
        elif event["kind"] == "round" and not checked:
            parts.append("none")
        if checked:
            parts.append(by_status(self._sorted(checked), CHECKS))
        review = f"[review]({event['url']})" if event.get("url") else ""
        if review and event["edited"]:
            review += ", since edited"
        return [event["label"], self.commit_link(event["head"]), verdict,
                "; ".join(parts), review]

    def _point(self, label):
        for event in self.events:
            for point in event["points"]:
                if point["label"] == label:
                    return point
        return {"severity": "nit"}

    def fix(self, index):
        """What was pushed and answered after event `index`, before the next
        event (or now): {"answers", "pushed", "following", "statuses"}, the
        last one the status of each point's label. None when nothing was."""
        event = self.events[index]
        following = (self.events[index + 1] if index + 1 < len(self.events)
                     else None)
        until = following["time"] if following else None
        in_window = [post for post in self.posts if post[0] > event["time"]
                     and (until is None or post[0] <= until)]
        answers = [post for post in in_window if post[1] == "implementation"]
        pushed = self._pushed(event["head"],
                              following["head"] if following else None)
        if not answers and pushed == []:
            return None
        statuses = {}
        for _, _, kind, item in answers:
            point = self.points.get(item.get("in_reply_to_id"))
            if kind == "inline" and point:
                statuses[point["label"]] = answer_status(
                    answer_opening(item["body"]))
        # Points without a thread reply: the fix agent's comment
        # on the pull request names them by severity and number, inline
        # points first (as the review numbers them), then the body's own.
        comments = [item for _, _, kind, item in answers if kind == "issue"]
        named = {}
        for comment in comments:
            for key, text in named_answers(comment["body"]).items():
                named.setdefault(key, text)
        for point in event["points"]:
            if point["label"] in statuses or not comments:
                continue
            text = named.get((point["severity"], point["number"]))
            if text is not None:
                statuses[point["label"]] = answer_status(text)
            elif point["comment"] is None:
                statuses[point["label"]] = "answered"
        if event["kind"] != "lgtm":
            for point in event["points"]:
                statuses.setdefault(point["label"], "no reply")
        return {"answers": answers, "pushed": pushed, "following": following,
                "statuses": statuses}

    def fix_row(self, index):
        """The row after event `index`, or None when nothing was pushed or
        answered."""
        found = self.fix(index)
        if not found:
            return None
        pushed, following = found["pushed"], found["following"]
        if pushed is None:
            verdict = "rewrote the branch"
            head = following["head"] if following else self.head
        elif pushed:
            verdict = (f"pushed {len(pushed)} commit"
                       f"{'' if len(pushed) == 1 else 's'}")
            head = pushed[-1]
        else:
            verdict, head = "answered, no push", None
        return ["fix" if found["answers"] else "push",
                self.commit_link(head) if head else "", verdict,
                by_status(self._sorted(found["statuses"]), ANSWERS), ""]

    def _order(self, label):
        for i, event in enumerate(self.events):
            for j, point in enumerate(event["points"]):
                if point["label"] == label:
                    return (i, j)
        return (len(self.events), 0)

    def _sorted(self, statuses):
        """{label: status} in the points' order, so runs of labels join."""
        return dict(sorted(statuses.items(),
                           key=lambda item: self._order(item[0])))

    def rows(self):
        rows = []
        for index, event in enumerate(self.events):
            rows.append(self.review_row(event))
            if row := self.fix_row(index):
                rows.append(row)
        return rows

    def now(self):
        """One line: what the loop waits for, and what the review agent has
        checked for its next review so far."""
        pull = self.pull
        if pull.get("merged") or pull.get("merged_at"):
            return "merged"
        if pull.get("state") == "closed":
            return "closed without merging"
        line = self._waiting()
        if self.pending:
            line += ("; checked so far: " +
                     by_status(self._sorted(self.pending), CHECKS))
        return line

    def _waiting(self):
        pull = self.pull
        last = self.events[-1]
        latest = {}
        for time, who, _, _ in self.posts:
            latest[who] = time
        owner = latest.get("owner", "")
        draft = " (draft)" if pull.get("draft") else ""

        def due(review):
            """A review is due: on a draft, the fix agent marks
            it ready first."""
            if pull.get("draft"):
                return ("waiting for the fix agent to mark it "
                        f"ready for {review}")
            return f"waiting for {review}"

        if owner > max(latest.get("implementation", ""),
                       self.events[0]["time"]):
            return ("waiting for the fix agent to answer the "
                    "owner's comment" + draft)
        current = same_commit(last["head"], self.head)
        answered = not current or latest.get("implementation", "") > (
            last["time"])
        short = last["head"][:7]
        if last["kind"] == "lgtm":
            # After an LGTM, only the owner makes it a draft.
            owners = " once the owner marks it ready" + draft if draft else ""
            if not current:
                return (f"commits after the LGTM on {short}: waiting for the "
                        "final check" + owners)
            finished = any((c.get("body") or "").startswith(LGTM_COMMENTS)
                           and self.head in c["body"]
                           for c in self.issue_comments)
            if not finished:
                return (f"LGTM on {short}: waiting for the review agent's "
                        "LGTM comment" + owners)
            if pull.get("draft"):
                return (f"{LGTM_VERDICT} at {short}, ready to merge once the "
                        "owner marks it ready (draft)")
            return (f"{LGTM_VERDICT} at {short}, " +
                    review_step.next_after_lgtm(pull["head"]["ref"]))
        if last["kind"] == "final":
            # self.pr lacks a review whose tag was edited away, which `last`
            # may still be, so only the extra round is read from it.
            extra = any(e.get("extra") for e in self.pr["reviews"][-1:])
            ends = last["not_ready"] and not extra
            if extra and not answered:
                return ("waiting for the design agent to fix what the final "
                        "check left: one more round" + draft)
            if review_step.grown_past(self.pr, self.rounds):
                # N grew since the final check ended the rounds: the next
                # round comes, answered or not (as next_step.py decides).
                used = max(e["round"] for e in self.pr["reviews"]
                           if e["kind"] == "round")
                return due(f"review round {used + 1}")
            if ends and review_step.without_agreement(self.pr):
                return ("waiting for the design agent to close it: its "
                        "rounds ended without agreement" + draft)
            if answered and ends and draft:
                return "left to the owner, who marks it ready" + draft
            if answered:
                return due("the final check")
            if last["judge"]:
                return ("left to the owner, who judges a change to the "
                        "benchmark judge" + draft)
            if last["not_ready"]:
                return "left to the owner" + draft
            return ("waiting for the fix agent to fix the final "
                    "check's must-fix" + draft)
        asks = review_step.last_asks_fix(self.pr)
        if not answered and asks:
            return ("waiting for the fix agent to answer round "
                    f"{last['round']}" + draft)
        ahead = (f"review round {last['round'] + 1}"
                 if last["round"] < max(last["of"], self.rounds)
                 else "the final check")
        if not asks:
            # The round raised no points and no thread is open (asks_fix):
            # next_step.py waits for no answer, only for the gate and then
            # the review agent's next check (idle_round), on this head or a
            # later one. It leaves the pull request ready, so a draft is the
            # owner's (automation_draft), answered or not.
            owners = " once the owner marks it ready" + draft if draft else ""
            return (f"round {last['round']} raised no points: waiting for "
                    f"{ahead}" + owners)
        return due(ahead)


def _seconds(text):
    return datetime.datetime.fromisoformat(
        text.replace("Z", "+00:00")).timestamp()


def _cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


def facts(data):
    """The pull request as next_step.py reads it: its tagged reviews (with
    their inline points, so a round's no_points is read as next_step.py
    reads it), its open threads, its posts, its commits, its changed lines
    and whether it is a design."""
    pull = data["pull"]
    events = review_step.review_events(data["reviews"],
                                       data["review_comments"])
    posted = review_step.posts(data["reviews"], data["issue_comments"],
                               data["review_comments"])
    design = designs.is_design(pull["head"]["ref"],
                               review_step.changed_names(data["files"]))
    if design:
        events = review_step.design_events(events, posted,
                                           data["review_comments"])
    return {"reviews": events,
            "open_threads": review_step.open_threads(data["review_comments"]),
            "posts": posted,
            "commits": review_step.branch_commits(data["commits"]),
            "changed": (pull.get("additions") or 0) + (
                pull.get("deletions") or 0),
            "design": design}


def counts(data):
    """The caps next_step.py counts (rounds_for, counted), as (rounds used,
    N, reviews used, fixes used), or None with no tagged review."""
    pr = facts(data)
    if not pr["reviews"]:
        return None
    rounds = review_step.rounds_for(pr)
    reviews, fixes = review_step.counted(pr, rounds)
    used = max(e.get("round", 0) for e in pr["reviews"])
    return used, rounds, reviews, fixes


def caps(data):
    """The line on the caps: the rounds used of N, the reviews of N + 1,
    the fixes of N."""
    if not (found := counts(data)):
        return None
    used, rounds, reviews, fixes = found
    return (f"Caps: {used} of {rounds} rounds used; {reviews} of "
            f"{rounds + 1} reviews, {fixes} of {rounds} fixes")


def render(data, repository, now):
    """The comment's body, or None when no tagged review exists yet."""
    loop = Loop(data, repository, now)
    if not loop.events:
        return None
    lines = [
        TITLE, "",
        "The review agent reviews this pull request in rounds, then a final "
        "check. Each round is one comment-only review with its points "
        "inline, which the fix agent answers in their threads. "
        "`k.i` is point i of round k: its inline points in order, then those "
        "only the review's body lists. A review edited in place to another "
        "verdict keeps its earlier row, marked since edited. `Now:` follows "
        "the reviews and answers, not CI or the benchmark.", "",
        "| Round | Head | Verdict | Points | Review |",
        "|---|---|---|---|---|"]
    for row in loop.rows():
        lines.append("| " + " | ".join(_cell(cell) for cell in row) + " |")
    lines += ["", f"Now: {loop.now()}"]
    if line := caps(data):
        lines.append(line)
    lines += ["",
              STAMP.format(time=now.strftime("%Y-%m-%d %H:%M")),
              VERSIONS + json.dumps(loop.versions, sort_keys=True,
                                    separators=(",", ":")) + " -->", MARKER]
    return "\n".join(lines) + "\n"


def comparable(body):
    """A body without its time stamp, as GitHub returns it."""
    lines = (body or "").replace("\r\n", "\n").strip().split("\n")
    stamp = STAMP.split("{time}")[0]
    stamps = (stamp, stamp.replace("review-fix/", ""))
    return "\n".join(line.rstrip() for line in lines
                     if not line.startswith(stamps))


class Writer:
    """POST and PATCH requests to api.github.com, through `gh api`."""

    def send(self, method, path, fields):
        try:
            result = subprocess.run(
                ["gh", "api", "-X", method, "-H",
                 "Accept: application/vnd.github+json", path, "--input", "-"],
                input=json.dumps(fields).encode(), capture_output=True,
                check=False, timeout=WRITE_TIMEOUT_SECONDS)
        except FileNotFoundError as error:
            raise RestError("gh is not installed") from error
        except subprocess.TimeoutExpired as error:
            raise RestError(f"gh api -X {method} {path}: no answer in "
                            f"{WRITE_TIMEOUT_SECONDS} s") from error
        if result.returncode != 0:
            lines = result.stderr.decode(errors="replace").strip().splitlines()
            raise RestError(f"gh api -X {method} {path}: "
                            f"{lines[-1] if lines else 'failed'}")
        return json.loads(result.stdout)


def gather(rest, repository, number, reviews=None):
    """What Loop reads of a pull request. `reviews` are its reviews, when
    the caller has read them. Only a design's branch needs its files, which
    say whether it is a design (designs.is_design)."""
    base = f"repos/{repository}"
    pull = rest.get(f"{base}/pulls/{number}")
    return {
        "pull": pull,
        "files": (rest.get_all(f"{base}/pulls/{number}/files")
                  if pull["head"]["ref"].startswith(designs.BRANCHES)
                  else []),
        "reviews": (rest.get_all(f"{base}/pulls/{number}/reviews")
                    if reviews is None else reviews),
        "review_comments": rest.get_all(f"{base}/pulls/{number}/comments"),
        "issue_comments": rest.get_all(f"{base}/issues/{number}/comments"),
        "commits": rest.get_all(f"{base}/pulls/{number}/commits"),
    }


def update(rest, writer, repository, number, now, dry_run=False, *, publisher=None):
    """Renders the table and creates, edits, or leaves its comment. Returns
    a line saying which."""
    data = gather(rest, repository, number)
    if publisher and any(generated_table(c) and
                         (c.get("user") or {}).get("login") != publisher
                         for c in data["issue_comments"]):
        # Another trusted account's table holds the history; a second one
        # would go stale. Its owner's next run updates it.
        return f"#{number}: the table is another account's; left for it"
    if publisher:
        data["issue_comments"] = [c for c in data["issue_comments"]
                                  if not generated_table(c) or generated_table(c, publisher)]
    body = render(data, repository, now)
    existing = sorted((c for c in data["issue_comments"]
                       if generated_table(c, publisher)),
                      key=lambda c: (c["created_at"], c["id"]))
    old = existing[0] if existing else None
    if body is None:
        return f"#{number}: no tagged review yet, so no table"
    if old and comparable(old["body"]) == comparable(body):
        return f"#{number}: unchanged {old.get('html_url', old['id'])}"
    if dry_run:
        action = f"would edit {old['id']}" if old else "would create"
        return f"{body}\n#{number}: {action} (dry run, nothing written)"
    if old:
        comment = writer.send("PATCH", f"repos/{repository}/issues/comments/"
                              f"{old['id']}", {"body": body})
        return f"#{number}: edited {comment.get('html_url', old['id'])}"
    comment = writer.send("POST", f"repos/{repository}/issues/{number}/"
                          "comments", {"body": body})
    return f"#{number}: created {comment.get('html_url', comment.get('id'))}"


def main(argv=None, rest=None, writer=None, now=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("number", type=int, help="the pull request")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the table and write nothing")
    parser.add_argument("--repository", default=REPOSITORY)
    arguments = parser.parse_args(argv)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        print(update(rest or Rest(), writer or Writer(), arguments.repository,
                     arguments.number, now, arguments.dry_run))
    except Exception as error:  # noqa: BLE001: a summary never blocks
        text = " ".join(str(error).split()) or type(error).__name__
        print(f"error: {text}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

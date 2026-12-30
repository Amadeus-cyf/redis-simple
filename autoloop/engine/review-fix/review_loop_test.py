#!/usr/bin/env python3
"""Tests of review_loop.py's table, on GitHub responses recorded from pull
requests #136, #141, #142 and #144 (testdata/review-loop-pr<n>.json, trimmed
to the fields it reads, bots' bodies to their first line) and on synthetic
loops. testdata/review-loop-pr141-lgtm.json is #141 at its LGTM, without the
table's own comment, and with the body its final check had before it was
edited into the LGTM (read once from GraphQL's userContentEdits, which the
script cannot call). No test reaches the network.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import contextlib
import copy
import datetime
import io
import json
import os
import re
import sys
import unittest
from unittest import mock

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import review_step  # noqa: E402
import review_body  # noqa: E402
import review_loop  # noqa: E402
from gh_rest import RestError  # noqa: E402

REPOSITORY = "Amadeus-cyf/erukv"
BASE = f"repos/{REPOSITORY}"
COMMIT = f"https://github.com/{REPOSITORY}/commit/"
NOW = datetime.datetime(2026, 12, 3, 14, 0, tzinfo=datetime.timezone.utc)
A, B, C, D = (letter * 7 + "0" * 33 for letter in "abcd")
OWNER = "Amadeus-cyf"


def recorded(number):
    with open(os.path.join(DIRECTORY, "testdata",
                           f"review-loop-pr{number}.json")) as file:
        return json.load(file)


def data_of(responses, number):
    return {"pull": responses[f"{BASE}/pulls/{number}"], "files": [],
            "reviews": responses[f"{BASE}/pulls/{number}/reviews"],
            "review_comments": responses[f"{BASE}/pulls/{number}/comments"],
            "issue_comments": responses[f"{BASE}/issues/{number}/comments"],
            "commits": responses[f"{BASE}/pulls/{number}/commits"]}


def table(body):
    """The rows' cells, and the Now line."""
    rows = [[cell.strip() for cell in line.strip("|").split(" | ")]
            for line in body.split("\n")
            if line.startswith("| ") and not line.startswith("| Round")]
    now = next(line for line in body.split("\n") if line.startswith("Now: "))
    return rows, now.removeprefix("Now: ")


def link(sha):
    return f"[{sha[:7]}]({COMMIT}{sha})"


class FakeRest:
    """Serves recorded responses by path; get_all ignores pagination."""

    def __init__(self, responses):
        self.responses = responses

    def get(self, path):
        if path not in self.responses:
            raise RestError(f"no fixture for {path}")
        return copy.deepcopy(self.responses[path])

    def get_all(self, path, key=None):
        data = self.get(path)
        return data[key] if key else data


class FakeWriter:
    def __init__(self):
        self.calls = []

    def send(self, method, path, fields):
        self.calls.append((method, path, fields))
        return {"id": 1, "html_url": "https://example.invalid/comment"}


class Synthetic:
    """A pull request whose posts a test adds one at a time, a minute
    apart."""

    def __init__(self, *commits, draft=False, branch="lookup-inline"):
        self.minute = 0
        self.ids = 1000
        self.data = {
            "pull": {"number": 7, "state": "open", "draft": draft,
                     "merged": False, "merged_at": None,
                     "head": {"sha": commits[-1], "ref": branch}},
            "files": [], "reviews": [], "review_comments": [],
            "issue_comments": [], "commits": [{"sha": sha} for sha in commits]}

    def _time(self):
        self.minute += 1
        return f"2026-12-03T10:{self.minute:02d}:00Z"

    def _id(self):
        self.ids += 1
        return self.ids

    def review(self, line, points=(), body="Summary."):
        """A tagged review with inline points (severities); returns their
        comment ids."""
        review = {"id": self._id(), "user": {"login": OWNER},
                  "body": f"{line}\n\n{body}", "submitted_at": self._time(),
                  "html_url": f"https://example.invalid/review/{self.ids}"}
        self.data["reviews"].append(review)
        ids = []
        for severity in points:
            ids.append(self._id())
            self.data["review_comments"].append(
                {"id": ids[-1], "pull_request_review_id": review["id"],
                 "in_reply_to_id": None, "user": {"login": OWNER},
                 "body": f"🔍 **Review agent** · **{severity}**\n\nWhy.",
                 "created_at": review["submitted_at"]})
        return ids

    def reply(self, point, body):
        """A reply in a point's thread, as GitHub records it: an inline
        comment, and a review of its own with an empty body."""
        review = self._id()
        time = self._time()
        self.data["reviews"].append({"id": review, "user": {"login": OWNER},
                                     "body": "", "submitted_at": time})
        self.data["review_comments"].append(
            {"id": self._id(), "pull_request_review_id": review,
             "in_reply_to_id": point, "user": {"login": OWNER},
             "body": body, "created_at": time})

    def comment(self, body, login=OWNER):
        self.data["issue_comments"].append(
            {"id": self._id(), "user": {"login": login}, "body": body,
             "created_at": self._time()})

    def push(self, sha):
        self.data["commits"].append({"sha": sha})
        self.data["pull"]["head"]["sha"] = sha

    def render(self):
        return review_loop.render(copy.deepcopy(self.data), REPOSITORY, NOW)

    def table(self):
        return table(self.render())


class RecordedTest(unittest.TestCase):
    def test_pull_request_142(self):
        responses = recorded(142)
        rows, now = table(review_loop.render(data_of(responses, 142),
                                             REPOSITORY, NOW))
        first, second = [review for review in
                         responses[f"{BASE}/pulls/142/reviews"]
                         if review["body"]]
        self.assertEqual(rows, [
            ["1", link("265f933c50da2de546f9c848c601f3de644d8ba3"),
             "points to fix", "2 should-fix, 2 nit",
             f"[review]({first['html_url']})"],
            # The body's nit 2 is 1.4: the implementation agent answered it
            # in its comment on the pull request ("Nit 2 ...: fixed").
            ["fix", link("6131558e8ab6a8ba31fd5b703202bfe4bc1e9d2a"),
             "pushed 1 commit", "1.1–1.4 fixed", ""],
            # 1.1–1.3 are verified in their threads, and 1.4, which has no
            # thread, in round 2's body ("Round 1, verified", "- Nit 2: ...").
            ["2", link("6131558e8ab6a8ba31fd5b703202bfe4bc1e9d2a"),
             "no points", "1.1–1.4 verified",
             f"[review]({second['html_url']})"]])
        # As next_step.py reads it: round 2 raised no points ("raises no
        # new point", its threads all verified), so it waits for no answer
        # but for the gate, then the next round.
        self.assertEqual(now, "round 2 raised no points: waiting for review "
                              "round 3")

    def test_pull_request_142_before_round_two(self):
        responses = recorded(142)
        reviews = responses[f"{BASE}/pulls/142/reviews"]
        reviews[:] = [review for review in reviews
                      if not review["body"].startswith(
                          "🔍 **Review agent** · round 2")]
        rows, now = table(review_loop.render(data_of(responses, 142),
                                             REPOSITORY, NOW))
        self.assertEqual([row[0] for row in rows], ["1", "fix"])
        # The thread replies came ten minutes before round 2: they wait on
        # the Now line for it. 1.4, which has no thread, is checked in
        # round 2's body.
        self.assertEqual(now, "waiting for review round 2; checked so far: "
                              "1.1–1.3 verified")

    def test_pull_request_144(self):
        rows, now = table(review_loop.render(data_of(recorded(144), 144),
                                             REPOSITORY, NOW))
        # The body's list repeats the six inline points: none is body-only.
        self.assertEqual([row[2:4] for row in rows],
                         [["points to fix", "2 should-fix, 4 nit"],
                          ["pushed 1 commit", "1.1–1.6 fixed"]])
        self.assertEqual(rows[1][1],
                         link("aff407a7cae4899e1491cb6e7a126fa4d0037917"))
        # Round 2's run verified all six in their threads and stopped
        # before posting its review.
        self.assertEqual(now, "waiting for review round 2; checked so far: "
                              "1.1–1.6 verified")

    def test_pull_request_141(self):
        rows, now = table(review_loop.render(data_of(recorded(141), 141),
                                             REPOSITORY, NOW))
        # Two inline nits (1.1, 1.2), then what only the body lists: two
        # must-fix, one should-fix and a third nit, answered in the
        # implementation agent's comment by name and under its "nits".
        self.assertEqual([row[2:4] for row in rows],
                         [["must-fix", "2 must-fix, 1 should-fix, 3 nit"],
                          ["pushed 1 commit", "1.1–1.6 fixed"]])
        self.assertEqual(now, "waiting for the fix agent to "
                              "mark it ready for review round 2")

    def test_pull_request_141_final_check_edited_to_lgtm(self):
        """#141's final check (not ready), then the same review edited in
        place to the LGTM. The run after the implementation agent's answer
        wrote the table; the run after the edit reads that table back."""
        responses = recorded("141-lgtm")
        earlier = responses.pop("earlier review bodies")
        data = data_of(responses, 141)
        # The first run: the posts until then, the review before its edit.
        first = "2026-12-03T17:08:40Z"
        before = copy.deepcopy(data)
        for key, time in (("reviews", "submitted_at"),
                          ("review_comments", "created_at"),
                          ("issue_comments", "created_at")):
            before[key] = [item for item in before[key] if item[time] <= first]
        for review in before["reviews"]:
            if str(review["id"]) in earlier:
                review["body"] = earlier[str(review["id"])]["body"]
        utc = datetime.timezone.utc
        body = review_loop.render(before, REPOSITORY, datetime.datetime(
            2026, 12, 3, 17, 8, 40, tzinfo=utc))
        rows, now = table(body)
        self.assertEqual(rows[-2][2:4],
                         ["not ready", "1 must-fix; 3.1 verified"])
        self.assertEqual(rows[-1][3], "final.1 fixed")
        # A draft a not-ready final check left: the owner's to mark ready.
        self.assertEqual(now, "left to the owner, who marks it ready (draft)")
        data["issue_comments"].append({"id": 7380082543,
                                       "user": {"login": OWNER}, "body": body,
                                       "created_at": "2026-12-03T13:36:32Z"})
        rows, now = table(review_loop.render(
            data, REPOSITORY, datetime.datetime(2026, 12, 3, 17, 11, 16,
                                                tzinfo=utc)))
        edited = next(review["html_url"] for review in data["reviews"]
                      if str(review["id"]) in earlier)
        self.assertEqual([row[:1] + row[2:] for row in rows], [
            ["1", "must-fix", "2 must-fix, 1 should-fix, 3 nit",
             rows[0][4]],
            ["fix", "pushed 1 commit", "1.1–1.6 fixed", ""],
            ["2", "must-fix", "1 nit; 1.1–1.3, 1.5, 1.6 verified; 1.4 still "
             "open", rows[2][4]],
            ["fix", "answered, no push", "2.1 fixed", ""],
            ["3", "nits only", "1 nit; 1.4, 2.1 verified", rows[4][4]],
            ["fix", "pushed 1 commit", "3.1 fixed", ""],
            ["final", "not ready", "1 must-fix; 3.1 verified",
             f"[review]({edited}), since edited"],
            ["fix", "answered, no push", "final.1 fixed", ""],
            ["LGTM", "✅ **LGTM**", "nothing left for the owner; final.1 "
             "verified", f"[review]({edited})"]])
        self.assertEqual(now, "✅ **LGTM** at 3c96a78, ready to merge once the "
                              "owner marks it ready (draft)")

    def test_pull_request_136(self):
        rows, now = table(review_loop.render(data_of(recorded(136), 136),
                                             REPOSITORY, NOW))
        # The inline must-fix (1.1) waits for a benchmark run, so its answer
        # fixes nothing. The implementation agent answers the review's joint
        # list ("2. **should-fix**", "4. **nit**") in its comment: 1.3 is
        # the body's should-fix and 1.4 its second nit.
        self.assertEqual(rows[1], ["fix", "", "answered, no push",
                                   "1.2–1.4 fixed; 1.1 answered", ""])
        self.assertEqual(rows[0][2:4],
                         ["must-fix", "1 must-fix, 1 should-fix, 2 nit"])
        self.assertEqual(now, "waiting for the fix agent to "
                              "mark it ready for review round 2")


class SyntheticTest(unittest.TestCase):
    def test_no_rounds_yet(self):
        pull = Synthetic(A)
        pull.comment("Please also cover FLUSHALL.")
        self.assertIsNone(pull.render())

    def test_must_fix_moves_it_to_draft(self):
        pull = Synthetic(A, draft=True)
        pull.review("🔍 **Review agent** · round 1 of 3 · head aaaaaaa",
                    ["must-fix", "nit"])
        rows, now = pull.table()
        self.assertEqual(rows, [["1", link(A), "must-fix", "1 must-fix, 1 nit",
                                 "[review](https://example.invalid/review/"
                                 "1001)"]])
        self.assertEqual(now, "waiting for the fix agent to "
                              "answer round 1 (draft)")

    def test_a_due_review_on_a_draft_waits_for_ready(self):
        # A draft is the implementation agent's turn: once it answered the
        # round, it marks the pull request ready for the next one.
        pull = Synthetic(A, draft=True)
        point, = pull.review("🔍 **Review agent** · round 1 of 3 · head "
                             "aaaaaaa", ["must-fix"])
        pull.push(B)
        pull.reply(point, "🛠️ **Implementation agent** · fixed in bbbbbbb")
        body = pull.render()
        self.assertEqual(table(body)[1], "waiting for the fix "
                         "agent to mark it ready for review round 2")
        # The caps next_step.py counts: N = 3 up to 300 changed lines.
        self.assertIn("\nCaps: 1 of 3 rounds used; 1 of 4 reviews, 1 of 3 "
                      "fixes\n", body)
        pull.data["pull"]["draft"] = False
        self.assertEqual(pull.table()[1], "waiting for review round 2")
        # 600 lines: N is 5, though round 1 said 3.
        pull.data["pull"].update(additions=500, deletions=100)
        self.assertIn("\nCaps: 1 of 5 rounds used; 1 of 6 reviews, 1 of 5 "
                      "fixes\n", pull.render())

    def test_the_agents_word_to_the_loop_answers_no_round(self):
        # next_step.py still says that round 1 is not answered.
        for start in (*review_step.MERGE_LEFT, review_step.NO_SLOWDOWN):
            pull = Synthetic(A, draft=True)
            point, = pull.review("🔍 **Review agent** · round 1 of 3 · head "
                                 "aaaaaaa", ["must-fix"])
            pull.comment(f"{start}aaaaaaa: why")
            rows, now = pull.table()
            self.assertEqual([row[0] for row in rows], ["1"], start)
            self.assertEqual(now, "waiting for the fix agent to answer "
                                  "round 1 (draft)")
            # The answer itself still counts, beside that comment.
            pull.reply(point, "🛠️ **Implementation agent** · declined: why")
            self.assertEqual([row[0] for row in pull.table()[0]],
                             ["1", "fix"], start)

    def test_caps_after_a_round_with_no_points(self):
        # As next_step.py counts them: a round that raised no points asks
        # for no fix, so a merge after it is not one. Its body's check by
        # label names round 1's inline nit, which holds nothing.
        pull = Synthetic(A)
        should_fix, _ = pull.review("🔍 **Review agent** · round 1 of 3 · "
                                    "head aaaaaaa", ["should-fix", "nit"])
        pull.push(B)
        pull.reply(should_fix,
                   "🛠️ **Implementation agent** · fixed in bbbbbbb")
        pull.reply(should_fix, "🔍 **Review agent** · verified in bbbbbbb")
        pull.review("🔍 **Review agent** · round 2 of 3 · head bbbbbbb · no "
                    "points", body="**Round 1, checked**\n- 1.2: still open")
        pull.comment("🛠️ **Implementation agent** · merged origin/main "
                     "(ccccccc) in ddddddd")
        self.assertIn("\nCaps: 2 of 3 rounds used; 2 of 4 reviews, 1 of 3 "
                      "fixes\n", pull.render())
        # A thread the review agent reopened asks for a fix again, and the
        # answer after it is one.
        pull.reply(should_fix, "🔍 **Review agent** · still wrong: x")
        pull.comment("🛠️ **Implementation agent** · fixed in ddddddd")
        self.assertIn("\nCaps: 2 of 3 rounds used; 2 of 4 reviews, 2 of 3 "
                      "fixes\n", pull.render())

    def test_a_round_with_no_points_waits_for_no_answer(self):
        # As next_step.py decides (idle_round): no answer is due, only the
        # gate and then the next round. Such a round leaves the pull request
        # ready, so a draft is the owner's.
        pull = Synthetic(A)
        point, = pull.review("🔍 **Review agent** · round 1 of 3 · head "
                             "aaaaaaa", ["should-fix"])
        pull.push(B)
        pull.reply(point, "🛠️ **Implementation agent** · fixed in bbbbbbb")
        pull.reply(point, "🔍 **Review agent** · verified in bbbbbbb")
        pull.review("🔍 **Review agent** · round 2 of 3 · head bbbbbbb · no "
                    "points")
        self.assertEqual(pull.table()[1], "round 2 raised no points: "
                         "waiting for review round 3")
        pull.data["pull"]["draft"] = True
        self.assertEqual(pull.table()[1], "round 2 raised no points: "
                         "waiting for review round 3 once the owner marks it "
                         "ready (draft)")
        # A thread the review agent reopened holds it.
        pull.data["pull"]["draft"] = False
        pull.reply(point, "🔍 **Review agent** · still wrong: x")
        self.assertEqual(pull.table()[1], "waiting for the fix "
                         "agent to answer round 2")
        # Once the thread is verified again and the branch moves on (a
        # merge), round 3 is due on the new head, and a draft is still the
        # owner's.
        pull.reply(point, "🔍 **Review agent** · verified in bbbbbbb")
        pull.push(C)
        pull.comment("🛠️ **Implementation agent** · merged main (ccccccc) "
                     "in ccccccc")
        pull.data["pull"]["draft"] = True
        self.assertEqual(pull.table()[1], "round 2 raised no points: "
                         "waiting for review round 3 once the owner marks it "
                         "ready (draft)")
        # The last round leaves the final check.
        pull = Synthetic(A)
        pull.review("🔍 **Review agent** · round 3 of 3 · head aaaaaaa · no "
                    "points")
        self.assertEqual(pull.table()[1], "round 3 raised no points: "
                         "waiting for the final check")

    def test_fixes_then_lgtm(self):
        pull = Synthetic(A)
        should, nit = pull.review(
            "🔍 **Review agent** · round 1 of 3 · head aaaaaaa",
            ["should-fix", "nit"])
        pull.push(B)
        pull.push(C)
        pull.reply(should, "🛠️ **Implementation agent** · fixed in ccccccc")
        pull.reply(nit, "🛠️ **Implementation agent** · declined: it is the "
                        "style of the file around it")
        pull.comment("🛠️ **Implementation agent** · round 1 answered")
        pull.reply(should, "🔍 **Review agent** · verified in ccccccc")
        pull.reply(nit, "🔍 **Review agent** · accepted: fair")
        pull.review("🔍 **Review agent** · LGTM · head ccccccc", ["nit"])
        self.assertEqual(pull.table()[1], "LGTM on ccccccc: waiting for the "
                         "review agent's LGTM comment")
        pull.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{C}")
        rows, now = pull.table()
        self.assertEqual([row[:4] for row in rows], [
            ["1", link(A), "points to fix", "1 should-fix, 1 nit"],
            ["fix", link(C), "pushed 2 commits", "1.1 fixed; 1.2 declined"],
            ["LGTM", link(C), "✅ **LGTM**",
             "nothing left for the owner; 1 nit for the weekly fix; "
             "1.1 verified; 1.2 accepted"]])
        self.assertEqual(now, "✅ **LGTM** at ccccccc, ready to merge")

    def test_final_check_not_ready(self):
        pull = Synthetic(A, draft=True)
        point, = pull.review("🔍 **Review agent** · round 1 of 1 · head "
                             "aaaaaaa", ["must-fix"])
        pull.push(B)
        pull.reply(point, "🛠️ **Implementation agent** · fixed in bbbbbbb")
        pull.reply(point, "🔍 **Review agent** · still wrong: it leaks")
        pull.review("🔍 **Review agent** · final check · head bbbbbbb · not "
                    "ready after 1 rounds")
        rows, now = pull.table()
        self.assertEqual(rows[2][:4], ["final", link(B), "not ready",
                                       "1.1 still open"])
        # The tag's one round is the old rule for no built code: every pull
        # request gets 3 or more now, so round 2 comes once the
        # implementation agent marks it ready.
        self.assertEqual(now, "waiting for the fix agent to mark "
                              "it ready for review round 2")
        # With N's rounds used, it is the owner's.
        for review in pull.data["reviews"]:
            review["body"] = review["body"].replace("round 1 of 1",
                                                    "round 3 of 3")
        self.assertEqual(pull.table()[1], "left to the owner (draft)")
        # 600 lines: N is 5, so round 4 comes.
        pull.data["pull"].update(additions=500, deletions=100)
        self.assertEqual(pull.table()[1], "waiting for the fix "
                         "agent to mark it ready for review round 4")
        # Answered or not: an answer to the final check does not make it
        # the owner's, or another final check (next_step.py's grown_past
        # comes first).
        pull.comment("🛠️ **Implementation agent** · fixed in bbbbbbb")
        self.assertEqual(pull.table()[1], "waiting for the fix "
                         "agent to mark it ready for review round 4")
        pull.data["pull"]["draft"] = False
        self.assertEqual(pull.table()[1], "waiting for review round 4")

    def test_a_design_has_three_rounds_then_is_closed(self):
        pull = Synthetic(A, B, draft=True, branch="auto/design-2026-12-01-5")
        pull.data["files"] = [{"filename": "docs/designs/a.md"}]
        pull.data["pull"].update(additions=450, deletions=0)
        for k in (1, 2, 3):
            pull.review(f"🔍 **Review agent** · round {k} of 3 · head aaaaaaa",
                        ["must-fix"])
            pull.comment(f"🛠️ **Implementation agent** · fixed in bbbbbb{k}")
        body = pull.render()
        self.assertIn("Caps: 3 of 3 rounds used; 3 of 4 reviews, 3 of 3 "
                      "fixes", body)
        self.assertEqual(table(body)[1], "waiting for the fix agent to mark "
                         "it ready for the final check")
        pull.review("🔍 **Review agent** · final check · head bbbbbbb · not "
                    "ready after 3 rounds")
        self.assertEqual(pull.table()[1], "waiting for the design agent to "
                         "close it: its rounds ended without agreement "
                         "(draft)")
        # A branch with other files is no design: N is by its size.
        pull.data["files"].append({"filename": "server/server.cpp"})
        self.assertIn("Caps: 3 of 5 rounds used", pull.render())

    def test_a_final_check_edited_to_no_tag_still_ends_the_rounds(self):
        # The table keeps the check it saw before the edit; next_step.py
        # reads the review as it is now, so its last one is round 3, or none.
        for rounds in (3, 0):
            for branch, now in (
                    ("lookup-inline", "left to the owner (draft)"),
                    ("auto/design-2026-12-01-5", "waiting for the design "
                     "agent to close it: its rounds ended without agreement "
                     "(draft)")):
                with self.subTest(rounds=rounds, branch=branch):
                    pull = Synthetic(A, draft=True, branch=branch)
                    pull.data["files"] = [{"filename": "docs/designs/a.md"}]
                    for k in range(1, rounds + 1):
                        pull.review(f"🔍 **Review agent** · round {k} of 3 · "
                                    "head aaaaaaa", ["must-fix"])
                        pull.comment("🛠️ **Implementation agent** · answered")
                    pull.review("🔍 **Review agent** · final check · head "
                                "aaaaaaa · not ready after 3 rounds")
                    pull.comment(pull.render())
                    pull.data["reviews"][-1]["body"] = (
                        "🔍 **Review agent** · withdrawn, see below")
                    self.assertEqual(pull.table()[1], now)

    def test_an_agreed_design_is_left_to_the_owner(self):
        pull = Synthetic(A, B, draft=True, branch="auto/phase-a-2-77")
        pull.data["files"] = [{"filename": "docs/designs/a.md"}]
        pull.review("🔍 **Review agent** · round 1 of 3 · head aaaaaaa")
        pull.review("🔍 **Review agent** · LGTM · head aaaaaaa")
        pull.review("🔍 **Review agent** · final check · head bbbbbbb · not "
                    "ready after 1 rounds")
        self.assertEqual(pull.table()[1], "left to the owner (draft)")

    def test_only_a_designs_branch_reads_its_files(self):
        responses = recorded(142)
        self.assertEqual(review_loop.gather(
            FakeRest(responses), REPOSITORY, 142)["files"], [])
        files = [{"filename": "docs/designs/a.md"}]
        responses[f"{BASE}/pulls/142"]["head"]["ref"] = "auto/phase-a-2-77"
        responses[f"{BASE}/pulls/142/files"] = files
        data = review_loop.gather(FakeRest(responses), REPOSITORY, 142)
        self.assertEqual(data["files"], files)
        self.assertTrue(review_loop.facts(data)["design"])

    def test_judge_change_left_to_the_owner(self):
        pull = Synthetic(A)
        pull.review("🔍 **Review agent** · round 1 of 3 · head aaaaaaa",
                    ["nit"])
        pull.reply(1002, "🛠️ **Implementation agent**\n\nFixed in the body.")
        pull.review("🔍 **Review agent** · final check · head aaaaaaa · not "
                    "ready: it changes the benchmark judge, so the owner "
                    "judges it")
        rows, now = pull.table()
        self.assertEqual([row[2:4] for row in rows],
                         [["nits only", "1 nit"],
                          ["answered, no push", "1.1 fixed"],
                          ["owner judges", ""]])
        self.assertEqual(rows[1][1], "")
        self.assertEqual(now, "left to the owner, who judges a change to "
                              "the benchmark judge")

    def test_fix_that_only_answered(self):
        pull = Synthetic(A)
        first, second = pull.review(
            "🔍 **Review agent** · round 1 of 3 · head aaaaaaa",
            ["should-fix", "should-fix"])
        pull.reply(first, "🛠️ **Implementation agent** · declined: the "
                          "benchmark shows no difference")
        rows, now = pull.table()
        self.assertEqual(rows[1], ["fix", "", "answered, no push",
                                   "1.1 declined; 1.2 no reply", ""])
        self.assertEqual(now, "waiting for review round 2")

    def test_commits_after_lgtm(self):
        pull = Synthetic(A, B)
        pull.review("🔍 **Review agent** · LGTM · head bbbbbbb")
        pull.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{B}")
        pull.push(C)
        pull.push(D)
        rows, now = pull.table()
        self.assertEqual([row[:4] for row in rows], [
            ["LGTM", link(B), "✅ **LGTM**", "nothing left for the owner"],
            ["push", link(D), "pushed 2 commits", ""]])
        self.assertEqual(now, "commits after the LGTM on bbbbbbb: waiting "
                              "for the final check")

    def test_owner_comment_waits_for_an_answer(self):
        pull = Synthetic(A)
        pull.review("🔍 **Review agent** · round 1 of 3 · head aaaaaaa")
        pull.comment("Please also cover FLUSHALL.")
        self.assertEqual(pull.table()[1], "waiting for the fix "
                         "agent to answer the owner's comment")

    def test_body_only_points_checked_in_the_next_body(self):
        pull = Synthetic(A)
        nit, = pull.review("🔍 **Review agent** · round 1 of 3 · head "
                           "aaaaaaa", ["nit"],
                           body="**Should-fix**\n1. Only here.\n2. Here "
                                "too.\n\n**Nits**\n1. Inline.")
        pull.push(B)
        pull.reply(nit, "🛠️ **Implementation agent** · fixed in bbbbbbb")
        pull.comment("🛠️ **Implementation agent** · round 1 answered\n\n"
                     "- Should-fix 1: fixed in bbbbbbb.\n"
                     "- Should-fix 2: declined: no change is needed.")
        # The body names the inline nit too, but only its thread counts,
        # and it has no reply from the review agent.
        pull.review("🔍 **Review agent** · round 2 of 3 · head bbbbbbb",
                    body="**Round 1, checked**\n"
                         "- Should-fix 2: still open: it still matters.\n"
                         "- Should-fix 1: verified in bbbbbbb.\n"
                         "- Nit 1: verified in bbbbbbb.\n\n"
                         "**Nits**\n1. Nit 1: a new one, not a check.")
        rows, _ = pull.table()
        self.assertEqual([row[:4] for row in rows], [
            ["1", link(A), "points to fix", "2 should-fix, 1 nit"],
            ["fix", link(B), "pushed 1 commit", "1.1, 1.2 fixed; 1.3 declined"],
            ["2", link(B), "points to fix",
             "1 nit; 1.2 verified; 1.3 still open"]])

    def test_checks_out_of_order(self):
        pull = Synthetic(A)
        points = pull.review("🔍 **Review agent** · round 1 of 3 · head "
                             "aaaaaaa", ["nit", "nit", "nit", "nit"])
        pull.push(B)
        for point in points:
            pull.reply(point, "🛠️ **Implementation agent** · fixed in "
                              "bbbbbbb")
        for point in (points[2], points[0], points[3], points[1]):
            pull.reply(point, "🔍 **Review agent** · verified in bbbbbbb")
        self.assertEqual(pull.table()[1], "waiting for review round 2; "
                         "checked so far: 1.1–1.4 verified")
        pull.reply(points[1], "🔍 **Review agent** · still wrong: x")
        pull.review("🔍 **Review agent** · round 2 of 3 · head bbbbbbb")
        rows, now = pull.table()
        self.assertEqual(rows[2][2:4], ["points to fix", "1.1, 1.3, 1.4 "
                                        "verified; 1.2 still open"])
        self.assertEqual(now, "waiting for the fix agent to "
                              "answer round 2")

    def test_lgtm_at_once(self):
        pull = Synthetic(A)
        pull.review("🔍 **Review agent** · LGTM · head aaaaaaa")
        pull.comment(None)
        pull.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{A}")
        body = pull.render()
        self.assertNotIn("rounds 1 to", body)
        self.assertIn("in rounds, then a final check.", body)
        self.assertEqual(table(body)[1],
                         "✅ **LGTM** at aaaaaaa, ready to merge")

    def test_lgtm_is_unmistakable(self):
        # The review agent cannot approve its own account's pull request,
        # so the table marks its LGTM, and only a finished one is ready.
        pull = Synthetic(A, B, draft=True)
        pull.review("🔍 **Review agent** · round 1 of 3 · head aaaaaaa",
                    ["should-fix"])
        pull.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{A}")
        pull.review("🔍 **Review agent** · LGTM · head bbbbbbb")
        body = pull.render()
        self.assertIn("| LGTM | " + link(B) + " | ✅ **LGTM** | ", body)
        rows, now = table(body)
        self.assertEqual([row[2] for row in rows],
                         ["points to fix", "pushed 1 commit", "✅ **LGTM**"])
        # A comment on another head leaves it unfinished.
        self.assertEqual(now, "LGTM on bbbbbbb: waiting for the review "
                              "agent's LGTM comment once the owner marks it "
                              "ready (draft)")
        # Finished on a draft, it waits only for the owner to mark it ready.
        pull.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{B}")
        self.assertEqual(table(pull.render())[1],
                         "✅ **LGTM** at bbbbbbb, ready to merge once the "
                         "owner marks it ready (draft)")
        pull.data["pull"]["draft"] = False
        self.assertEqual(table(pull.render())[1],
                         "✅ **LGTM** at bbbbbbb, ready to merge")

    def test_lgtm_on_an_auto_draft_waits_for_the_owner(self):
        # An LGTM leaves a pull request ready, so a draft after it is the
        # owner's, on the automation's own branches too.
        pull = Synthetic(A, draft=True, branch="auto/2026-12-03-lookup")
        pull.review("🔍 **Review agent** · LGTM · head aaaaaaa")
        self.assertEqual(pull.table()[1], "LGTM on aaaaaaa: waiting for the "
                         "review agent's LGTM comment once the owner marks "
                         "it ready (draft)")
        pull.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{A}")
        pull.data["pull"]["draft"] = False
        self.assertEqual(pull.table()[1],
                         "✅ **LGTM** at aaaaaaa, ready to merge")
        pull.data["pull"]["draft"] = True
        for ref in ("auto/2026-12-03-lookup", "autoresearch", None):
            pull.data["pull"]["head"]["ref"] = ref
            self.assertEqual(pull.table()[1],
                             "✅ **LGTM** at aaaaaaa, ready to merge once the "
                             "owner marks it ready (draft)", ref)

    def test_final_check_edited_to_lgtm_keeps_its_row(self):
        # #141's way: the final check's must-fix, answered in the body with
        # no commit, then the same review edited in place to the LGTM.
        pull = Synthetic(A, draft=True)
        pull.review("🔍 **Review agent** · final check · head aaaaaaa · not "
                    "ready after 3 rounds",
                    body="**Round 3, checked**\n- **Nit 1**: verified\n\n"
                         "### must-fix\n- **final.1** The body is stale.")
        pull.comment("🛠️ **Implementation agent** · final.1 answered in the "
                     "body\n\n- **Must-fix 1** (final.1): fixed in the body.")
        pull.comment(pull.render())  # the table that answer's run left
        review = pull.data["reviews"][0]
        review["body"] = ("🔍 **Review agent** · LGTM · head aaaaaaa\n\n"
                          "**Final check, checked**\n- **Final.1**: verified "
                          "in the body at head aaaaaaa.")
        pull.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{A}")
        body = pull.render()
        rows, now = table(body)
        url = review["html_url"]
        self.assertEqual(rows, [
            ["final", link(A), "not ready", "1 must-fix",
             f"[review]({url}), since edited"],
            ["fix", "", "answered, no push", "final.1 fixed", ""],
            ["LGTM", link(A), "✅ **LGTM**",
             "nothing left for the owner; final.1 verified",
             f"[review]({url})"]])
        self.assertEqual(now, "✅ **LGTM** at aaaaaaa, ready to merge once the "
                              "owner marks it ready (draft)")
        # Without the table's earlier comment, the final check is lost.
        table_comment = pull.data["issue_comments"][1]
        del pull.data["issue_comments"][1]
        self.assertEqual([row[0] for row in pull.table()[0]], ["LGTM", "fix"])
        # Read back, the table is the same: the LGTM keeps the time the
        # first run saw it, which a later run (an hour on) does not move.
        table_comment["body"] = body
        pull.data["issue_comments"].insert(1, table_comment)
        later = review_loop.render(copy.deepcopy(pull.data), REPOSITORY,
                                   NOW + datetime.timedelta(hours=1))
        self.assertEqual(review_loop.comparable(later),
                         review_loop.comparable(body))
        # An edit that keeps the tag updates its row and adds none.
        review["body"] += "\n\n**Nits, left for the owner**\n- a"
        rows, _ = pull.table()
        self.assertEqual([row[:2] + row[3:] for row in rows][2],
                         ["LGTM", link(A), "nothing left for the owner; "
                          "1 nit for the weekly fix; "
                          "final.1 verified", f"[review]({url})"])
        self.assertEqual(len(rows), 3)

    def test_edit_that_keeps_the_verdict_adds_no_row(self):
        # A reviewer corrects a round's count of rounds (#152's
        # `of <max_rounds>`) or an LGTM's head in place: the verdict is the
        # same, so each keeps one row, which reads the new tag.
        pull = Synthetic(A, B)
        pull.review("🔍 **Review agent** · round 1 of 3 · head aaaaaaa",
                    ["nit"])
        pull.review("🔍 **Review agent** · LGTM · head aaaaaaa")
        pull.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{B}")
        pull.comment(pull.render())
        round_one, lgtm = pull.data["reviews"]
        round_one["body"] = round_one["body"].replace("of 3", "of 4")
        lgtm["body"] = lgtm["body"].replace("aaaaaaa", "bbbbbbb")
        body = pull.render()
        rows, now = table(body)
        self.assertEqual([row[:4] for row in rows], [
            ["1", link(A), "nits only", "1 nit"],
            ["push", link(B), "pushed 1 commit", "1.1 no reply"],
            ["LGTM", link(B), "✅ **LGTM**", "nothing left for the owner"]])
        self.assertFalse(any("since edited" in row[4] for row in rows))
        self.assertEqual(now, "✅ **LGTM** at bbbbbbb, ready to merge")
        versions = next(line for line in body.split("\n")
                        if line.startswith(review_loop.VERSIONS))
        stored = json.loads(versions[len(review_loop.VERSIONS):-3])
        self.assertEqual([[version["tag"] for version in stored[key]]
                          for key in ("1001", "1003")],
                         [[{"kind": "round", "head": "aaaaaaa", "round": 1,
                            "of": 4}],
                          [{"kind": "lgtm", "head": "bbbbbbb"}]])
        self.assertEqual(stored["1003"][0]["time"], lgtm["submitted_at"])

    def test_edit_first_seen_after_a_later_review(self):
        # A not-ready final check is answered and edited to the LGTM; a push
        # and a second final check come before the next run. The LGTM came
        # before that final check, so its row does too.
        pull = Synthetic(A, draft=True)
        pull.review("🔍 **Review agent** · final check · head aaaaaaa · not "
                    "ready after 3 rounds", body="### must-fix\n- Stale.")
        pull.comment("🛠️ **Implementation agent** · final.1 answered\n\n"
                     "- **Must-fix 1**: fixed in the body.")
        pull.comment(pull.render())
        pull.data["reviews"][0]["body"] = ("🔍 **Review agent** · LGTM · "
                                           "head aaaaaaa")
        pull.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{A}")
        pull.push(B)
        second = pull.review("🔍 **Review agent** · final check · head "
                             "bbbbbbb · not ready after 3 rounds",
                             ["must-fix"])
        body = pull.render()
        rows, now = table(body)
        self.assertEqual([row[:4] for row in rows], [
            ["final", link(A), "not ready", "1 must-fix"],
            ["fix", "", "answered, no push", "final.1 fixed"],
            ["LGTM", link(A), "✅ **LGTM**", "nothing left for the owner"],
            ["push", link(B), "pushed 1 commit", ""],
            ["final (2)", link(B), "not ready", "1 must-fix"]])
        self.assertEqual(now, "left to the owner (draft)")
        # Its start is stored: a later run, its table read back, agrees.
        pull.data["issue_comments"][1]["body"] = body
        pull.reply(second[0], "🛠️ **Implementation agent** · fixed in "
                              "bbbbbbb")
        self.assertEqual([row[0] for row in pull.table()[0]],
                         ["final", "fix", "LGTM", "push", "final (2)", "fix"])

    def test_new_version_never_starts_before_the_last(self):
        # A run whose clock is behind the stored version still sorts the
        # edit after the version it replaces.
        pull = Synthetic(A)
        pull.review("🔍 **Review agent** · final check · head aaaaaaa · not "
                    "ready after 1 rounds")
        pull.comment(pull.render())
        pull.data["reviews"][0]["body"] = ("🔍 **Review agent** · LGTM · head "
                                           "aaaaaaa")
        early = datetime.datetime(2026, 12, 3, 9, 0,
                                  tzinfo=datetime.timezone.utc)
        rows, _ = table(review_loop.render(copy.deepcopy(pull.data),
                                           REPOSITORY, early))
        self.assertEqual([row[0] for row in rows], ["final", "LGTM"])

    def test_label_check_of_an_inline_point_reads_its_thread(self):
        # `1.1` names an inline point, which only its thread checks (#150's
        # bodies label inline points too).
        pull = Synthetic(A)
        point, = pull.review("🔍 **Review agent** · round 1 of 3 · head "
                             "aaaaaaa", ["nit"])
        pull.push(B)
        pull.reply(point, "🛠️ **Implementation agent** · fixed in bbbbbbb")
        pull.reply(point, "🔍 **Review agent** · still wrong: x")
        pull.review("🔍 **Review agent** · round 2 of 3 · head bbbbbbb",
                    body="**Round 1, checked**\n- 1.1: verified in bbbbbbb")
        self.assertEqual(pull.table()[0][2][3], "1.1 still open")

    def test_unreadable_versions_line(self):
        pull = Synthetic(A)
        pull.review("🔍 **Review agent** · final check · head aaaaaaa · not "
                    "ready after 1 rounds")
        good = pull.render()
        pull.comment(good)
        pull.data["reviews"][0]["body"] = ("🔍 **Review agent** · LGTM · head "
                                           "aaaaaaa")
        self.assertEqual([row[0] for row in pull.table()[0]],
                         ["final", "LGTM"])
        versions = next(line for line in good.split("\n")
                        if line.startswith(review_loop.VERSIONS))
        stored = json.loads(versions[len(review_loop.VERSIONS):-3])
        version, = stored["1001"]
        partial_tag = {"kind": "final", "head": "aaaaaaa"}
        for broken in ("{not json", "[]", *(
                json.dumps({"1001": [{**version, "time": time}]})
                for time in (None, "yesterday", "2026-13-45T00:00:00Z",
                             "2026-12-03T10:01:00")), *(
                json.dumps({"1001": [{**version, "tag": {
                    **version["tag"], "kind": kind}}]})
                for kind in ([], {}, 1, "review")), json.dumps(
                {"1001": [{**version, "checks": [["x", None, 1, "ok"]]}]}),
                json.dumps({"1001": [{**version, "tag": partial_tag}]}),
                json.dumps({"1001": [{**version, "tag": {
                    **version["tag"], "round": 3}}]})):
            pull.data["issue_comments"][0]["body"] = good.replace(
                versions, f"{review_loop.VERSIONS}{broken} -->")
            self.assertEqual([row[0] for row in pull.table()[0]], ["LGTM"],
                             broken)
        # Nested past what the parser's stack holds (a depth that depends
        # on the platform), the line is unreadable too.
        pull.data["issue_comments"][0]["body"] = good
        with mock.patch.object(review_loop.json, "loads",
                               side_effect=RecursionError):
            self.assertEqual([row[0] for row in pull.table()[0]], ["LGTM"])

    def test_qualified_nit_heading_in_the_lgtm(self):
        # #144's LGTM: one inline nit, and the body's list of both.
        pull = Synthetic(A)
        pull.review("🔍 **Review agent** · LGTM · head aaaaaaa", ["nit"],
                    body="**Nits, left for the owner**\n- The inline one.\n"
                         "- One only here.")
        self.assertEqual(pull.table()[0][0][3],
                         "nothing left for the owner; "
                         "2 nit for the weekly fix")
        # nits.py collects none on these, so they are the owner's.
        for branch in review_loop.review_step.NITS_SKIPPED:
            pull.data["pull"]["head"]["ref"] = branch + "2026-12-29"
            self.assertEqual(pull.table()[0][0][3],
                             "2 nit left for the owner")

    def test_rewritten_branch(self):
        pull = Synthetic(A)
        pull.review("🔍 **Review agent** · round 1 of 3 · head aaaaaaa",
                    ["nit"])
        pull.data["commits"] = [{"sha": B}]
        pull.data["pull"]["head"]["sha"] = B
        rows, _ = pull.table()
        self.assertEqual(rows[1][:4], ["push", link(B), "rewrote the branch",
                                       "1.1 no reply"])


class ParseTest(unittest.TestCase):
    def test_body_points(self):
        sections = ("Gate.\n\n**Should-fix**\n- one\n- two\n  more of two\n\n"
                    "**Nits:**\n1. a\n2. b\n\nA closing paragraph.\n- not "
                    "a point")
        self.assertEqual(review_loop.body_points(sections),
                         {"must-fix": 0, "should-fix": 2, "nit": 2})
        tagged = ("**Points** (inline)\n- **should-fix** `a.py`: x\n"
                  "- **nit** `b.py`: y\n- **nit:** z")
        self.assertEqual(review_loop.body_points(tagged),
                         {"must-fix": 0, "should-fix": 1, "nit": 2})
        headings = ("### must-fix\n1. **One.** x\n2. **Two.** y\n\n"
                    "### Nits (body only)\n1. z\n\n   | a | b |\n\n"
                    "### What I checked\n- not a point")
        self.assertEqual(review_loop.body_points(headings),
                         {"must-fix": 2, "should-fix": 0, "nit": 1})
        # A heading or a tagged item may say more after its severity.
        qualified = ("**Nits, left for the owner**\n- a\n- b\n\n"
                     "### Should-fix — body only\n1. c\n\n"
                     "**Left for the owner**\n- **Nit, in the body:** d\n"
                     "- **Must-fix; the gate:** e\n- **Nitpicks** f\n"
                     "- **Nit 2**: fixed")
        self.assertEqual(review_loop.body_points(qualified),
                         {"must-fix": 1, "should-fix": 1, "nit": 3})

    def test_answers(self):
        self.assertEqual(review_loop.answer_status("Fixed in abc"), "fixed")
        self.assertEqual(review_loop.answer_status(" · done in abc"), "fixed")
        self.assertEqual(review_loop.answer_status("declined: not fixed"),
                         "declined")
        self.assertEqual(review_loop.answer_status("Left it for the owner"),
                         "declined")
        self.assertEqual(review_loop.answer_status("Checked: it holds"),
                         "answered")
        named = review_loop.named_answers(
            "**must-fix 1 (x): fixed in the body.** More.\n\n**nits**\n"
            "1. `a.h`: fixed (thread reply).\n3. Declined: no change.\n\n"
            "Nit 4 is declined.")
        self.assertEqual(sorted(named), [("must-fix", 1), ("nit", 1),
                                         ("nit", 3), ("nit", 4)])
        self.assertEqual(review_loop.answer_status(named[("nit", 3)]),
                         "declined")
        joint = review_loop.named_answers(
            "1. **must-fix**, the gate: open.\n2. **should-fix**, x: fixed.\n"
            "3. **nit**, y: declined.\n4. **nit**, z: dropped.")
        self.assertEqual(
            {key: review_loop.answer_status(text)
             for key, text in joint.items()},
            {("must-fix", 1): "answered", ("should-fix", 1): "fixed",
             ("nit", 1): "declined", ("nit", 2): "fixed"})

    def test_body_checks(self):
        # #142's round 2: the heading gives the status.
        self.assertEqual(review_loop.body_checks(
            "**Gate.** Green.\n\n**Round 1, verified**\n- Should-fix 1: x.\n"
            "- Nit 2: `ci_run()` finds runs by `path`.\n\n**What I checked**"
            "\n- Nit 3: not a check."),
            {(1, "should-fix", 1): "verified", (1, "nit", 2): "verified"})
        # Each item's own status wins; one with none under a heading with
        # none is skipped.
        self.assertEqual(review_loop.body_checks(
            "### Round 2\n1. **Nit 1**: still open: x\n"
            "2. Must-fix 1 (`a.py`): accepted: fair\n- Nit 3: looks right\n"
            "- Should-fix 2 · left for the owner\n- Nit 4: still wrong\n"
            "- Should-fix 1: not fixed yet"),
            {(2, "nit", 1): "still open", (2, "must-fix", 1): "accepted",
             (2, "should-fix", 2): "left for the owner",
             (2, "nit", 4): "still open", (2, "should-fix", 1): "still open"})
        # A negated word is still open, in an item or a heading.
        self.assertEqual(review_loop.body_checks(
            "**Round 1, verified**\n- Nit 2: not verified: still fails\n"
            "- Nit 3: not yet verified\n- Nit 4: unverified\n"
            "- Nit 5: not accepted\n\n**Round 2, not verified**\n- Nit 1: x"),
            {(1, "nit", 2): "still open", (1, "nit", 3): "still open",
             (1, "nit", 4): "still open", (1, "nit", 5): "still open",
             (2, "nit", 1): "still open"})
        # A heading right after the list, with no blank line, ends it.
        for heading in ("### What I checked", "**What I checked**"):
            self.assertEqual(review_loop.body_checks(
                f"**Round 1, checked**\n- Nit 1: verified in a\n{heading}\n"
                "- Nit 2: verified in b"),
                {(1, "nit", 1): "verified"}, heading)
        # #141's LGTM checks the final check's point, by its label or by
        # severity; a label names a round's point too.
        self.assertEqual(review_loop.body_checks(
            "**Final check, checked**\n- **Final.1**: verified in the body "
            "at head 3c96a78.\n  - Measured's intro names that run.\n"
            "- Must-fix 2: accepted: fair\n- 2.1: still open\n- final.3: x"),
            {("final", None, 1): "verified",
             ("final", "must-fix", 2): "accepted", (2, None, 1): "still open"})
        # Not under a round's heading: a new round's own list, or a
        # paragraph that names a round.
        self.assertEqual(review_loop.body_checks(
            "**Nits**\n1. Nit 1: verified elsewhere.\n\nRound 1 of an "
            "independent review.\n- Nit 1: verified in abc1234\n\n"
            "**Round 1, verified**\nNo list.\n\nA paragraph.\n- Nit 1: x"),
            {})

    def test_label_list(self):
        self.assertEqual(review_loop.label_list(
            ["1.1", "1.2", "1.3", "1.5", "2.1", "2.2"]),
            "1.1–1.3, 1.5, 2.1, 2.2")


def auto_review_md():
    """auto-review.md, its lines joined."""
    path = os.path.join(DIRECTORY, "..", "..", "..", ".claude", "agents",
                        "auto-review.md")
    with open(path) as file:
        return " ".join(file.read().split())


def doc_spans(pattern):
    """The spans in backticks in auto-review.md that start with `pattern`,
    its placeholders filled. A round's `of <max_rounds>` is the decision's
    count, sized by review_step.rounds_for, so a real tag carries a number."""
    filled = {"<k>": "2", "<max_rounds>": "4", "<sha7>": "abc1234",
              "<commit>": "abc1234", "<why>": "fair"}
    lines = []
    for span in re.findall(f"`({pattern}[^`]*)`", auto_review_md()):
        for placeholder, value in filled.items():
            span = span.replace(placeholder, value)
        lines.append(span)
    return lines


def doc_tag_lines():
    """The review agent's tag lines in auto-review.md."""
    return doc_spans(r"🔍 \*\*Review agent")


class TagsTest(unittest.TestCase):
    """review_loop.py reads the same tags as next_step.py."""

    LINES = [
        "🔍 **Review agent** · round 1 of 3 · head 265f933",
        "🔍 **Review agent** · round 2 of 5 · head 6131558e8ab6a8ba",
        "🔍 **Review agent** · final check · head aff407a",
        "🔍 **Review agent** · final check · head aff407a · not ready after "
        "3 rounds",
        "🔍 **Review agent** · final check · head aff407a · not ready: it "
        "changes the benchmark judge, so the owner judges it",
        "🔍 **Review agent** · LGTM · head c4c1369",
        "🔍 **Review agent: LGTM** — ready to merge",
        "🔍 **Review agent** · verified in 6131558",
        "🔍 **Review agent** · **must-fix**",
        "Automated review (daily automation, review agent): round 1",
        "🛠️ **Implementation agent** · round 1 answered in 6131558",
    ]

    def check(self, line):
        mine = review_loop.parse_tag(line)
        theirs = review_step.review_events([{"body": line + "\n\nBody.",
                                           "submitted_at": "t",
                                           "commit_id": "0" * 40}])
        if line.startswith(review_step._LEGACY):
            self.assertIsNone(mine, line)
            return
        self.assertEqual(len(theirs), 0 if mine is None else 1, line)
        if mine:
            event = theirs[0]
            self.assertEqual(
                (mine["kind"], mine["head"], mine.get("round")),
                (event["kind"], event["head"], event.get("round")), line)
            if mine["kind"] == "final":
                self.assertEqual(mine["not_ready"], event["not_ready"], line)

    def test_fixture_lines(self):
        for line in self.LINES:
            self.check(line)
        kinds = [review_loop.parse_tag(line) for line in self.LINES]
        self.assertEqual(sum(kind is not None for kind in kinds), 6)

    def test_auto_review_md_lines(self):
        lines = doc_tag_lines()
        for line in lines:
            self.check(line)
        kinds = {review_loop.parse_tag(line)["kind"] for line in lines
                 if review_loop.parse_tag(line)}
        self.assertEqual(kinds, {"round", "final", "lgtm"})
        self.assertTrue(any(review_loop._POINT.match(line) for line in lines))
        self.assertTrue(any(review_loop._CHECKED.match(line)
                            for line in lines))
        judge = [review_loop.parse_tag(line) for line in lines
                 if "judges" in line]
        self.assertTrue(judge and all(tag["judge"] for tag in judge))

    def test_auto_review_md_body_checks(self):
        """The form auto-review.md gives a later review's check of a point
        only an earlier body listed."""
        heading, = doc_spans(r"\*\*Round ")
        final, = doc_spans(r"\*\*Final check, ")
        item, = doc_spans(r"- Nit ")
        label, = doc_spans(r"- <k>\.")
        self.assertEqual(review_loop.body_checks(f"{heading}\n{item}"),
                         {(2, "nit", 2): "verified"})
        self.assertEqual(review_loop.body_checks(
            f"{heading}\n{label}\n\n{final}\n{item}"),
            {(2, None, 3): "verified", ("final", "nit", 2): "verified"})
        for other, status in (("accepted: <why>", "accepted"),
                              ("still open: <why>", "still open"),
                              ("left for the owner", "left for the owner")):
            self.assertIn(f"`{other}`", auto_review_md())
            self.assertEqual(review_loop.body_checks(
                f"{heading}\n- Nit 2: {other.replace('<why>', 'fair')}"),
                {(2, "nit", 2): status}, other)

    def test_auto_review_md_conclusions(self):
        """The LGTM's and a not-ready final check's last lines: the tags
        and the counts read as before."""
        lgtm = "**Conclusion: ✅ LGTM, ready to merge**"
        self.assertEqual(auto_review_md().count(f"`{lgtm}`"), 2)
        not_ready = doc_spans(r"\*\*Conclusion: not ready\*\*: ")
        self.assertEqual(len(not_ready), 2)
        for first, last in (
                ("🔍 **Review agent** · LGTM · head abc1234", lgtm),
                (review_step.LGTM_COMMENT + " — ready to merge", lgtm),
                ("🔍 **Review agent** · final check · head abc1234 · not "
                 "ready after 3 rounds", not_ready[0]),
                ("🔍 **Review agent** · final check · head abc1234 · not "
                 "ready: it changes the benchmark judge, so the owner judges "
                 "it", not_ready[1])):
            body = f"{first}\n\n**Nits**\n1. a\n2. b\n\n{last}"
            self.assertEqual(review_loop.parse_tag(body),
                             review_loop.parse_tag(first), first)
            self.assertEqual(review_loop.body_points(body)["nit"], 2, first)
            self.assertEqual(review_loop.body_checks(
                f"**Round 1, checked**\n- Nit 1: verified in abc1234\n\n"
                f"{last}\n- Nit 2: verified in abc1234"),
                {(1, "nit", 1): "verified"}, first)

    def test_table_is_never_an_owner_comment(self):
        body = review_loop.render(data_of(recorded(142), 142), REPOSITORY,
                                  NOW)
        self.assertEqual(review_step.poster(body, OWNER), "review")
        self.assertFalse(body.startswith(review_step.LGTM_COMMENT))
        self.assertIsNone(review_loop.parse_tag(body))
        self.assertEqual(review_step.review_events(
            [{"body": body, "submitted_at": "t"}]), [])
        self.assertEqual(review_loop.LGTM_COMMENTS,
                         review_step.LGTM_COMMENTS)
        for line in self.LINES:
            self.assertEqual(review_loop.first_line(line + "\r\nx"),
                             review_step.first_line(line + "\nx"))

    def test_a_strangers_post_is_left_out_as_next_step_leaves_it(self):
        for body in self.LINES + ["Looks good"]:
            self.assertIsNone(review_loop.poster(body, "stranger", "NONE"))
            self.assertEqual(review_loop.poster(body, OWNER, "OWNER"),
                             review_step.poster(body, OWNER, "OWNER"), body)

    def test_the_design_review_agents_posts_are_read_the_same(self):
        found = 0
        for line in self.LINES:
            theirs = line.replace("🔍 **Review agent",
                                  "🧭 **Design review agent")
            found += theirs != line
            for module in (review_loop, review_step):
                self.assertEqual(module.poster(theirs, OWNER),
                                 module.poster(line, OWNER), theirs)
                self.assertEqual(module.poster(theirs, "claude[bot]"),
                                 module.poster(line, "claude[bot]"), theirs)
            self.assertEqual(review_loop.parse_tag(theirs),
                             review_loop.parse_tag(line), theirs)
            self.assertEqual(review_loop.checked_status(theirs),
                             review_loop.checked_status(line), theirs)
        self.assertEqual(found, 9)

    def test_poster_reads_as_next_step(self):
        for body in self.LINES + ["  [review agent] ok", "Looks good", "",
                                  "[implementation agent] Hi"]:
            self.assertEqual(review_loop.poster(body, OWNER),
                             review_step.poster(body, OWNER), body)
        self.assertIsNone(review_loop.poster("x", "github-actions[bot]"))
        for body in ("🔍 **Review agent** · round 1 of 3 · head 1234567",
                     "🛠️ **Implementation agent** · fixed in 1234567",
                     "📐 **Design agent** · fixed in 1234567",
                     "Looks good"):
            self.assertEqual(
                review_loop.poster(body, "claude[bot]") or "bot",
                review_step.poster(body, "claude[bot]"), body)


class SharedBodyTest(unittest.TestCase):
    """review_body.py is the one reading of how a review body lists and
    checks points. next_step.py imports it; a copy there (#151 kept one
    under these names) fails here once it differs."""

    # The name a copy in next_step.py has: the name in review_body.py.
    COPIES = {"_QUALIFIER": "QUALIFIER", "_HEADING": "HEADING",
              "_ITEM": "ITEM", "_TAGGED_ITEM": "TAGGED_ITEM",
              "_ROUND_HEADING": "CHECKED_HEADING",
              "_ANY_HEADING": "ANY_HEADING", "_CHECK_ITEM": "CHECK_ITEM",
              "_CHECK_WORDS": "CHECK_WORDS", "_ITEM_STATUS": "ITEM_STATUS",
              "_HEADING_STATUS": "HEADING_STATUS"}

    def test_next_step_keeps_no_drifted_copy(self):
        for copy_name, name in self.COPIES.items():
            if not hasattr(review_step, copy_name):
                continue
            theirs = getattr(review_step, copy_name)
            mine = getattr(review_body, name)
            if isinstance(mine, re.Pattern):
                theirs = (theirs.pattern, theirs.flags)
                mine = (mine.pattern, mine.flags)
            self.assertEqual(theirs, mine, f"review_step.{copy_name} differs "
                             f"from review_body.{name}: import it")

    def test_review_loop_reads_with_it(self):
        self.assertIs(review_loop.body_points, review_body.body_points)
        self.assertIs(review_loop.body_checks, review_body.body_checks)
        self.assertIs(review_loop.CHECKS, review_body.CHECKS)

    def test_next_step_numbers_points_as_the_table_does(self):
        # A check by label (`- 1.3: still open`) names the point the table
        # labels so; next_step.py finds its severity in review_events()'s
        # "points" (next_step_test.py's BodyPointsTest checks an inline
        # point without its review's id).
        self.assertEqual(
            (review_step._POINT.pattern, review_step._POINT.flags),
            (review_loop._POINT.pattern, review_loop._POINT.flags))
        for number in (136, 141, 142, 144):
            data = data_of(recorded(number), number)
            loop = review_loop.Loop(data, REPOSITORY, NOW)
            theirs = [(event["time"], [point["severity"]
                                       for point in event["points"]])
                      for event in loop.events]
            mine = [(event["time"], event["points"]) for event in
                    review_step.review_events(data["reviews"],
                                            data["review_comments"])
                    if "points" in event]
            with self.subTest(number=number):
                self.assertTrue(any(points for _, points in theirs))
                self.assertEqual(mine, theirs)


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self.responses = recorded(142)
        self.comments = self.responses[f"{BASE}/issues/142/comments"]
        self.writer = FakeWriter()

    def update(self, dry_run=False, now=NOW):
        return review_loop.update(FakeRest(self.responses), self.writer,
                                  REPOSITORY, 142, now, dry_run)

    def add(self, body, number):
        self.comments.append({"id": number, "user": {"login": OWNER},
                              "body": body,
                              "created_at": f"2026-12-03T14:0{number}:00Z",
                              "html_url": f"https://example.invalid/{number}"})

    def test_creates_once(self):
        self.assertIn("created", self.update())
        method, path, fields = self.writer.calls[0]
        self.assertEqual((method, path),
                         ("POST", f"{BASE}/issues/142/comments"))
        self.assertTrue(fields["body"].startswith(review_loop.TITLE))
        self.assertTrue(fields["body"].rstrip().endswith(review_loop.MARKER))

    def test_unchanged_but_for_the_time(self):
        body = review_loop.render(data_of(self.responses, 142), REPOSITORY,
                                  NOW - datetime.timedelta(hours=3))
        self.add(body.replace("\n", "\r\n"), 1)
        self.assertIn("unchanged", self.update())
        self.assertEqual(self.writer.calls, [])

    def test_moving_the_script_does_not_repost_a_table(self):
        body = review_loop.render(data_of(self.responses, 142), REPOSITORY, NOW)
        self.assertIn("review-fix/review_loop.py", body)
        self.add(body.replace("review-fix/review_loop.py", "review_loop.py"), 1)
        self.assertIn("unchanged", self.update())
        self.assertEqual(self.writer.calls, [])

    def test_a_strangers_quoted_table_is_no_table(self):
        table = review_loop.render(data_of(self.responses, 142), REPOSITORY, NOW)
        self.add(table, 1)
        self.add("I saw this marker " + review_loop.MARKER, 2)
        self.add(table, 3)
        self.comments[-1]["user"]["login"] = "stranger"
        self.comments[-1]["author_association"] = "NONE"
        self.assertFalse(review_loop.stored_versions(self.comments[-2:]))
        # The agents' own table is kept as it is.
        result = review_loop.update(FakeRest(self.responses), self.writer, REPOSITORY,
                                    142, NOW)
        self.assertIn("unchanged", result)
        self.assertEqual(self.writer.calls, [])
        # Without it, the stranger's is none: one is created.
        self.comments[:] = [c for c in self.comments if c["id"] != 1]
        result = review_loop.update(FakeRest(self.responses), self.writer, REPOSITORY,
                                    142, NOW)
        self.assertIn("created", result)
        self.assertEqual(self.writer.calls[0][0], "POST")

    def test_edits_the_oldest(self):
        table = review_loop.render(data_of(self.responses, 142), REPOSITORY, NOW)
        self.add(table.replace("Now:", "Now: stale"), 2)
        self.add(table.replace("Now:", "Now: older"), 1)
        self.assertIn("edited", self.update())
        self.assertEqual([(m, p) for m, p, _ in self.writer.calls],
                         [("PATCH", f"{BASE}/issues/comments/1")])

    def test_dry_run_writes_nothing(self):
        out = self.update(dry_run=True)
        self.assertTrue(out.startswith(review_loop.TITLE))
        self.assertIn("would create", out)
        self.assertEqual(self.writer.calls, [])

    def test_no_rounds_posts_nothing(self):
        self.responses[f"{BASE}/pulls/142/reviews"] = []
        self.assertIn("no tagged review yet", self.update())
        self.assertEqual(self.writer.calls, [])

    def test_write_error_is_its_last_line(self):
        class Result:
            returncode = 1
            stdout = b""

        def run(stderr):
            Result.stderr = stderr
            return lambda *args, **kwargs: Result

        original = review_loop.subprocess.run
        self.addCleanup(setattr, review_loop.subprocess, "run", original)
        for stderr, last in ((b"x\ngh: Not Found (HTTP 404)\n",
                              "gh: Not Found (HTTP 404)"), (b"", "failed")):
            review_loop.subprocess.run = run(stderr)
            with self.assertRaises(RestError) as raised:
                review_loop.Writer().send("PATCH", "a/b", {"body": "x"})
            self.assertEqual(str(raised.exception),
                             f"gh api -X PATCH a/b: {last}")

    def test_failure_is_one_error_line(self):
        del self.responses[f"{BASE}/pulls/142/commits"]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = review_loop.main(["142"], FakeRest(self.responses),
                                    self.writer, NOW)
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertRegex(stderr.getvalue(), r"\Aerror: no fixture for .*\n\Z")
        self.assertEqual(self.writer.calls, [])


if __name__ == "__main__":
    unittest.main()

"""Tests for nits.py: which nits a merged pull request left, and when the
week's turn is due."""

import datetime
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import loop_paths

loop_paths.include(loop_paths.REVIEW, loop_paths.IMPROVE)
import nits

NOW = datetime.datetime(2026, 12, 29, 3, 0, tzinfo=datetime.timezone.utc)
REPO = "o/r"
HEAD = "a" * 40
BOT = {"login": "claude[bot]"}
LGTM = "🔍 **Review agent** · LGTM · head aaaaaaa\n\nFine.\n\n"


def ago(**time):
    return (NOW - datetime.timedelta(**time)).strftime("%Y-%m-%dT%H:%M:%SZ")


def review(body, days=1, number=1, user=None):
    return {"id": number, "user": user or BOT, "body": body,
            "submitted_at": ago(days=days)}


def comment(number, body, to=None, path="CLAUDE.md", user=None):
    return {"id": number, "user": user or BOT, "body": body, "path": path,
            "in_reply_to_id": to, "html_url": f"https://x/{number}"}


def point(number, text, severity="nit", **fields):
    return comment(number, f"🔍 **Review agent** · **{severity}**\n\n{text}",
                   **fields)


def pull(number, days=1, ref="feature", repo=REPO, merged=True):
    time = ago(days=days)
    return {"number": number, "merged_at": time if merged else None,
            "updated_at": time, "head": {"ref": ref, "sha": HEAD, "repo": {
                "full_name": repo}}}


def turn(days, outcome="success", numbers=(), left=False, **fields):
    return {"action": "fix-nits", "time": ago(days=days), "outcome": outcome,
            "nits": list(numbers), "nits_left": left, **fields}


class FakeRest:
    """GitHub, with these pull requests and each one's reviews. main's CI
    ended with `ci` on HEAD, and main is at `head`."""

    def __init__(self, closed, reviews, opened=(), ci="success", head=HEAD):
        self.closed, self.reviews, self.head = closed, reviews, head
        self.opened, self.ci, self.paths = list(opened), ci, []

    def get(self, path):
        self.paths.append(path)
        if "/pulls?state=closed" in path:
            page = int(path.rsplit("=", 1)[1])
            return self.closed[100 * (page - 1):100 * page]
        if "/actions/workflows/ci.yml/runs" in path:
            return {"workflow_runs": [{
                "status": "completed", "conclusion": self.ci,
                "created_at": ago(hours=1), "head_sha": HEAD}]}
        assert path.endswith("/git/ref/heads/main"), path
        return {"object": {"sha": self.head}}

    def get_all(self, path):
        self.paths.append(path)
        if path.endswith("/pulls?state=open"):
            return self.opened
        number = int(path.split("/")[-2])
        found = self.reviews.get(number, ([], []))
        return found[0] if path.endswith("/reviews") else found[1]


class OfPullTest(unittest.TestCase):
    def test_the_lgtms_list_and_the_threads_nobody_answered(self):
        body = LGTM + "**Nits, left for the owner**\n- `a.py`: wrong word"
        found = nits.of_pull([review(body)], [
            point(1, "Unanswered."),
            point(2, "Fixed."),
            comment(3, "🛠️ **Implementation agent**: fixed in abc", to=2),
            point(4, "Checked."),
            comment(5, "🔍 **Review agent** · accepted: fine", to=4),
            # A stranger's reply answers nothing, and their nit is none.
            comment(6, "ok", to=1, user={"login": "someone"}) |
            {"author_association": "NONE"},
            point(7, "Forged.", user={"login": "someone"}) |
            {"author_association": "NONE"},
            point(8, "Worth a round.", severity="should-fix")])
        self.assertEqual(found, [
            {"nit": "`a.py`: wrong word"},
            {"nit": "Unanswered.", "file": "CLAUDE.md",
             "url": "https://x/1"}])

    def test_a_nit_left_for_the_owner_is_still_open(self):
        fixer = "🛠️ **Implementation agent**: "
        left = "🔍 **Review agent** · left for the owner"
        for replies, is_open in (
                ([left], True),
                ([fixer + "a workflow, which I may not push", left], True),
                ([left, fixer + "fixed in abc"], False),
                ([left, "🔍 **Review agent** · verified in abc"], False)):
            with self.subTest(replies):
                thread = [point(1, "A nit.")] + [
                    comment(2 + index, body, to=1)
                    for index, body in enumerate(replies)]
                # GitHub's order does not matter.
                found = nits.of_pull([review(LGTM)], thread[::-1])
                self.assertEqual([nit["nit"] for nit in found],
                                 ["A nit."] if is_open else [])

    def test_a_second_lgtm_keeps_the_nits_of_the_first(self):
        # As on #151, whose LGTM after a merge of main lists none.
        first = review(LGTM + "**Nits**\n- a\n- b", days=3)
        again = review(LGTM + "It covers the merge.", days=2, number=2)
        self.assertEqual(nits.of_pull([again, first], []),
                         [{"nit": "a"}, {"nit": "b"}])
        # One that both list comes once.
        both = review(LGTM + "**Nits**\n- b\n- c", days=1, number=3)
        self.assertEqual(nits.of_pull([first, again, both], []),
                         [{"nit": "a"}, {"nit": "b"}, {"nit": "c"}])
        # The fix agent had those from before a round that asked for a fix.
        between = review("🔍 **Review agent** · round 2 of 3 · head bbbbbbb",
                         days=2, number=4)
        self.assertEqual(nits.of_pull([first, between, both], []),
                         [{"nit": "b"}, {"nit": "c"}])

    def test_a_line_that_points_to_an_inline_nit_is_not_a_second_one(self):
        body = LGTM + ("**Nits**\n- 1.2: the inline one\n- LGTM.1: this too\n"
                       "- `b.md` (inline): and this\n- `c.md`: its own")
        inline = [point(1, "The inline one.")]
        self.assertEqual([one["nit"] for one in
                          nits.of_pull([review(body)], inline)],
                         ["`c.md`: its own", "The inline one."])
        # Without any inline one, each is the only place it is told.
        self.assertEqual(len(nits.of_pull([review(body)], [])), 4)
        # How reviews wrote a label, and versions, which are none.
        for text, is_label in (
                ("**1.2**: x", True), ("**1.2:** x", True),
                ("LGTM.3 x", True), ("**final.1** x", True),
                ("**1.1** (inline, `a.cpp:4`) x", True),
                ("8.12 renamed the field in `a.md`", False),
                ("3.10 is the oldest Python", False)):
            with self.subTest(text):
                self.assertEqual(
                    len(nits.of_pull([review(LGTM + f"**Nits**\n- {text}")],
                                     inline)), 1 if is_label else 2)

    def test_only_an_lgtm_as_the_last_review_counts(self):
        lgtm = review(LGTM + "**Nits**\n- a", days=2)
        later = review("🔍 **Review agent** · round 2 of 3 · head bbbbbbb\n\n"
                       "**Nits**\n- b", days=1, number=2)
        self.assertEqual(nits.of_pull([lgtm], []), [{"nit": "a"}])
        self.assertEqual(nits.of_pull([later, lgtm], []), [])
        self.assertEqual(nits.of_pull([], [point(1, "No review.")]), [])
        # A should-fix that the final check left is the owner's.
        self.assertEqual(nits.of_pull([review(
            LGTM + "**Should-fix, left for the owner**\n- c")], []), [])


class PendingTest(unittest.TestCase):
    LEFT = ([review(LGTM + "**Nits**\n- a\n- b")], [])

    def pending(self, log=(), closed=None, reviews=None, **fields):
        self.rest = FakeRest([pull(5)] if closed is None else closed,
                             {5: self.LEFT} if reviews is None else reviews,
                             **fields)
        return nits.pending(self.rest, list(log), NOW, REPO)

    def test_the_weeks_step(self):
        step, why = self.pending()
        self.assertEqual(why, "2 nits that came with the LGTM of 1 merged "
                         "pull request")
        self.assertEqual(step, {
            "action": "fix-nits", "pr": None, "reason": why,
            "nits": [{"pr": 5, "nit": "a"}, {"pr": 5, "nit": "b"}],
            "nits_from": [5], "nits_left": False})

    def test_it_comes_once_a_week(self):
        for days, outcome, left, due in (
                (6, "success", False, False), (7, "success", False, True),
                (6, "rejected", False, False), (1, "failure", False, True),
                (1, "usage-limit", False, True), (1, "success", True, True)):
            with self.subTest(days=days, outcome=outcome, left=left):
                log = [turn(20), turn(days, outcome, left=left)]
                self.assertEqual(nits.due(log, NOW), due)
                step, why = self.pending(log)
                self.assertEqual(bool(step), due)
                if not due:
                    self.assertEqual((why, self.rest.paths),
                                     ("done this week", []))

    def test_no_nit_comes_twice(self):
        closed = [pull(6), pull(5, days=2)]
        reviews = {5: self.LEFT, 6: self.LEFT}
        step, _ = self.pending([turn(8, numbers=[5])], closed, reviews)
        self.assertEqual(step["nits_from"], [6])
        # A run that failed went through nothing.
        step, _ = self.pending([turn(8, "failure", [5])], closed, reviews)
        self.assertEqual(step["nits_from"], [5, 6])
        self.assertEqual(self.pending([turn(8, numbers=[5, 6])], closed,
                                      reviews),
                         (None, "no merged pull request left a nit"))
        # A limit that stopped the agent after it opened its pull request
        # does not bring them again, one before that does.
        for after, numbers in (("opened #9", [6]), ("fix-nits:main", [5, 6]),
                               (None, [5, 6])):
            step, _ = self.pending([turn(8, "usage-limit", [5], next=after)],
                                   closed, reviews)
            self.assertEqual(step["nits_from"], numbers, after)

    def test_which_pull_requests_it_reads(self):
        closed = [pull(1, ref="auto/nits-2026-12-20-7"),
                  pull(2, ref="cases/2026-12-21"), pull(3, repo="x/r"),
                  pull(4, merged=False), pull(5, days=3), pull(6, days=9),
                  pull(7, days=15)]
        step, _ = self.pending(closed=closed, reviews=dict.fromkeys(
            range(1, 8), self.LEFT))
        # The oldest merge first.
        self.assertEqual(step["nits_from"], [6, 5])

    def test_the_rest_waits_for_the_next_pull_request(self):
        for counts, total, read, left in (
                ((8, 8, 8, 8, 8), 16, [1, 2], True),
                ((19, 19, 19), 19, [1], True),
                ((10, 10), 20, [1, 2], False),
                # All later ones wait too: the oldest merge comes first.
                ((15, 8, 3), 15, [1], True),
                # One pull request can have more by itself.
                ((25, 1), 25, [1], True), ((25,), 25, [1], False),
                # One without a nit brings no turn after this one.
                ((20, 0, 0), 20, [1, 2, 3], False),
                ((25, 0, 1), 25, [1, 2], True)):
            with self.subTest(counts):
                numbers = range(1, len(counts) + 1)
                step, _ = self.pending(
                    closed=[pull(number, days=9 - number)
                            for number in numbers],
                    reviews={number: ([review(LGTM + "**Nits**\n" + "".join(
                        f"- {n}\n" for n in range(count)))], [])
                             for number, count in zip(numbers, counts)})
                self.assertEqual((len(step["nits"]), step["nits_from"],
                                  step["nits_left"]), (total, read, left))

    def test_an_older_page_is_read_only_when_it_can_matter(self):
        for days, pages in ((1, 2), (15, 1)):
            closed = [pull(number, days=days) for number in range(100)]
            nits.merged(rest := FakeRest(closed, {}), NOW, REPO)
            self.assertEqual(len(rest.paths), pages)

    def test_what_makes_it_wait(self):
        self.assertEqual(self.pending(opened=[pull(
            9, ref="auto/nits-2026-12-28-3")]), (None, "#9 is still open"))
        for fields in ({"ci": "failure"}, {"head": "b" * 40}):
            # The second: main moved past its last green run.
            self.assertEqual(self.pending(**fields),
                             (None, "waiting for green CI on main"), fields)
        step, why = self.pending(closed=[{"number": 1,
                                          "merged_at": ago(days=1)}])
        self.assertIsNone(step)
        self.assertIn("GitHub could not say", why)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests of eval_compare.py and its workflow. No network.

Run: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import contextlib
import datetime
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.IMPROVE)
import coordinator  # noqa: E402
import eval_compare as compare  # noqa: E402
import improve_step  # noqa: E402
import model_quota  # noqa: E402

NOW = datetime.datetime(2026, 12, 28, 12, tzinfo=datetime.timezone.utc)
HEAD = "a" * 40
MAIN = "b" * 40
AGENT, SECOND = compare.AGENT, compare.SECOND
BODY = f"""🔍 **Review agent** · round 1 of 3 · head {HEAD[:7]}

- A summary's item is no point (must-fix).

**Should-fix**

- The first line
  and its second.

**Nits**

- A nit.

**Checked**

- The gate.
"""


def pull(number, **fields):
    return {"number": number, "title": "A title", "body": "What it does",
            "head": {"sha": "c" * 40,
                     "repo": {"full_name": compare.REPOSITORY}},
            "base": {"ref": "main"}, **fields}


LGTM = f"🔍 **Review agent** · LGTM · head {HEAD[:7]}\n\nNothing found."


def review(body=BODY, login="claude[bot]", when="2026-12-28T10:00:00Z"):
    return {"id": 7, "user": {"login": login}, "body": body,
            "author_association": "NONE",
            "commit_id": HEAD, "submitted_at": when}


def inline(text, review_id=7, login="claude[bot]", **fields):
    return {"id": 1, "user": {"login": login}, "path": "a.py", "line": None,
            "original_line": 12, "pull_request_review_id": review_id,
            "author_association": "NONE",
            "created_at": "2026-12-28T10:00:00Z",
            "body": f"🔍 **Review agent** · {text}", **fields}


def point(text="x", severity="must-fix", path="a.py", line=1):
    return {"severity": severity, "path": path, "line": line, "text": text}


CALLS = [("cd build && run it", "one line\nit is  wrong\n"),
         ("run that", "fine")]


def answer(name, verdict="proven", same_as=None, command="run it",
           output="it is wrong", quotes=()):
    return {"id": name, "same_as": same_as, "verdict": verdict,
            "command": command, "output": output, "quotes": list(quotes),
            "why": "because"}


class FakeRest:
    """The GitHub answers these functions read, and what they write."""

    def __init__(self, pulls=(), reviews=None, comments=(), files=None):
        self.pulls, self.comments = list(pulls), list(comments)
        self.reviews = reviews or {}
        self.files = files or ["README.md", "REVIEW.md"]
        self.issue, self.notes = None, []
        self.edits, self.events = [], []  # as GraphQL gives them

    def get(self, path):
        path = path[len(compare.BASE) + 1:]
        if path.startswith("issues?"):
            return [self.issue] if self.issue else []
        if path.startswith("pulls?"):
            return self.pulls
        if path.startswith("compare/"):
            return {"merge_base_commit": {"sha": MAIN}}
        if path == f"git/trees/{MAIN}":
            return {"tree": [{"path": name} for name in self.files]}
        return next(one for one in self.pulls
                    if path == f"pulls/{one['number']}")

    def get_all(self, path):
        path = path[len(compare.BASE) + 1:]
        if path.startswith("issues/"):
            return self.notes
        number = int(path.split("/")[1])
        return (self.reviews.get(number, []) if path.endswith("/reviews")
                else self.comments)

    def history(self, number):
        one = next(one for one in self.pulls if one["number"] == number)
        return {"data": {"repository": {"pullRequest": {
            "title": one["title"], "body": one["body"],
            "baseRefName": one["base"]["ref"],
            "userContentEdits": {"nodes": self.edits},
            "timelineItems": {"nodes": self.events}}}}}

    def send(self, method, path, fields):
        if path == "graphql":
            return self.history(fields["variables"]["pr"])
        if path.endswith("/comments"):
            self.notes.append({"user": {"login": compare.BOT}, **fields})
        elif method == "PATCH":
            self.issue.update(fields)
        else:
            self.issue = {"number": 50, **fields}
        return self.issue

    def mark(self, **mark):
        self.issue = {"number": 50, "title": compare.TITLE}
        self.notes.append({"user": {"login": compare.BOT}, "body":
                           f"{compare.MARK}{json.dumps(mark)} -->\ntext"})


class PickTest(unittest.TestCase):
    def pick(self, rest, only=None, waits=None):
        chosen, found, why = compare.pick(rest, rest, NOW, only, waits)
        return chosen and chosen["number"], found, why

    def test_the_oldest_first_review_is_next_at_its_own_commit(self):
        rest = FakeRest([pull(9), pull(8), pull(7)],
                        {9: [review()], 8: [review()]})
        number, found, _ = self.pick(rest)
        self.assertEqual((number, found["head"], found["base"]),
                         (8, HEAD, MAIN))

    def test_what_is_compared_or_failed_twice_is_over(self):
        rest = FakeRest([pull(9), pull(8), pull(7)],
                        {n: [review()] for n in (7, 8, 9)})
        rest.mark(kind="result", pr=7, counts={}, costs={})
        rest.mark(kind="failed", pr=8)
        self.assertEqual(self.pick(rest)[0], 8)
        rest.mark(kind="limit", pr=8, until=0)
        self.assertEqual(self.pick(rest)[0], 8)
        rest.mark(kind="failed", pr=8)
        self.assertEqual(self.pick(rest)[0], 9)

    def test_it_waits_for_the_reset_of_a_limit_that_stopped_it(self):
        rest = FakeRest([pull(8)], {8: [review()]})
        end = int(NOW.timestamp())
        rest.mark(kind="limit", pr=8, until=end + 1)
        rest.mark(kind="limit", pr=8, until=end - 60)
        self.assertEqual(self.pick(rest)[0], None)
        self.assertEqual(self.pick(rest, 8)[0], 8)
        rest.notes.pop(0)
        rest.mark(kind="limit", pr=8, until=end)
        self.assertEqual(self.pick(rest)[0], 8)

    def test_only_a_recent_first_review_by_the_review_agent_counts(self):
        for entry in (review(login="someone"), review("🔍 Untagged"),
                      review(when="2026-12-21T10:00:00Z")):
            self.assertIsNone(self.pick(FakeRest([pull(8)], {8: [entry]}))[0])
        fork = pull(8, head={"sha": HEAD, "repo": {"full_name": "x/y"}})
        self.assertIsNone(self.pick(FakeRest([fork], {8: [review()]}))[0])

    def test_a_review_with_the_second_ones_points_is_left_out(self):
        both = review()
        both["body"] += f"\n{compare.second_review.LINE} none (a limit)\n"
        self.assertIsNone(self.pick(FakeRest([pull(8)], {8: [both]}))[0])

    def test_an_lgtm_is_a_first_review_and_the_earliest_one_counts(self):
        rest = FakeRest([pull(8)], {8: [review(LGTM)]})
        self.assertEqual(self.pick(rest)[1]["head"], HEAD)
        later = {**review(LGTM, when="2026-12-28T11:00:00Z"), "id": 9}
        rest = FakeRest([pull(8)], {8: [later, review()]})
        self.assertEqual(self.pick(rest)[1]["id"], 7)

    def test_the_text_and_title_are_those_the_reviewer_read(self):
        rest = FakeRest([pull(8, body="Fixed", title="New")],
                        {8: [review()]})
        rest.edits = [
            {"editedAt": "2026-12-28T10:00:01Z", "diff": "Fixed"},
            {"editedAt": "2026-12-28T10:00:00Z", "diff": "Read"},
            {"editedAt": "2026-12-28T09:00:00Z", "diff": "First"}]
        rest.events = [
            {"createdAt": "2026-12-28T10:00:00Z", "title": "Oldest"},
            {"createdAt": "2026-12-28T10:00:01Z", "title": "Read too"},
            {"createdAt": "2026-12-28T11:00:00Z", "title": "Between"}]
        self.assertEqual(self.pick(rest)[1]["about"], "# Read too\n\nRead\n")
        # The text of that time is deleted, or not among those listed.
        rest.edits[1]["diff"] = None
        self.assertIsNone(self.pick(rest)[0])
        rest.edits = rest.edits[:1]
        self.assertIsNone(self.pick(rest)[0])
        rest.edits, rest.events = [], []
        self.assertEqual(self.pick(rest)[1]["about"], "# New\n\nFixed\n")

    def test_one_reviewed_on_another_base_is_left_out(self):
        rest = FakeRest([pull(8)], {8: [review()]})
        moved = {"createdAt": "2026-12-28T10:00:01Z", "base": "parent"}
        rest.events = [moved]
        self.assertIsNone(self.pick(rest)[0])
        self.assertIsNone(self.pick(rest, 8)[0])
        moved["createdAt"] = "2026-12-28T10:00:00Z"
        self.assertEqual(self.pick(rest)[0], 8)
        rest = FakeRest([pull(8, base={"ref": "parent"})], {8: [review()]})
        self.assertIsNone(self.pick(rest)[0])

    def test_a_history_github_does_not_give_ends_the_run(self):
        rest = FakeRest([pull(8)], {8: [review()]})
        rest.history = lambda number: {"errors": ["x"], "data": None}
        with self.assertRaisesRegex(ValueError, "history of #8"):
            self.pick(rest)

    def test_the_text_leaves_out_what_the_review_said(self):
        body = ("What\r\n\r\n## Review\r\n\r\n- 1.1: the leak\r\n\r\n"
                "### Round 2\r\n- x\r\n\r\n## Checks\r\n\r\nAll pass.")
        self.assertEqual(compare.described(pull(8, body=body)),
                         "# A title\n\nWhat\n\n## Checks\n\nAll pass.\n")
        self.assertEqual(compare.described(pull(8, body="A\n\n## Review")),
                         "# A title\n\nA\n")
        for body in (None, "## Reviewers\n\nstay"):
            self.assertIn(body or "# A title",
                          compare.described(pull(8, body=body)))

    def test_a_base_without_the_review_rules_is_left_out(self):
        rest = FakeRest([pull(8)], {8: [review()]}, files=["README.md"])
        self.assertIsNone(self.pick(rest)[0])

    def test_it_waits_for_claude_and_stops_at_the_target(self):
        rest = FakeRest([pull(8)], {8: [review()]})
        self.assertEqual(self.pick(rest, waits=lambda: "a limit"),
                         (None, None, "a limit"))
        # The owner's own start does not wait.
        self.assertEqual(self.pick(rest, 8, lambda: "a limit")[0], 8)
        # One compared twice is one.
        for number in (100, *range(100, 99 + compare.TARGET)):
            rest.mark(kind="result", pr=number, counts={}, costs={})
        self.assertEqual(self.pick(rest)[0], 8)
        rest.mark(kind="result", pr=200, counts={}, costs={})
        self.assertIsNone(self.pick(rest)[0])

    def test_a_mark_of_anyone_else_counts_for_nothing(self):
        rest = FakeRest([pull(8)], {8: [review()]})
        rest.mark(kind="result", pr=8, counts={}, costs={})
        rest.notes[0]["user"]["login"] = "someone"
        self.assertEqual(self.pick(rest)[0], 8)


class OutputsTest(unittest.TestCase):
    """What the jobs hand to the agents."""

    def outputs(self, call):
        """What `call` writes for the job's later steps."""
        values = {}
        with unittest.mock.patch.object(
                coordinator, "write_output", values.__setitem__), \
                unittest.mock.patch.object(coordinator, "write_summary"), \
                contextlib.redirect_stdout(io.StringIO()):
            call()
        return values

    def choose(self, rest, only=None, waits=None):
        with unittest.mock.patch.object(compare, "quota",
                                        return_value=waits):
            return self.outputs(
                lambda: compare.choose(rest, rest, only, NOW))

    def test_the_reviewer_gets_the_reviewed_commit_and_its_text(self):
        rest = FakeRest([pull(8, body="Fixed")], {8: [review()]})
        rest.edits = [{"editedAt": "2026-12-28T10:00:01Z", "diff": "Fixed"},
                      {"editedAt": "2026-12-28T09:00:00Z", "diff": "Read"}]
        values = self.choose(rest)
        self.assertEqual(
            {name: values[name] for name in ("pr", "head", "base", "about")},
            {"pr": "8", "head": HEAD, "base": MAIN,
             "about": "# A title\n\nRead\n"})
        self.assertIn(values["about"], values["brief"])
        self.assertNotIn("$about", values["brief"])
        self.assertNotIn("Fixed", values["brief"])
        self.assertEqual(json.loads(values["schema"]), compare.second_review.SCHEMA)
        self.assertEqual(values["model"], coordinator.models.live())

    def test_nothing_is_chosen_while_claude_waits(self):
        rest = FakeRest([pull(8)], {8: [review()]})
        values = self.choose(rest, waits="a limit")
        self.assertEqual([values[name] for name in (
            "pr", "head", "base", "brief", "about")], [""] * 5)
        self.assertEqual(self.choose(rest, 8, "a limit")["pr"], "8")

    def test_the_wait_is_the_loops_own(self):
        log = [{"time": NOW.isoformat(), "outcome": "usage-limit",
                "mode": "live", "ref": "main",
                "usage_reset": int(NOW.timestamp()) + 60}]
        with unittest.mock.patch.object(compare, "run_log",
                                        return_value=log):
            self.assertIn("a usage limit", compare.quota(FakeRest(), NOW))
            self.assertIsNone(compare.quota(
                FakeRest(), NOW + datetime.timedelta(minutes=2)))

    def test_the_proving_agent_is_not_told_who_raised_a_point(self):
        rest = FakeRest([pull(8)], {8: [review()]}, [
            inline("**must-fix**\n\nIt breaks.")])
        with tempfile.TemporaryDirectory() as folder:
            second = os.path.join(folder, "report.json")

            def pooled(points, finished=True):
                with open(second, "w") as file:
                    json.dump({"finished": finished, "points": points}, file)
                return self.outputs(lambda: compare.pool_points(
                    rest, 8, HEAD, second, folder, "# The text"))
            values = pooled([point("Mine"), point("Meh", "nit")])
            points = compare.read(folder, "points", "points.json")
            sources = compare.read(folder, "sources", "sources.json")
            self.assertEqual(
                {point["text"]: sources[point["id"]] for point in points},
                {"It breaks.": AGENT, "The first line and its second.":
                 AGENT, "A nit.": AGENT + compare.NIT, "Mine": SECOND,
                 "Meh": SECOND + compare.NIT})
            self.assertEqual({point["text"] for point in points
                              if point.get("nit")}, {"A nit.", "Meh"})
            self.assertEqual(values["count"], "5")
            self.assertEqual(values["brief"], compare.fill(
                compare.PROOF_BRIEF, points=json.dumps(points, indent=1),
                about="# The text"))
            for source in (AGENT, SECOND, "sources"):
                self.assertNotIn(source, values["brief"])
            self.assertEqual(json.loads(values["schema"]),
                             compare.PROOF_SCHEMA)
            self.assertEqual(
                compare.read(folder, "about", "about.json"), "# The text")
            with self.assertRaisesRegex(ValueError, "did not finish"):
                pooled([], finished=False)
            rest.comments, rest.reviews = [], {8: [review(LGTM)]}
            self.assertEqual(pooled([])["count"], "0")
            # Nits alone start no proof (review-compare.yml's `proof`).
            rest.comments = [inline("**nit**\n\nMeh.")]
            self.assertEqual(pooled([point("Meh", "nit")])["count"], "0")
            self.assertEqual(
                [compare.read(folder, name, f"{name}.json")
                 for name in ("points", "sources")], [[], {}])
            self.assertEqual(pooled([point("Mine")])["count"], "2")


class IsolateTest(unittest.TestCase):
    def git(self, folder, *arguments):
        return subprocess.run(
            ["git", "-C", folder, "-c", "user.name=x", "-c",
             "user.email=x@example.com", *arguments], check=True,
            capture_output=True, text=True).stdout.strip()

    def test_no_later_commit_is_left(self):
        with tempfile.TemporaryDirectory() as folder:
            source, tree = (os.path.join(folder, n) for n in ("a", "b"))
            os.mkdir(source)
            self.git(source, "init", "-q", "-b", "main")

            def commit(text):
                with open(os.path.join(source, "file"), "a") as file:
                    file.write(text + "\n")
                self.git(source, "add", "file")
                self.git(source, "commit", "-q", "-m", text)
                return self.git(source, "rev-parse", "HEAD")
            base = commit("base")
            self.git(source, "checkout", "-q", "-b", "change")
            head = commit("change")
            later = [commit("the fix")]
            self.git(source, "tag", "-a", "-m", "x", "v1")
            self.git(source, "checkout", "-q", "main")
            later.append(commit("merged"))
            self.git(folder, "clone", "-q", source, tree)
            self.git(tree, "fetch", "-q", "origin", "change")
            self.git(tree, "checkout", "-q", "--detach", head)
            compare.isolate(tree, base)
            for sha in later:
                self.assertNotEqual(subprocess.run(
                    ["git", "-C", tree, "cat-file", "-e", sha],
                    capture_output=True, check=False).returncode, 0)
            self.assertEqual(self.git(tree, "rev-parse", "HEAD"), head)
            self.assertEqual(
                self.git(tree, "diff", "origin/main...HEAD", "--stat"),
                self.git(source, "diff", "--stat", base, head))
            self.assertEqual(
                self.git(tree, "symbolic-ref", "refs/remotes/origin/HEAD"),
                "refs/remotes/origin/main")
            # A pack that git may not clean up would still hold them.
            self.git(tree, "fetch", "-q", "--keep", source, "main")
            packs = os.path.join(tree, ".git", "objects", "pack")
            for name in os.listdir(packs):
                if name.endswith(".pack"):
                    open(os.path.join(packs, name[:-4] + "keep"),
                         "w").close()
            with self.assertRaisesRegex(ValueError, "1 later commits"):
                compare.isolate(tree, base)


class PointsTest(unittest.TestCase):
    def test_the_agents_points_are_its_inline_ones_and_its_bodys(self):
        rest = FakeRest(comments=[
            inline("**must-fix**\n\nIt breaks."), inline("**nit**\n\nMeh."),
            inline("**must-fix**\n\nLater.", review_id=8),
            inline("**must-fix**\n\nFake.", login="someone")])
        entry = review()
        self.assertEqual(compare.agent_points(rest, 8, entry), [
            {"severity": "must-fix", "path": "a.py", "line": 12,
             "text": "It breaks."},
            {"severity": "nit", "path": "a.py", "line": 12, "text": "Meh."},
            {"severity": "should-fix", "path": "", "line": None,
             "text": "The first line and its second."},
            {"severity": "nit", "path": "", "line": None,
             "text": "A nit."}])

    def test_a_point_ends_where_its_section_does(self):
        for body, texts in (
                ("**must-fix**\n1. a\n2. b\n\n### Should-fix\n- c",
                 ["a", "b", "c"]),
                ("**Should-fix**\n\n- a\n\n  more\n\nWhat I checked:\n\n"
                 "- gate\n- tests", ["a more"]),
                ("**Should-fix**\n- a\n\n**What I checked**\n\n- b:\n"
                 "  - no branch check", ["a"]),
                ("**Should-fix**\n- a\n**Checked**\n  not a", ["a"]),
                ("- **nit** x\n  more\n- **must-fix** a", ["x more", "a"]),
                ("No list.", [])):
            self.assertEqual([p["text"] for p in compare.listed_points(body)],
                             texts, body)
            counts = compare.review_body.body_points(body)
            self.assertEqual(sum(counts.values()), len(texts), body)

    def test_a_points_place_does_not_tell_who_raised_it(self):
        points = compare.listed_points(
            "- **must-fix** server/a.cpp:12 It leaks.\n"
            "- **should-fix** `b.py:3`: it\n- **must-fix** at 12:30 it")
        self.assertEqual([(p["path"], p["line"], p["text"]) for p in points], [
            ("server/a.cpp", 12, "It leaks."), ("b.py", 3, "it"),
            ("", None, "at 12:30 it")])

    def test_the_pool_names_no_source(self):
        first = [point(f"a{n}") for n in range(6)]
        second = [point(f"b{n}") for n in range(6)] + [point("n", "nit")]
        points, sources = compare.pool(first, second, HEAD)
        self.assertEqual(len(points), 13)
        [nit] = [p for p in points if p.pop("nit", False)]
        self.assertEqual((nit["text"], sources[nit["id"]]),
                         ("n", SECOND + compare.NIT))
        self.assertEqual({tuple(p) for p in points},
                         {("id", "path", "line", "text")})
        points.remove(nit)
        for entry in points:
            self.assertEqual(sources[entry["id"]],
                             AGENT if entry["text"][0] == "a" else SECOND)
        order = "".join(p["text"][0] for p in points)
        self.assertNotIn(order, ("a" * 6 + "b" * 6, "b" * 6 + "a" * 6))
        self.assertEqual(compare.pool(first, second, HEAD)[1], sources)


class TreeTest(unittest.TestCase):
    """With the files of a reviewed commit."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tree = os.path.join(folder.name, "tree")
        os.mkdir(self.tree)
        with open(os.path.join(self.tree, "a.md"), "w") as file:
            file.write("\n".join(f"line {n} says" for n in range(1, 30)))
        with open(os.path.join(folder.name, "outside"), "w") as file:
            file.write("line 1 says")


class ProofTest(TreeTest):
    def quote(self, line, text=None, path="a.md"):
        return {"path": path, "line": line,
                "text": f"line {line} says" if text is None else text}

    def evident(self, **fields):
        return compare.evident(answer("P1", **fields), self.tree,
                               "# Title\n\nIt never fails.\n", CALLS)

    def test_a_command_counts_when_it_ran_and_printed_that(self):
        self.assertTrue(self.evident())
        self.assertTrue(self.evident(output="…\none line"))
        for fields in ({"output": " "}, {"output": "fine"}, {"output": "it"},
                       {"output": "it was wrong"}, {"command": "run"
                                                    " something"},
                       {"command": " "}):
            self.assertFalse(self.evident(**fields), fields)
        # The other command printed it.
        self.assertFalse(self.evident(command="run that"))

    def test_two_different_lines_count_when_the_files_hold_them(self):
        def two(*quotes):
            return self.evident(command="", output="", quotes=quotes)
        self.assertTrue(two(self.quote(2), self.quote(20)))
        self.assertTrue(two(self.quote(2), self.quote(20, "line  23 says")))
        self.assertTrue(two(self.quote(2), self.quote(
            3, "It never fails.", "pull-request.md")))
        for wrong in (self.quote(20, "line 24 says"), self.quote(2),
                      self.quote(3, "line 2 says"), self.quote(20, ""),
                      self.quote(1, path="../outside"),
                      self.quote(1, path="none.md"),
                      self.quote(3, "It fails.", "pull-request.md")):
            self.assertFalse(two(self.quote(2), wrong), wrong)

    def judge(self, sources, answers):
        return compare.judge(sources, answers, self.tree, "", CALLS)

    def test_a_problem_both_found_counts_once_for_each(self):
        sources = {"P1": AGENT, "P2": SECOND, "P3": SECOND, "P4": AGENT,
                   "P5": SECOND}
        judged = self.judge(sources, [
            answer("P1", "unproven"), answer("P2", same_as="P1"),
            answer("P3"), answer("P4", "refuted"),
            answer("P5", "refuted", same_as="P3"),
            answer("P9")])
        self.assertEqual(judged["P1"], ("P1", "proven"))
        self.assertEqual(compare.tally(sources, judged), {
            AGENT: {"raised": 2, "proven": 1, "alone": 0, "wrong": 1},
            SECOND: {"raised": 2, "proven": 2, "alone": 1, "wrong": 0}})

    def test_a_nit_of_the_other_is_no_problem_that_only_one_found(self):
        sources = {"P1": AGENT, "P2": SECOND + compare.NIT, "P3": AGENT,
                   "P4": AGENT + compare.NIT}
        judged = self.judge(sources, [
            answer("P1"), answer("P2", "unproven", same_as="P1"),
            answer("P3"), answer("P4", "unproven")])
        self.assertEqual(compare.tally(sources, judged), {
            AGENT: {"raised": 2, "proven": 2, "alone": 1, "wrong": 0},
            SECOND: {"raised": 0, "proven": 0, "alone": 0, "wrong": 0}})

    def test_a_wrong_point_is_not_one_that_nobody_could_check(self):
        sources = {f"P{n}": AGENT for n in range(1, 5)} | {"P5": SECOND}
        judged = self.judge(sources, [
            answer("P1", "refuted"),
            answer("P2", "refuted", output="it is not there"),
            answer("P3", "unproven"),
            answer("P4", output="it is not there"),
            answer("P5", "unproven", same_as="P1")])
        self.assertEqual([judged[name][1] for name in sources], [
            "refuted", "unproven", "unproven", "unproven", "refuted"])
        counts = compare.tally(sources, judged)
        self.assertEqual(counts, {
            AGENT: {"raised": 4, "proven": 0, "alone": 0, "wrong": 1},
            SECOND: {"raised": 1, "proven": 0, "alone": 0, "wrong": 1}})
        self.assertIn(f"| {AGENT} | 0 | 0 | 1 | 3 | — |", compare.totals(
            [{"counts": counts, "costs": {}}]))

    def test_points_that_name_each_other_are_one_problem(self):
        sources = {"P2": AGENT, "P10": SECOND, "P3": AGENT, "P4": SECOND}
        judged = self.judge(sources, [
            answer("P2", "unproven", same_as="P10"),
            answer("P10", same_as="P2"),
            answer("P3", same_as="P3"), answer("P4", same_as="P7")])
        self.assertEqual(judged, {
            "P2": ("P2", "proven"), "P10": ("P2", "proven"),
            "P3": ("P3", "proven"), "P4": ("P4", "proven")})
        self.assertEqual(compare.tally(sources, judged), {
            side: {"raised": 2, "proven": 2, "alone": 1, "wrong": 0}
            for side in (AGENT, SECOND)})


BOTH = [answer("P1"), answer("P2")]


class RecordTest(TreeTest):
    def record(self, rest, answers, points=("x",), second=None, proof=None,
               others=("y",), path="a.py"):
        folder = os.path.join(os.path.dirname(self.tree), "results")
        pooled, sources = compare.pool(
            [point(text, path=path) for text in points],
            [point(text) for text in others], HEAD)
        for name, value in (
                ("pool/points/points", pooled), ("pool/sources/sources",
                                                 sources),
                ("pool/about/about", "# A title"),
                ("proof/report", {"finished": answers is not None,
                                  "answers": answers or []}),
                ("second/claude-execution-output",
                 second or [{"type": "result", "is_error": False,
                             "total_cost_usd": 2.5}]),
                ("proof/claude-execution-output", proof or [
                    {"type": "assistant", "message": {"content": [
                        {"type": "tool_use", "id": "1", "name": "Bash",
                         "input": {"command": "run it"}}]}},
                    {"type": "user", "message": {"content": [
                        {"type": "tool_result", "tool_use_id": "1",
                         "content": "it is wrong"}]}},
                    {"type": "result", "is_error": False}])):
            path = os.path.join(folder, f"{name}.json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as file:
                json.dump(value, file)
        with unittest.mock.patch.object(
                compare, "run_log", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            compare.record(rest, rest, unittest.mock.Mock(
                pr=8, head=HEAD, pool=os.path.join(folder, "pool"),
                answers=os.path.join(folder, "proof", "report.json"),
                tree=self.tree, transcripts=folder), "https://run", NOW)
        return compare.marks(rest.notes)

    def test_a_result_goes_to_the_issue_and_its_table(self):
        rest = FakeRest()
        mark, = self.record(rest, BOTH)
        self.assertEqual(mark["counts"], {
            side: {"raised": 1, "proven": 1, "alone": 1, "wrong": 0}
            for side in (AGENT, SECOND)})
        self.assertEqual(mark["costs"], {AGENT: None, SECOND: 2.5})
        self.assertEqual(rest.issue["title"], compare.TITLE)
        self.assertIn(f"1 of {compare.TARGET} pull requests",
                      rest.issue["body"])
        self.assertIn("| /code-review | 1 | 1 | 0 | 0 | $2.50 |",
                      rest.issue["body"])
        # Not `#8`, which would put a link into the pull request.
        self.assertNotIn("#8", rest.notes[0]["body"])

    def test_an_unfinished_run_is_a_try_but_a_usage_limit_is_none(self):
        rest = FakeRest()
        self.assertEqual(self.record(rest, None)[0]["kind"], "failed")
        reset = int(NOW.timestamp()) + 3600
        soon = int((NOW + model_quota.FALLBACK).timestamp())
        for info, until in (({"resetsAt": reset}, reset), ({}, soon),
                            ({"resetsAt": 5}, soon)):
            limit = [{"type": "rate_limit_event",
                      "rate_limit_info": {"status": "rejected", **info}},
                     {"type": "result", "is_error": True}]
            for stopped in ("second", "proof"):
                rest = FakeRest()
                self.assertEqual(self.record(rest, None, **{stopped: limit}),
                                 [{"kind": "limit", "pr": 8, "head": HEAD,
                                   "until": until}])
                self.assertNotIn("#8", rest.notes[0]["body"])
        self.assertIn("2026-12-28 21:30 (Asia/Tokyo)", rest.notes[0]["body"])

    def test_a_report_that_skips_a_point_is_unfinished(self):
        for answers in ([answer("P1")], []):
            mark, = self.record(FakeRest(), answers)
            self.assertEqual(mark["kind"], "failed")

    def test_two_reviews_without_points_are_a_result(self):
        # No agent ran to prove any, so there is no report.
        mark, = self.record(FakeRest(), None, points=(), others=())
        self.assertEqual(mark["kind"], "result")
        self.assertEqual(mark["counts"][AGENT]["raised"], 0)

    def test_the_review_agents_cost_is_its_first_reviews(self):
        rows = [{"action": "review", "agent": "auto-review", "pr": 8,
                 "head": HEAD, "outcome": "success", "run": 5, "slot": 2},
                {"action": "review", "agent": "auto-review", "pr": 8,
                 "head": "d" * 40, "outcome": "success", "run": 6}]
        wrong = [{**rows[0], "run": 1, **fields} for fields in (
            {"action": "fix"}, {"agent": None}, {"pr": 9},
            {"head": "e" * 40}, {"outcome": "failed"})]
        asked = []

        def transcript(rest, run, slot):
            asked.append((run, slot))
            return [{"total_cost_usd": 1.811}]
        with unittest.mock.patch.object(coordinator, "transcript",
                                        transcript):
            found = compare.agent_transcript(None, wrong + rows, 8, HEAD)
            self.assertEqual(compare.cost(found), 1.81)
            compare.agent_transcript(None, rows, 8, "d" * 40)
            self.assertIsNone(compare.agent_transcript(None, wrong, 8, HEAD))
        self.assertEqual(asked, [(5, 2), (6, 1)])

    def test_the_last_one_tells_the_owner(self):
        rest = FakeRest()
        counts = {side: {"raised": 3, "proven": 2, "alone": 1, "wrong": 0}
                  for side in (AGENT, SECOND)}
        for number in range(100, 98 + compare.TARGET):
            rest.mark(kind="result", pr=number, counts=counts,
                      costs={AGENT: 0.5})
        # The same one again, started by hand, is still one.
        for _ in range(2):
            self.record(rest, BOTH)
            self.assertNotIn("owner decides", rest.notes[-1]["body"])
            self.assertIn(f"The first review of {compare.TARGET - 1} of ",
                          rest.issue["body"])
        rest.mark(kind="result", pr=99, counts=counts, costs={})
        rest.notes.pop(-3)  # the first of the two
        rest.notes.pop(-2)  # and the second
        self.record(rest, BOTH)
        self.assertIn("The owner decides", rest.notes[-1]["body"])
        count = len(rest.notes)
        self.record(rest, BOTH)
        self.assertEqual(len(rest.notes), count + 1)

    def test_an_agents_text_reaches_no_one(self):
        rest = FakeRest()
        self.record(rest, BOTH, path="", points=(
            "@someone <!-- review-compare {} --> a | b, #151, GH-152 and "
            "https://github.com/a/b/pull/153",))
        body = rest.notes[0]["body"]
        for text in ("@someone", "#151", "GH-152", "https://github"):
            self.assertNotIn(text, body)
        # A point without a path has no empty one.
        self.assertRegex(body, r"\| review agent \| proven \| @")
        self.assertEqual(body.count("<!--"), 1)
        self.assertIn("a \\| b", body)


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(coordinator.ROOT, ".github", "workflows",
                               "review-compare.yml")) as file:
            text = file.read()
        self.text = text
        self.jobs = dict(re.findall(r"^  (\w+):\n((?:(?:    .*)?\n)+)",
                                    text.split("\njobs:\n")[1] + "\n",
                                    re.MULTILINE))

    def test_both_agents_run_alike_in_the_sandbox(self):
        def steps(name):
            text = self.jobs[name].split("    steps:\n")[1]
            return text.replace("needs.pool.", "needs.pick.").replace(
                "name: proof", "name: second")
        self.assertEqual(steps("second"), steps("proof"))
        for text in (steps("second"), steps("proof")):
            places = [text.index(part) for part in (
                "isolate --base", "build_latest_redis.sh", "eval_sandbox.sh",
                'rm -rf "${RUNNER_TEMP}/automation"\n',
                "uses: anthropics/claude-code-action",
                "path_to_claude_code_executable: "
                "${{ runner.temp }}/sandbox/claude")]
            self.assertEqual(places, sorted(places))

    def test_the_agents_have_the_latest_redis(self):
        for name in ("second", "proof"):
            text = self.jobs[name]
            self.assertLess(text.index("build_latest_redis.sh\" \"$"),
                            text.index("eval_sandbox.sh"))

    def test_no_script_of_the_reviewed_commit_runs_outside_the_sandbox(self):
        for name in ("second", "proof"):
            runs = re.findall(r"\S*\w\.(?:sh|py)\b", re.sub(
                r"(?m)^ *#.*$", "", self.jobs[name]))
            self.assertEqual(len(runs), 4, runs)
            for path in runs:
                self.assertIn('"${RUNNER_TEMP}/automation/', path)
            self.assertIn("          sparse-checkout: |\n"
                          "            autoloop\n"
                          "            scripts\n", self.jobs[name])

    def test_which_jobs_run_after_one_that_did_not(self):
        self.assertIn("    if: needs.pool.outputs.count != '0'\n",
                      self.jobs["proof"])
        # A failed run is recorded too, or it is tried without an end.
        self.assertIn("    if: always() && needs.pick.outputs.pr != ''\n",
                      self.jobs["record"])

    def test_only_the_owner_changes_what_compares(self):
        names = [".github/workflows/review-compare.yml", "REVIEW.md",
                 "autoloop/engine/eval_compare.py"]
        self.assertEqual(coordinator.protected_paths(names), [
            names[0], "REVIEW.md", "autoloop/"])
        self.assertEqual(improve_step.forbidden(
            [{"filename": name, "status": "modified"} for name in names]),
            [".github/", "REVIEW.md", names[2]])

    def test_no_agent_can_write_or_learns_the_sources(self):
        for name in ("second", "proof"):
            self.assertIn("    permissions:\n      contents: read\n    steps:",
                          self.jobs[name])
            self.assertNotIn("download-artifact", self.jobs[name])
        self.assertEqual(re.findall(r"\w+: write", self.text),
                         ["issues: write"])

    def test_it_is_off_until_the_owner_turns_it_on(self):
        self.assertIn("vars.REVIEW_COMPARE == 'on' || "
                      "github.event_name == 'workflow_dispatch'",
                      self.jobs["pick"])
        for name in ("second", "pool", "proof", "record"):
            self.assertRegex(self.jobs[name], r"needs: .*pick")


if __name__ == "__main__":
    unittest.main()

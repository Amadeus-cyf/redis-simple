#!/usr/bin/env python3
"""Tests of review_compare.py and its workflow. No network.

Run: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import coordinator  # noqa: E402
import review_compare as compare  # noqa: E402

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


def answer(name, verdict="proven", same_as=None, command="run it",
           output="wrong", quotes=()):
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

    def send(self, method, path, fields):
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
        chosen, found, why = compare.pick(rest, NOW, only, waits)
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
        rest.mark(kind="failed", pr=8)
        self.assertEqual(self.pick(rest)[0], 9)

    def test_only_a_recent_first_review_by_the_review_agent_counts(self):
        for entry in (review(login="someone"),
                      review(BODY.replace("round 1", "round 2")),
                      review(when="2026-12-21T10:00:00Z")):
            self.assertIsNone(self.pick(FakeRest([pull(8)], {8: [entry]}))[0])
        fork = pull(8, head={"sha": HEAD, "repo": {"full_name": "x/y"}})
        self.assertIsNone(self.pick(FakeRest([fork], {8: [review()]}))[0])

    def test_a_base_without_the_review_rules_is_left_out(self):
        rest = FakeRest([pull(8)], {8: [review()]}, files=["README.md"])
        self.assertIsNone(self.pick(rest)[0])

    def test_it_waits_for_claude_and_stops_at_the_target(self):
        rest = FakeRest([pull(8)], {8: [review()]})
        self.assertEqual(self.pick(rest, waits=lambda: "a limit"),
                         (None, None, "a limit"))
        # The owner's own start does not wait.
        self.assertEqual(self.pick(rest, 8, lambda: "a limit")[0], 8)
        for number in range(100, 100 + compare.TARGET):
            rest.mark(kind="result", pr=number, counts={}, costs={})
        self.assertIsNone(self.pick(rest)[0])

    def test_a_mark_of_anyone_else_counts_for_nothing(self):
        rest = FakeRest([pull(8)], {8: [review()]})
        rest.mark(kind="result", pr=8, counts={}, costs={})
        rest.notes[0]["user"]["login"] = "someone"
        self.assertEqual(self.pick(rest)[0], 8)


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
            {"severity": "should-fix", "path": "", "line": None,
             "text": "The first line\nand its second."}])

    def test_as_many_as_the_loop_counts(self):
        for body in (BODY, "**must-fix**\n1. a\n2. b\n\n### Should-fix\n- c",
                     "- **should-fix**, in the body: d\n- e", "No list."):
            counts = compare.review_body.body_points(body)
            found = [p["severity"] for p in compare.listed_points(body)]
            self.assertEqual([found.count(s) for s in compare.SERIOUS],
                             [counts[s] for s in compare.SERIOUS], body)

    def test_the_pool_names_no_source(self):
        first = [point(f"a{n}") for n in range(6)]
        second = [point(f"b{n}") for n in range(6)] + [point("n", "nit")]
        points, sources = compare.pool(first, second, HEAD)
        self.assertEqual(len(points), 12)
        self.assertEqual({tuple(p) for p in points},
                         {("id", "path", "line", "text")})
        for entry in points:
            self.assertEqual(sources[entry["id"]],
                             AGENT if entry["text"][0] == "a" else SECOND)
        order = "".join(p["text"][0] for p in points)
        self.assertNotIn(order, ("a" * 6 + "b" * 6, "b" * 6 + "a" * 6))
        self.assertEqual(compare.pool(first, second, HEAD), (points, sources))


class ProofTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tree = os.path.join(folder.name, "tree")
        os.mkdir(self.tree)
        with open(os.path.join(self.tree, "a.md"), "w") as file:
            file.write("\n".join(f"line {n} says" for n in range(1, 30)))
        with open(os.path.join(folder.name, "outside"), "w") as file:
            file.write("line 1 says")

    def quote(self, line, text=None, path="a.md"):
        return {"path": path, "line": line,
                "text": f"line {line} says" if text is None else text}

    def test_a_point_needs_a_command_or_two_real_quotes(self):
        def shown(**fields):
            return compare.shown(answer("P1", **fields), self.tree)
        self.assertTrue(shown())
        self.assertFalse(shown(output=" "))
        self.assertFalse(shown(verdict="unproven"))
        self.assertFalse(shown(verdict="refuted"))
        two = [self.quote(2), self.quote(20)]
        self.assertTrue(shown(command="", quotes=two))
        self.assertTrue(shown(command="", quotes=[
            self.quote(2), self.quote(20, "line  23 says")]))
        for wrong in (self.quote(20, "line 24 says"), self.quote(2),
                      self.quote(20, ""), self.quote(1, path="../outside"),
                      self.quote(1, path="none.md")):
            self.assertFalse(shown(command="", quotes=[two[0], wrong]), wrong)

    def test_a_problem_both_found_counts_once_for_each(self):
        sources = {"P1": AGENT, "P2": SECOND, "P3": SECOND, "P4": AGENT,
                   "P5": SECOND}
        judged = compare.judge(sources, [
            answer("P1", "unproven"), answer("P2", same_as="P1"),
            answer("P3"), answer("P4", "refuted"),
            answer("P5", "unproven", same_as="P3"),
            answer("P9")], self.tree)
        self.assertEqual(judged["P1"], ("P1", True))
        self.assertEqual(compare.tally(sources, judged), {
            AGENT: {"raised": 2, "proven": 1, "alone": 0},
            SECOND: {"raised": 2, "proven": 2, "alone": 1}})

    def test_answers_in_a_circle_or_none_end(self):
        sources = {"P1": AGENT, "P2": SECOND, "P3": AGENT}
        judged = compare.judge(sources, [
            answer("P1", same_as="P2"), answer("P2", same_as="P1")],
            self.tree)
        self.assertTrue(judged["P1"][1] and judged["P2"][1])
        self.assertEqual(judged["P3"], ("P3", False))


class RecordTest(ProofTest):
    def record(self, rest, answers, points=("x",), second=None, proof=None):
        folder = os.path.join(os.path.dirname(self.tree), "results")
        pooled, sources = compare.pool(
            [point(text) for text in points], [point("y")], HEAD)
        for name, value in (
                ("pool/points/points", pooled), ("pool/sources/sources",
                                                 sources),
                ("proof/report", {"finished": answers is not None,
                                  "answers": answers or []}),
                ("second/claude-execution-output",
                 second or [{"type": "result", "is_error": False,
                             "total_cost_usd": 2.5}]),
                ("proof/claude-execution-output", proof or [])):
            path = os.path.join(folder, f"{name}.json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as file:
                json.dump(value, file)
        with unittest.mock.patch.object(
                compare, "run_log", return_value=[]):
            compare.record(rest, rest, unittest.mock.Mock(
                pr=8, head=HEAD, pool=os.path.join(folder, "pool"),
                answers=os.path.join(folder, "proof", "report.json"),
                tree=self.tree, transcripts=folder), "https://run")
        return compare.marks(rest.notes)

    def test_a_result_goes_to_the_issue_and_its_table(self):
        rest = FakeRest()
        mark, = self.record(rest, [answer("P1"), answer("P2")])
        self.assertEqual(mark["counts"], {
            side: {"raised": 1, "proven": 1, "alone": 1}
            for side in (AGENT, SECOND)})
        self.assertEqual(mark["costs"], {AGENT: None, SECOND: 2.5})
        self.assertEqual(rest.issue["title"], compare.TITLE)
        self.assertIn(f"1 of {compare.TARGET} pull requests",
                      rest.issue["body"])
        self.assertIn("| /code-review | 1 | 1 | 0 | $2.50 |",
                      rest.issue["body"])
        # Not `#8`, which would put a link into the pull request.
        self.assertNotIn("#8", rest.notes[0]["body"])

    def test_an_unfinished_run_is_a_try_but_a_usage_limit_is_none(self):
        rest = FakeRest()
        self.assertEqual(self.record(rest, None)[0]["kind"], "failed")
        limit = [{"type": "rate_limit_event",
                  "rate_limit_info": {"status": "rejected"}},
                 {"type": "result", "is_error": True}]
        rest = FakeRest()
        self.assertEqual(self.record(rest, None, second=limit), [])
        self.assertEqual(self.record(rest, None, proof=limit), [])
        self.assertIsNone(rest.issue)

    def test_the_last_one_tells_the_owner(self):
        rest = FakeRest()
        counts = {side: {"raised": 3, "proven": 2, "alone": 1}
                  for side in (AGENT, SECOND)}
        for number in range(100, 98 + compare.TARGET):
            rest.mark(kind="result", pr=number, counts=counts,
                      costs={AGENT: 0.5})
        self.record(rest, [answer("P1")])
        self.assertNotIn("owner decides", rest.notes[-1]["body"])
        self.record(rest, [answer("P1")])
        self.assertIn("The owner decides", rest.notes[-1]["body"])

    def test_an_agents_text_reaches_no_one(self):
        rest = FakeRest()
        self.record(rest, [answer("P1")],
                    points=("@someone <!-- review-compare {} --> a | b",))
        body = rest.notes[0]["body"]
        self.assertNotIn("@someone", body)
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
                "isolate --base", "eval_sandbox.sh",
                "uses: anthropics/claude-code-action",
                "path_to_claude_code_executable: "
                "${{ runner.temp }}/sandbox/claude")]
            self.assertEqual(places, sorted(places))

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

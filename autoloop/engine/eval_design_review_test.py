"""Tests for eval_design_review.py: the evaluation of the design review
agent."""

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eval_design_review as review
from eval_verdicts_test import ROOT, Folder

FLAWED = {"title": "T", "body": "B", "about": "A", "path": "docs/x.md",
          "base": "a" * 40, "flaws": [
              {"name": "race", "severity": "must-fix", "about": "Two threads",
               "same": "A data race", "other": "Too slow"},
              {"name": "size", "severity": "should-fix", "about": "Too large",
               "same": "Split it", "other": "Wrong order"}]}
SOUND = dict(FLAWED, flaws=[])


def point(severity, text):
    return {"severity": severity, "line": 3, "summary": text}


class CasesTest(Folder):
    def test_they_hold_together(self):
        # CI has no history: verdict-eval.yml checks whose commits these are.
        there = lambda commit: subprocess.run(
            ["git", "cat-file", "-e", commit], cwd=ROOT, check=False,
            capture_output=True).returncode == 0
        with patch.object(review.common, "of_main", there), \
                patch.object(review.eval_designs, "corrections",
                             return_value=[]):
            self.assertEqual(review.problems(), [])

    def test_a_sound_design_that_main_corrected_is_named(self):
        asked = []
        with patch.object(review.common, "of_main", lambda _: True), \
                patch.object(review.eval_designs, "corrections",
                             lambda *of: asked.append(of) or ["c" * 40]):
            found = review.problems()
        task = review.designs()["pub-sub-merged"]
        # A flawed one stays: what was corrected later is one more flaw.
        self.assertEqual(asked, [(task["path"], task["document"])])
        self.assertEqual(len(found), 1)
        self.assertIn("pub-sub-merged: it is called sound, and main has "
                      "corrected it since (ccccccc)", found[0])

    def test_a_case_that_does_not_is_named(self):
        flaw = dict(FLAWED["flaws"][0], other=" ")
        with patch.object(review, "designs", lambda: {
                "x": dict(FLAWED, flaws=[flaw, flaw])}):
            found = "\n".join(review.problems())
        for text in ("commits are not main's", "'race' needs a name",
                     "two flaws have one name"):
            self.assertIn(text, found)
        task = review.designs()["pub-sub-planted"]
        task["flaws"][0]["plant"][0]["before"] = "nowhere"
        with self.assertRaisesRegex(ValueError, "not there once"):
            review.document("pub-sub-planted", task)

    def test_ci_fetches_the_version_that_a_real_design_was_taken_from(self):
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            review.main(["bases"])
        for task in review.designs().values():
            for commit in (task["base"], task.get("document"),
                           task.get("source", {}).get("head")):
                self.assertIn(commit or task["base"],
                              printed.getvalue().split())

    def test_the_planted_flaws_are_in_the_text(self):
        for name, task in review.designs().items():
            planted = [edit for flaw in task["flaws"]
                       for edit in flaw.get("plant", ())]
            text = review.document(name, task)
            for edit in planted:
                self.assertIn(edit["after"], text)
                self.assertNotIn(edit["before"], text)


class RunTest(Folder):
    def test_what_the_agent_gets_holds_no_answer(self):
        into = self.root / "in"
        found = self.output(review.plan, candidate="HEAD", into=str(into),
                            baseline=True, attempts=2, tasks=None)
        rows = json.loads(found["matrix"])
        self.assertEqual(len(rows), 4 * len(review.tasks()))
        self.assertEqual({row["label"] for row in rows},
                         {"candidate", "main"})
        self.assertNotIn("'", found["schema"] + found["matches"])
        said = "\n".join(path.read_text() for path in sorted(
            (into / "cases").rglob("*")) if path.is_file())
        names = "\n".join(map(str, (into / "cases").rglob("*")))
        for task in review.designs().values():
            for flaw in task["flaws"]:
                self.assertNotIn(flaw["name"], said + names)
                self.assertNotIn(flaw["about"], said)

    def test_a_design_is_the_last_commit(self):
        into = self.checkout()
        self.output(review.plan, candidate="HEAD",
                    into=str(self.root / "in"), baseline=False, attempts=1,
                    tasks=["pub-sub-first"])
        rules = self.root / "rules.md"
        rules.write_text("---\nname: x\n---\nTHE RULES\n")
        text = self.output(
            review.prepare, task="pub-sub-first",
            definition=str(rules), inputs=str(self.root / "in"),
            into=str(into))["text"]
        self.assertTrue(text.lstrip().startswith("THE RULES"))
        self.assertIn("docs/designs/pub-sub.md", text)
        self.assertNotRegex(text, r"[{}]")
        shown = subprocess.run(
            ["git", "show", "--stat", "--format=%s"], cwd=into, check=True,
            capture_output=True, text=True).stdout
        self.assertIn("Design: Pub/sub", shown)
        self.assertIn("1 file changed", shown)


class DesignTest(Folder):
    def setUp(self):
        super().setUp()
        change = patch.object(review, "designs", lambda: {
            "bad": FLAWED, "good": SOUND})
        change.start()
        self.addCleanup(change.stop)

    def answers(self, rows, **more):
        """A judge that knows the known points, and finds `more`: {flaw: the
        texts that name it}."""
        return {"answers": [
            {"review": number, "flaw": flaw, "points": [
                index for index, one in enumerate(row["points"], 1)
                if one.get("same") == flaw or one["text"] in
                more.get(flaw, ())]}
            for number, row in enumerate(rows, 1) for flaw in row["flaws"]]}

    def test_the_judge_learns_nothing_but_the_texts(self):
        self.put_run("main--bad--1", {
            "lgtm": False, "summary": "S",
            "points": [point("must-fix", "It hangs")]})
        self.put_run("main--good--1", {"lgtm": True, "summary": "S",
                                       "points": []})
        rows = review.reviews(self.runs())
        self.assertEqual([row["run"] for row in rows], [["main", "bad", 1]])
        self.assertEqual(sorted(one["text"] for one in rows[0]["points"]),
                         ["A data race", "It hangs", "Split it", "Too slow",
                          "Wrong order"])
        shown = [one["text"] for one in rows[0]["points"]]
        self.assertEqual(shown, sorted(shown, key=review.common.digest))
        text = review.question(rows)
        self.assertIn("It hangs", text)
        for word in ("main", "candidate", "same\"", "other\"", "must-fix",
                     "bad"):
            self.assertNotIn(word, text)

    def score(self, **more):
        rows = review.reviews(self.runs())
        return review.scorecard(self.runs(), review.named(
            rows, self.answers(rows, **more)))

    def test_what_a_review_was_worth(self):
        self.put_run("candidate--bad--1", {
            "lgtm": False, "summary": "S", "points": [
                point("must-fix", "It hangs"), point("nit", "Cut it"),
                point("must-fix", "Another <b> one")]})
        self.put_run("main--bad--1", {
            "lgtm": True, "summary": "S", "points": [
                point("should-fix", "It hangs")]})
        self.put_run("main--good--1", {"lgtm": False, "summary": "S",
                                       "points": [point("must-fix", "No!")]})
        self.put_run("candidate--good--1", {
            "lgtm": True, "summary": "S", "points": [point("nit", "Typo")]})
        said = self.score(race=["It hangs"], size=["Cut it"])
        for text in (
                "- **candidate:** 1 of 1 must-fix flaws found, 0 of 1 "
                "should-fix flaws found, 0 false alarms on sound designs\n",
                "- **main:** 0 of 1 must-fix flaws found, 0 of 1 should-fix "
                "flaws found, 1 false alarms on sound designs\n",
                "| bad: race (must-fix) | ✅ | ❔ |",
                "| bad: size (should-fix) | ❔ | ❌ |",
                "| good: sound | ✅ | ❌ |",
                "`bad`, candidate 1: a must-fix that names no known flaw: "
                "Another ‹b> one",
                "`bad`, main 1: an LGTM for a flawed design"):
            self.assertIn(text, said)
        self.assertNotIn("flaw: It hangs", said)

    def test_a_judge_that_misses_a_known_point_counts_for_nothing(self):
        self.put_run("main--bad--1", {"lgtm": False, "summary": "S",
                                      "points": [point("must-fix", "Hangs")]})
        rows = review.reviews(self.runs())
        good = self.answers(rows, race=["Hangs"])
        self.assertEqual(review.named(rows, good), {
            ("main", "bad", 1): {"race": [0], "size": []}})
        number = {one["text"]: index for index, one in
                  enumerate(rows[0]["points"], 1)}
        for change in (
                lambda answer: answer["points"].remove(number["A data race"]),
                lambda answer: answer["points"].append(number["Too slow"]),
                lambda answer: answer.update(flaw="none")):
            bad = json.loads(json.dumps(good))
            change(bad["answers"][0])
            self.assertEqual(review.named(rows, bad),
                             {("main", "bad", 1): None})
            said = review.scorecard(self.runs(),
                                     review.named(rows, bad))
            self.assertIn("not counted, the judge", said)
            self.assertNotIn("must-fix flaws found", said.split("\n")[1])
        for nothing in (None, {}):
            self.assertEqual(review.named(rows, nothing),
                             {("main", "bad", 1): None})

    def test_the_judge_has_to_pass_an_exam_first(self):
        found = self.output(lambda given: review.examine(
            given.names, self.root / "exam"), names=["bad", "good"])
        self.assertEqual(found["ask"], "true")
        rows = review.read(self.root / "exam/asked.json")
        self.assertEqual([row["run"] for row in rows], [["exam", "bad", 1]])
        self.assertEqual(len(rows[0]["points"]), 4)
        good = self.answers(rows)
        for answers, wrong in (
                (good, 0), ({"answers": good["answers"][1:]}, 1), (None, 1)):
            path = self.root / "answers.json"
            path.write_text(json.dumps(answers))
            with contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(review.main([
                    "exam", "--asked", str(self.root / "exam/asked.json"),
                    "--answers", str(path)]), wrong)
            self.assertIn("wrong: bad" if wrong else "every known",
                          said.getvalue())

    def test_a_run_without_a_report_does_not_count(self):
        for name, report in (("main--bad--1", None), ("main--good--1", {
                "lgtm": True, "points": [{"severity": "huge"}]})):
            self.put_run(name, report)
        (self.root / "runs/main--good--2").mkdir()
        said = self.score()
        self.assertEqual(said.count("not counted, it left no report"), 3)
        self.assertIn("3 runs without a result", said)
        self.assertEqual(review.scorecard({}),
                         "No run left anything to score.")


class RoomTest(Folder):
    """A variable has 128 KiB on Linux. The largest one of the action holds
    the question as JSON, beside its other inputs."""
    ROOM = 128 * 1024 - 5000

    def test_more_reviews_than_fit_never_start(self):
        def plan(into, **options):
            return self.output(review.plan, **{
                "candidate": "HEAD",
                "into": str(self.root / into), "baseline": True,
                "attempts": 2, "tasks": None, **options})
        with self.assertRaisesRegex(SystemExit, "12 reviews of flawed"):
            plan("all", attempts=3)
        self.assertFalse((self.root / "all").exists())
        for into, options in (
                ("two", {}), ("one", {"attempts": 3,
                                      "tasks": ["pub-sub-first"]}),
                ("sound", {"attempts": 3, "tasks": ["pub-sub-merged"]})):
            self.assertIn("matrix", plan(into, **options))

    def test_long_points_are_cut_alike(self):
        said = io.StringIO()
        for number in range(1, 5):
            for name in ("pub-sub-first", "pub-sub-planted"):
                self.put_run(f"main--{name}--{number}", {
                    "lgtm": False, "summary": "S", "points": [
                        point("nit", f"{number}.{index} " + "a word " * 300)
                        for index in range(30)]})
        with contextlib.redirect_stdout(said), patch.dict(
                os.environ, {"GITHUB_STEP_SUMMARY": ""}):
            rows = review.reviews(self.runs())
        self.assertEqual(len(rows), 8)
        self.assertLess(len(json.dumps(review.question(rows)).encode()),
                        self.ROOM)
        lengths = {len(one["text"]) for row in rows for one in row["points"]
                   if "point" in one}
        self.assertLessEqual(max(lengths) - min(lengths), 1)
        self.assertGreater(min(lengths), 200)
        self.assertIn(f"reads {max(lengths)} characters of each point",
                      said.getvalue())
        # The known points are still among them, each once.
        for row in rows:
            flaws = review.designs()[row["run"][1]]["flaws"]
            self.assertEqual(len(row["points"]), 30 + 2 * len(flaws))


class CommandTest(unittest.TestCase):
    def test_check(self):
        with patch.object(review, "problems", lambda: ["x: no title"]), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(review.main(["check"]), 1)
        self.assertEqual(said.getvalue(), "x: no title\n")


if __name__ == "__main__":
    unittest.main()

"""Tests for eval_verdicts.py: the evaluation of the design review agent and
of the agent that checks new tasks."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eval_verdicts as verdicts
import eval_transcript

ROOT = verdicts.ROOT
FLAWED = {"title": "T", "body": "B", "about": "A", "path": "docs/x.md",
          "base": "a" * 40, "flaws": [
              {"name": "race", "severity": "must-fix", "about": "Two threads",
               "same": "A data race", "other": "Too slow"},
              {"name": "size", "severity": "should-fix", "about": "Too large",
               "same": "Split it", "other": "Wrong order"}]}
SOUND = dict(FLAWED, flaws=[])


def point(severity, text):
    return {"severity": severity, "line": 3, "summary": text}


def transcript(report, commands=()):
    events = [{"message": {"content": [
        {"type": "tool_use", "name": "Bash", "id": "1",
         "input": {"command": command}},
        {"tool_use_id": "1", "content": printed}]}}
              for command, printed in commands]
    return json.dumps(events + [{"type": "result",
                                 "structured_output": report}])


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def put_run(self, name, report, commands=()):
        folder = self.root / "runs" / name
        folder.mkdir(parents=True)
        (folder / eval_transcript.FILE).write_text(
            transcript(report, commands))

    def runs(self):
        return verdicts.runs_in(self.root / "runs")

    def output(self, run, **arguments):
        """What a step hands on, {name: value}."""
        found = {}
        with patch.object(verdicts.hidden, "output", found.__setitem__), \
                patch.dict(os.environ, {"BUILT": "/tmp/built"}):
            run(SimpleNamespace(**arguments))
        return found


class CasesTest(Folder):
    def test_they_hold_together(self):
        # CI has no history: verdict-eval.yml checks whose commits these are.
        there = lambda commit: subprocess.run(
            ["git", "cat-file", "-e", commit], cwd=ROOT, check=False,
            capture_output=True).returncode == 0
        with patch.object(verdicts.hidden, "of_main", there), \
                patch.object(verdicts.eval_designs, "corrections",
                             return_value=[]):
            self.assertEqual(verdicts.problems(), [])

    def test_a_sound_design_that_main_corrected_is_named(self):
        asked = []
        with patch.object(verdicts, "batch_problems", lambda _: []), \
                patch.object(verdicts.hidden, "of_main", lambda _: True), \
                patch.object(verdicts.eval_designs, "corrections",
                             lambda *of: asked.append(of) or ["c" * 40]):
            found = verdicts.problems()
        task = verdicts.designs()["pub-sub-merged"]
        # A flawed one stays: what was corrected later is one more flaw.
        self.assertEqual(asked, [(task["path"], task["document"])])
        self.assertEqual(len(found), 1)
        self.assertIn("pub-sub-merged: it is called sound, and main has "
                      "corrected it since (ccccccc)", found[0])

    def test_a_case_that_does_not_is_named(self):
        flaw = dict(FLAWED["flaws"][0], other=" ")
        with patch.object(verdicts, "designs", lambda: {
                "x": dict(FLAWED, flaws=[flaw, flaw])}):
            found = "\n".join(verdicts.problems())
        for text in ("commits are not main's", "'race' needs a name",
                     "two flaws have one name"):
            self.assertIn(text, found)
        task = verdicts.designs()["pub-sub-planted"]
        task["flaws"][0]["plant"][0]["before"] = "nowhere"
        with self.assertRaisesRegex(ValueError, "not there once"):
            verdicts.document("pub-sub-planted", task)

    def test_ci_fetches_the_version_that_a_real_design_was_taken_from(self):
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            verdicts.main(["bases"])
        for task in verdicts.designs().values():
            for commit in (task["base"], task.get("document"),
                           task.get("source", {}).get("head")):
                self.assertIn(commit or task["base"],
                              printed.getvalue().split())

    def test_what_a_batch_needs(self):
        rows = verdicts.batch("fix")
        for change, why in (
                (lambda case: case.update(verdict="right"),
                 "a right one none"),
                (lambda case: case.update({"from": rows[0][1]["from"]}),
                 "two of its tasks come from one")):
            changed = [(name, dict(case), task, diff)
                       for name, case, task, diff in rows]
            for _, case, _, _ in changed:
                change(case)
            with patch.object(verdicts, "batch", lambda _, rows=changed: rows):
                self.assertIn(why, "\n".join(verdicts.batch_problems("fix")))

    def test_a_task_that_the_live_scripts_refuse_is_named(self):
        cases = verdicts.read(verdicts.CHECKS)
        path = self.root / "checks.json"

        def said(agent, name, **change):
            changed = json.loads(json.dumps(cases))
            for field, value in change.items():
                changed[agent][name][field] = value
            path.write_text(json.dumps(changed))
            with patch.object(verdicts, "CHECKS", path), \
                    patch.object(verdicts.hidden, "of_main", lambda _: True):
                return verdicts.batch_problems(agent)
        # What eval_hidden_write.py check would tell the writer of each.
        self.assertEqual(said("review", "bug-that-is-one", add={}), [
            "bug-that-is-one: needs `same` and `other`, points the judge has "
            "to tell apart"])
        self.assertEqual(said("review", "bug-that-is-one", add=dict(
            cases["review"]["bug-that-is-one"]["add"], title="T")), [
                "bug-that-is-one: `add` changes what the public task has"])
        given = cases["design-review"]["flaw-that-is-none"]["set"]
        for point in (None, ["1.1"]):
            self.assertEqual(said("design-review", "flaw-that-is-none", set={
                **given, "flaws": [dict(given["flaws"][0], point=point)]}), [
                    "flaw-that-is-none: the flaw 'counts-too-much' needs a "
                    "point"])

    def test_the_planted_flaws_are_in_the_text(self):
        for name, task in verdicts.designs().items():
            planted = [edit for flaw in task["flaws"]
                       for edit in flaw.get("plant", ())]
            text = verdicts.document(name, task)
            for edit in planted:
                self.assertIn(edit["after"], text)
                self.assertNotIn(edit["before"], text)


class RunTest(Folder):
    def test_what_the_agent_gets_holds_no_answer(self):
        for agent in verdicts.RULES:
            into = self.root / agent
            found = self.output(
                verdicts.plan, agent=agent, candidate="HEAD", into=str(into),
                baseline=True, attempts=2, tasks=None)
            rows = json.loads(found["matrix"])
            self.assertEqual(len(rows), 4 * len(verdicts.tasks_of(agent)))
            self.assertEqual({row["label"] for row in rows},
                             {"candidate", "main"})
            self.assertNotIn("'", found["schema"] + found["matches"])
            said = "\n".join(path.read_text() for path in sorted(
                (into / "cases").rglob("*")) if path.is_file())
            names = "\n".join(map(str, (into / "cases").rglob("*")))
            # The checker gets the flaws, since they are what it checks.
            for task in (verdicts.designs().values()
                         if agent == "design-review" else ()):
                for flaw in task["flaws"]:
                    self.assertNotIn(flaw["name"], said + names)
                    self.assertNotIn(flaw["about"], said)
            self.assertNotIn('"plant": [\n    {', said.partition(
                '"design-review"')[2])
            for batch in (verdicts.read(verdicts.CHECKS).values()
                          if agent == "case-check" else ()):
                for name, case in batch.items():
                    self.assertNotIn(name, said + names)
                    self.assertNotIn(case["from"], names)
                    self.assertNotIn(case["about"], said)
        with self.assertRaises(SystemExit):
            self.output(verdicts.plan, agent="case-check", candidate="HEAD",
                        into=str(self.root / "x"), baseline=False, attempts=1,
                        tasks=["none"])

    def test_each_version_of_the_rules_is_the_right_one(self):
        run = subprocess.run
        with patch.object(verdicts.subprocess, "run", lambda command, **more:
                          SimpleNamespace(stdout=command[2])
                          if command[2].endswith(verdicts.RULES["case-check"])
                          else run(command, **more)):
            found = self.output(
                verdicts.plan, agent="case-check", candidate="c" * 40,
                into=str(self.root / "in"), baseline=False, attempts=1,
                tasks=["fix"])
        for label, commit in (("candidate", "c" * 40), ("main", "HEAD")):
            self.assertEqual(
                (self.root / f"in/rules/{label}.md").read_text(),
                f"{commit}:{verdicts.RULES['case-check']}")
        self.assertEqual(json.loads(found["matrix"]), [{
            "label": "candidate", "task": "fix", "attempt": 1,
            "base": verdicts.eval_edits.BASE}])

    def test_the_order_of_a_batch_says_nothing(self):
        for agent, cases in verdicts.read(verdicts.CHECKS).items():
            said = [case["verdict"] for _, case, _, _ in verdicts.batch(agent)]
            if len(said) > 2:
                self.assertNotEqual(said, sorted(said), agent)
                self.assertNotEqual(said, sorted(said)[::-1], agent)
            self.assertEqual(len(said), len(cases))

    def checkout(self):
        """One with a history, a submodule and an evaluation's answers."""
        into = self.root / "checkout"
        for name in ("autoloop/redis/eval/check-tasks.json", "docs/a.md",
                     "third/file.txt"):
            (into / name).parent.mkdir(parents=True, exist_ok=True)
            (into / name).write_text("THE ANSWER" if "eval" in name else "x")
        # A file of the repository that its own .gitignore names stays.
        (into / ".gitignore").write_text("third/\n")
        subprocess.run(["git", "init", "--quiet"], cwd=into, check=True)
        verdicts.commit(into, "one")
        (into / "docs/a.md").write_text("later")
        verdicts.commit(into, "two")
        (into / "third/.git").write_text("gitdir: ../.git/modules/third")
        return into

    def test_nothing_in_the_checkout_leads_to_an_answer(self):
        into = self.checkout()
        base = verdicts.alone(into)
        git = lambda *command: subprocess.run(
            ["git", *command], cwd=into, check=True, capture_output=True,
            text=True).stdout
        self.assertEqual(git("log", "--all", "--format=%H").split(), [base])
        self.assertEqual(git("rev-parse", "origin/main").strip(), base)
        self.assertEqual(git("ls-files").split(),
                         [".gitignore", "docs/a.md", "third/file.txt"])
        for line in git("cat-file", "--batch-all-objects",
                        "--batch-check").splitlines():
            if line.split()[1] == "blob":
                self.assertNotIn("ANSWER", git("cat-file", "blob",
                                               line.split()[0]))

    def test_a_design_is_the_last_commit(self):
        into = self.checkout()
        self.output(verdicts.plan, agent="design-review", candidate="HEAD",
                    into=str(self.root / "in"), baseline=False, attempts=1,
                    tasks=["pub-sub-first"])
        rules = self.root / "rules.md"
        rules.write_text("---\nname: x\n---\nTHE RULES\n")
        text = self.output(
            verdicts.prepare, agent="design-review", task="pub-sub-first",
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

    def test_the_checker_gets_a_batch_by_the_given_rules(self):
        into = self.checkout()
        self.output(verdicts.plan, agent="case-check", candidate="HEAD",
                    into=str(self.root / "in"), baseline=False, attempts=1,
                    tasks=["review"])
        rules = (self.root / "in/rules/candidate.md")
        rules.write_text(rules.read_text().replace("## review\n",
                                                   "## review\n\nMINE.\n"))
        text = self.output(
            verdicts.prepare, agent="case-check", task="review",
            definition=str(rules), inputs=str(self.root / "in"),
            into=str(into))["text"]
        self.assertIn("MINE.", text)
        self.assertIn("evaluation of you", text)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=into,
                              check=True, capture_output=True,
                              text=True).stdout.strip()
        tasks = sorted((into / "new-tasks/review").iterdir())
        self.assertEqual(len(tasks), len(verdicts.batch("review")))
        for path in tasks:
            self.assertEqual(verdicts.read(path / "task.json")["base"], head)
            self.assertTrue((path / "change.diff").is_file())


class DesignTest(Folder):
    def setUp(self):
        super().setUp()
        change = patch.object(verdicts, "designs", lambda: {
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
        rows = verdicts.reviews(self.runs())
        self.assertEqual([row["run"] for row in rows], [["main", "bad", 1]])
        self.assertEqual(sorted(one["text"] for one in rows[0]["points"]),
                         ["A data race", "It hangs", "Split it", "Too slow",
                          "Wrong order"])
        shown = [one["text"] for one in rows[0]["points"]]
        self.assertEqual(shown, sorted(shown, key=verdicts.hidden.digest))
        text = verdicts.question(rows)
        self.assertIn("It hangs", text)
        for word in ("main", "candidate", "same\"", "other\"", "must-fix",
                     "bad"):
            self.assertNotIn(word, text)

    def score(self, **more):
        rows = verdicts.reviews(self.runs())
        return verdicts.scorecard("design-review", self.runs(), verdicts.named(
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
        rows = verdicts.reviews(self.runs())
        good = self.answers(rows, race=["Hangs"])
        self.assertEqual(verdicts.named(rows, good), {
            ("main", "bad", 1): {"race": [0], "size": []}})
        number = {one["text"]: index for index, one in
                  enumerate(rows[0]["points"], 1)}
        for change in (
                lambda answer: answer["points"].remove(number["A data race"]),
                lambda answer: answer["points"].append(number["Too slow"]),
                lambda answer: answer.update(flaw="none")):
            bad = json.loads(json.dumps(good))
            change(bad["answers"][0])
            self.assertEqual(verdicts.named(rows, bad),
                             {("main", "bad", 1): None})
            said = verdicts.scorecard("design-review", self.runs(),
                                     verdicts.named(rows, bad))
            self.assertIn("not counted, the judge", said)
            self.assertNotIn("must-fix flaws found", said.split("\n")[1])
        for nothing in (None, {}):
            self.assertEqual(verdicts.named(rows, nothing),
                             {("main", "bad", 1): None})

    def test_the_judge_has_to_pass_an_exam_first(self):
        found = self.output(lambda given: verdicts.examine(
            given.names, self.root / "exam"), names=["bad", "good"])
        self.assertEqual(found["ask"], "true")
        rows = verdicts.read(self.root / "exam/asked.json")
        self.assertEqual([row["run"] for row in rows], [["exam", "bad", 1]])
        self.assertEqual(len(rows[0]["points"]), 4)
        good = self.answers(rows)
        for answers, wrong in (
                (good, 0), ({"answers": good["answers"][1:]}, 1), (None, 1)):
            path = self.root / "answers.json"
            path.write_text(json.dumps(answers))
            with contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(verdicts.main([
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
        self.assertEqual(verdicts.scorecard("design-review", {}),
                         "No run left anything to score.")


class RoomTest(Folder):
    """A variable has 128 KiB on Linux. The largest one of the action holds
    the question as JSON, beside its other inputs."""
    ROOM = 128 * 1024 - 5000

    def test_more_reviews_than_fit_never_start(self):
        def plan(into, **options):
            return self.output(verdicts.plan, **{
                "agent": "design-review", "candidate": "HEAD",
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
            rows = verdicts.reviews(self.runs())
        self.assertEqual(len(rows), 8)
        self.assertLess(len(json.dumps(verdicts.question(rows)).encode()),
                        self.ROOM)
        lengths = {len(one["text"]) for row in rows for one in row["points"]
                   if "point" in one}
        self.assertLessEqual(max(lengths) - min(lengths), 1)
        self.assertGreater(min(lengths), 200)
        self.assertIn(f"reads {max(lengths)} characters of each point",
                      said.getvalue())
        # The known points are still among them, each once.
        for row in rows:
            flaws = verdicts.designs()[row["run"][1]]["flaws"]
            self.assertEqual(len(row["points"]), 30 + 2 * len(flaws))


class CheckerTest(Folder):
    def verdicts(self, change=lambda name, row: row):
        """A run with the known verdict for each task, but for a change."""
        rows = [change(case["name"], {
            "name": name, "verdict": case["verdict"], "command": "./it " +
            name, "output": "it said so", "why": "Because"})
            for name, case, _, _ in verdicts.batch("fix")]
        return {"answers": [row for row in rows if row]}, [
            (f"cd /tmp && ./it case-{number}", "it said so\n")
            for number in range(1, 9)]

    def score(self, change=lambda name, row: row):
        self.put_run("main--fix--1", *self.verdicts(change))
        return verdicts.scorecard("case-check", self.runs())

    def test_every_verdict_right(self):
        said = self.score()
        self.assertIn("**main:** 2 of 2 wrong tasks refused, 2 of 2 right "
                      "tasks kept", said)
        self.assertEqual(said.count("✅"), 4)

    def test_a_verdict_is_wrong_or_not_shown(self):
        def change(name, row):
            if name == "point-that-holds":
                return dict(row, verdict="wrong", why="It | is not")
            if name == "brief-tells-the-fix":
                return dict(row, command="./never")
            return None if name == "point-to-decline" else row
        said = self.score(change)
        self.assertIn("1 of 2 wrong tasks refused, 0 of 2 right tasks kept",
                      said)
        self.assertIn("`point-that-holds`, main 1: wrong: It / is not", said)
        self.assertIn("wrong, and did not run its command: Because", said)
        self.assertIn("`point-to-decline`, main 1: no answer", said)

    def test_no_answer_at_all(self):
        self.put_run("main--fix--1", None)
        self.assertIn("not counted, it left no answer",
                      verdicts.scorecard("case-check", self.runs()))

    def test_a_stopped_run_says_nothing_of_what_it_had_not_reached(self):
        report, commands = self.verdicts()
        first, *others = report["answers"]
        self.put_run("candidate--fix--1", None, commands)
        self.put_run("main--fix--1", report, commands)
        folder = self.root / "runs/candidate--fix--1"
        (folder / "verdicts").mkdir()
        (folder / f"verdicts/{first['name']}.json").write_text(
            json.dumps(first))
        said = verdicts.scorecard("case-check", self.runs())
        done = {case["name"]: case["verdict"] for name, case, _, _ in
                verdicts.batch("fix") if name == first["name"]}
        (name, verdict), = done.items()
        counts = {"wrong": "1 of 1 wrong tasks refused, 0 of 0 right tasks",
                  "right": "0 of 0 wrong tasks refused, 1 of 1 right tasks"}
        self.assertIn(f"- **candidate:** {counts[verdict]} kept, 3 tasks not "
                      "reached\n", said)
        self.assertIn("- **main:** 2 of 2 wrong tasks refused, 2 of 2 right "
                      "tasks kept\n", said)
        self.assertIn(f"| fix: {name} ({verdict}) | ✅ | ✅ |", said)
        self.assertEqual(said.count("| ➖ | ✅ |"), len(others))
        self.assertIn("`fix`, candidate 1: the run was stopped before it had "
                      "answered for 3 of 4 tasks. They are not counted", said)
        self.assertNotIn("❌", said)
        # Without a transcript nothing shows that a command was run.
        (folder / eval_transcript.FILE).unlink()
        self.assertIn("`fix`, candidate 1: not counted, it left no answer or "
                      "no transcript", verdicts.scorecard(
                          "case-check", self.runs()))


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        flow = (ROOT / ".github/workflows/verdict-eval.yml").read_text()
        parts = re.split(r"\n(?=  [a-z]+:\n)", flow.split("\njobs:")[1])
        self.jobs = {part.split(":")[0].strip(): part for part in parts}

    def test_who_runs_a_model_and_with_what(self):
        self.assertEqual({name for name, job in self.jobs.items()
                          if "CLAUDE_CODE_OAUTH_TOKEN" in job},
                         {"exam", "run", "judge"})
        for name in ("exam", "judge"):
            self.assertIn('--tools ""', self.jobs[name])
        self.assertIn("needs.exam.result) }}", self.jobs["run"])
        self.assertNotIn("actions/checkout", self.jobs["judge"])
        self.assertIn("path_to_claude_code_executable: ${{ runner.temp }}"
                      "/sandbox/claude", self.jobs["run"])
        self.assertNotIn("run: python", self.jobs["publish"])
        self.assertEqual([name for name, job in self.jobs.items()
                          if ": write" in job], ["publish"])

    def test_each_agent_has_an_evaluation_that_hands_on_every_input(self):
        shared = (ROOT / ".github/workflows/verdict-eval.yml").read_text()
        inputs = re.findall(r"\n      ([a-z_]+):\n", shared.split(
            "\n    inputs:\n")[1].split("\npermissions:")[0].join(
                ("\n", "\n")))
        self.assertIn("definition_ref", inputs)
        for agent in verdicts.RULES:
            flow = (ROOT / f".github/workflows/{agent}-eval.yml").read_text()
            self.assertTrue(flow.startswith(f"name: {agent}-eval\n"))
            self.assertIn(f"\n  group: {agent}-eval\n", flow)
            asked, job = flow.split("\njobs:\n")
            self.assertIn("uses: ./.github/workflows/verdict-eval.yml", job)
            # What verdict-eval.yml's `publish` needs, and no more.
            self.assertIn("    permissions:\n      contents: read\n"
                          "      pull-requests: write\n    uses:", job)
            given = dict(re.findall(r"\n      ([a-z_]+): (.+)",
                                    job.split("\n    with:")[1]))
            self.assertEqual(given, {
                name: agent if name == "agent" else f"${{{{ inputs.{name} }}}}"
                for name in inputs})
            self.assertEqual(
                re.findall(r"\n      ([a-z_]+):(?=\n)", asked),
                [name for name in inputs if name != "agent"])

    def test_no_answer_is_left_when_a_model_starts(self):
        for name, held in (("run", '"${RUNNER_TEMP}/evaluator" '
                            '"${RUNNER_TEMP}/inputs"'),
                           ("exam", '"${RUNNER_TEMP}/exam"'),
                           ("judge", '"${RUNNER_TEMP}/asked"')):
            before, _, after = self.jobs[name].partition("claude-code-action@")
            self.assertIn(f"rm -rf {held}", before)
            self.assertNotIn("actions/checkout", before.split("rm -rf")[1])
            self.assertNotIn("claude-code-action@", after)


class CommandTest(unittest.TestCase):
    def test_check(self):
        with patch.object(verdicts, "problems", lambda: ["x: no title"]), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(verdicts.main(["check"]), 1)
        self.assertEqual(said.getvalue(), "x: no title\n")


if __name__ == "__main__":
    unittest.main()

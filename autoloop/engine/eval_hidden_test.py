"""Tests of the hidden check (eval_hidden.py) and of what writes its tasks."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import coordinator
import eval_hidden as hidden
import eval_hidden_write as write
import eval_transcript

PROJECT = Path(hidden.loop_paths.PROJECT)
FIX = "review-fix/eval/edit-tasks/expire-overflow.json"
REVIEW = "review-fix/eval/review-tasks/append-empty"
CLEAN_REVIEW = "review-fix/eval/review-tasks/clean-operand"
# What makes a task from FIX no copy of it.
OWN = {"plant": [], "files": ["CMakeLists.txt"],
       "brief": "The build should not name its C++ standard twice."}

BUG = {"truth": "bug", "about": "the loop ends one short",
       "locations": [{"path": "a.py", "lines": [10, 12]}],
       "signs": ["last item"], "same": "a.py: it skips the last one",
       "other": "a.py: the name is unclear"}
CLEAN = {"truth": "clean", "about": "x", "locations": []}
MODEL = "claude-opus-5-5"


def point(severity="must-fix", path="a.py", line=11, summary="last item lost"):
    return {"severity": severity, "path": path, "line": line,
            "summary": summary}


def review(*points, lgtm=False):
    return {"lgtm": lgtm, "summary": "s", "points": list(points)}


class ReviewTest(unittest.TestCase):
    def judged(self, *points, answers=None, task=BUG):
        return hidden.judge_review(task, review(*points), answers)

    def test_a_script_matches_lines_and_words(self):
        self.assertEqual(self.judged(point()),
                         ({"caught": True, "stray": False}, []))
        # A docs bug is often a should-fix, which holds the LGTM as well.
        self.assertEqual(self.judged(point("should-fix"))[0],
                         {"caught": True, "stray": False})
        self.assertEqual(self.judged(point("nit"))[0],
                         {"caught": False, "stray": False})
        self.assertEqual(self.judged(), ({"caught": False, "stray": False},
                                         []))

    def test_the_rest_is_the_judges(self):
        other = point(line=200, summary="it stops too early")
        found, asked = self.judged(other)
        self.assertEqual(found, {"caught": False, "stray": True})
        self.assertEqual(asked, [(0, other)])
        for answer, wanted in (("yes", (True, False)), ("no", (False, True)),
                               ("unsure", (False, False))):
            found, _ = self.judged(other, answers={0: answer})
            self.assertEqual((found["caught"], found["stray"]), wanted)
        # A should-fix that names something else is no stray must-fix.
        self.assertEqual(self.judged(point(), point(
            "should-fix", summary="x"))[0], {"caught": True, "stray": False})

    def test_a_clean_change_has_only_false_alarms(self):
        for severity, alarm in (("must-fix", True), ("should-fix", False)):
            self.assertEqual(self.judged(point(severity), task=CLEAN),
                             ({"alarm": alarm}, []))

    def test_no_report_is_no_result(self):
        for broken in (None, {}, "x", {"lgtm": True}):
            self.assertEqual(hidden.judge_review(BUG, broken), (None, []))


class JudgeTest(unittest.TestCase):
    def setUp(self):
        self.reviews = {"one": review(point(summary="something")),
                        "two": review(point()), "three": None}
        self.asked = hidden.questions(dict.fromkeys(self.reviews, BUG),
                                      self.reviews)

    def test_it_gets_pairs_whose_answer_is_known(self):
        self.assertEqual({pair["task"] for pair in self.asked}, {"one"})
        self.assertEqual(sorted(pair.get("known", "") for pair in self.asked),
                         ["", "no", "yes"])
        self.assertEqual([pair["id"] for pair in self.asked], [1, 2, 3])

    def answers(self, **change):
        return {"answers": [
            {"id": pair["id"], "same": change.get(
                "known" if "known" in pair else "point",
                pair.get("known", "yes"))} for pair in self.asked]}

    def test_its_answers_count_only_with_the_known_pairs_right(self):
        self.assertEqual(hidden.answered(self.asked, self.answers()),
                         {"one": {0: "yes"}})
        for wrong in (None, {}, {"answers": "x"[:0]},
                      self.answers(known="unsure"), self.answers(known="yes")):
            self.assertEqual(hidden.answered(self.asked, wrong), {}, wrong)


class VerdictTest(unittest.TestCase):
    def test_the_test_is_fishers(self):
        # 15 of 30 against 42 of 60.
        self.assertAlmostEqual(hidden.fewer(15, 30, 42, 60), 0.0527, 3)
        self.assertAlmostEqual(hidden.fewer(30, 30, 60, 60), 1.0)
        for ours, wanted in ((14, "worse"), (15, "same"), (21, "same"),
                             (27, "better")):
            got = hidden.compare([True] * ours + [False] * (30 - ours),
                                 [True] * 42 + [False] * 18, False)
            self.assertEqual(got, wanted, ours)
        # More false alarms are worse.
        self.assertEqual(hidden.compare([True] * 6 + [False] * 18,
                                        [True] * 2 + [False] * 46, True),
                         "worse")

    def kept(self, passed, runs):
        return {"rounds": runs, "attempts": {
            name: [{"passed": index < passed} for index in range(runs)]
            for name in ("a", "b", "c", "d")}}

    def agent(self, ours, theirs):
        return hidden.judge_agent("fix", ("a", "b", "c", "d"), ours, theirs)

    def test_every_result_has_to_be_in(self):
        self.assertEqual(self.agent(self.kept(0, 3), self.kept(6, 6)), "fail")
        self.assertEqual(self.agent(self.kept(3, 3), self.kept(1, 6)),
                         "better")
        self.assertEqual(self.agent(self.kept(3, 3), self.kept(6, 6)),
                         "no clear harm found")
        for ours, theirs in ((2, 6), (3, 5)):
            self.assertIsNone(self.agent(self.kept(0, ours),
                                         self.kept(0, theirs)))
        # Only the agreed number of runs counts.
        self.assertEqual(self.agent(self.kept(3, 9), self.kept(6, 6)),
                         "no clear harm found")

    def test_a_task_that_shows_a_failed_change_caught_it(self):
        def results(folder, key, runs, passed, **more):
            (Path(folder) / f"{key}.json").write_text(json.dumps(dict(
                more, rounds=runs, attempts={name: [
                    {"passed": index < count, "time": f"2026-12-0{index + 1}"}
                    for index in range(runs)]
                    for name, count in zip("abcd", passed)})))

        cases = {name: name for name in "abcd"}
        with tempfile.TemporaryDirectory() as folder:
            results(folder, "fix-main", 6, (6, 6, 6, 3))
            self.assertEqual(hidden.catches(folder, "fix", cases), {})
            # Worse than main's: on b by all three runs, on d by half, and on
            # c by a third, which one unlucky run explains.
            results(folder, "fix-bad", 3, (3, 0, 2, 0), against="fix-main",
                    cases=cases)
            self.assertEqual(
                hidden.catches(folder, "fix", cases),
                {"b": [(1.0, "2026-12-03")], "d": [(0.5, "2026-12-03")]})
            # Not a task that has changed since, or has gone.
            self.assertEqual(list(hidden.catches(
                folder, "fix", dict(cases, b="another"))), ["d"])
            self.assertEqual(list(hidden.catches(folder, "fix", {"b": "b"})),
                             ["b"])
            # Nor of a change that did not fail, or is not judged yet.
            results(folder, "fix-bad", 3, (3, 1, 3, 3), against="fix-main",
                    cases=cases)
            self.assertEqual(hidden.catches(folder, "fix", cases), {})
            results(folder, "fix-bad", 2, (0, 0, 0, 0), against="fix-main",
                    cases=cases)
            self.assertEqual(hidden.catches(folder, "fix", cases), {})
            # Another agent's results are none of its.
            results(folder, "research-bad", 3, (0, 0, 0, 0),
                    against="fix-main", cases=cases)
            self.assertEqual(hidden.catches(folder, "fix", cases), {})

    def test_more_false_alarms_catch_a_change_too(self):
        def rows(count, value, runs):
            return [{count: value, "time": "t"} for _ in range(runs)]

        names = [f"bug-{n}" for n in range(6)] + [
            f"clean-{n}" for n in range(6)]
        cases = {name: name for name in names}
        with tempfile.TemporaryDirectory() as folder:
            for key, alarm, runs, more in (
                    ("review-main", False, 6, {}),
                    ("review-bad", True, 3, {"against": "review-main",
                                             "cases": cases})):
                (Path(folder) / f"{key}.json").write_text(json.dumps(dict(
                    more, rounds=runs, attempts={
                        name: rows("caught", True, runs)
                        if name.startswith("bug") else
                        rows("alarm", alarm, runs) for name in names})))
            self.assertEqual(sorted(hidden.catches(folder, "review", cases)),
                             names[6:])

    def test_the_status_names_no_task_and_no_count(self):
        self.assertEqual(hidden.status({"review": "fail", "fix": "better"}),
                         ("failure", "fix: better; review: fail"))
        self.assertEqual(hidden.status({"review": None, "fix": "fail"})[0],
                         "pending")
        self.assertEqual(hidden.status({"fix": "no clear harm found"}),
                         ("success", "fix: no clear harm found"))


class DecideTest(unittest.TestCase):
    TASKS = {"review": {"a": 1, "b": 1}, "fix": {"c": 1}, "research": {}}

    def decide(self, folder, due=True, agents=("review", "fix", "research")):
        return hidden.decide(
            {"agents": list(agents), "due": due}, folder,
            lambda label, agent: f"{agent} {label}", MODEL,
            dict.fromkeys(hidden.AGENTS, "tasks"), self.TASKS)

    def test_the_change_comes_first_and_mains_runs_start_early(self):
        with tempfile.TemporaryDirectory() as folder:
            def ran():
                rounds, _ = self.decide(folder, agents=["review"])
                for row in rounds:
                    kept = hidden.load(folder, row["key"])
                    kept["rounds"] += 1
                    for name in row["tasks"]:
                        kept["attempts"].setdefault(name, []).append({})
                    Path(folder, f"{row['key']}.json").write_text(
                        json.dumps(kept))
                return [row["label"] for row in rounds]
            rounds, keys = self.decide(folder)
            self.assertEqual([(row["agent"], row["label"], row["tasks"])
                              for row in rounds], [
                ("review", "candidate", ["a", "b"]),
                ("fix", "candidate", ["c"])])
            # An agent without tasks has no hidden check.
            self.assertEqual(set(keys), {"review", "fix"})
            rounds, _ = self.decide(folder, due=False)
            self.assertEqual({row["label"] for row in rounds}, {"main"})
            self.assertEqual([ran() for _ in range(10)], [
                ["candidate"]] * 3 + [["main"]] * 6 + [[]])

    def test_only_what_is_missing_runs_again_and_not_forever(self):
        with tempfile.TemporaryDirectory() as folder:
            _, keys = self.decide(folder)
            path = Path(folder, f"{keys['review']['candidate']}.json")
            for rounds, wanted in ((2, ["b"]), (hidden.MOST_ROUNDS, None)):
                path.write_text(json.dumps({
                    "rounds": rounds, "attempts": {"a": [{}] * 3,
                                                   "b": [{}]}}))
                found = [row["tasks"] for row in self.decide(folder)[0]
                         if row["agent"] == "review" and
                         row["label"] == "candidate"]
                self.assertEqual(found, [wanted] if wanted else [])

    def test_a_result_belongs_to_the_text_the_model_and_the_tasks(self):
        key = hidden.key_of("fix", "text", MODEL, "tasks")
        self.assertTrue(key.startswith("fix-"))
        self.assertEqual(len({key, hidden.key_of("fix", "x", MODEL, "tasks"),
                              hidden.key_of("fix", "text", "x", "tasks"),
                              hidden.key_of("fix", "text", MODEL, "x")}), 4)
        # And to how it was graded.
        with patch.object(hidden, "GRADING", hidden.GRADING + 1):
            self.assertNotEqual(
                key, hidden.key_of("fix", "text", MODEL, "tasks"))


class ImprovementTest(unittest.TestCase):
    HEAD = "e" * 40

    def found(self, body="<!-- improve-evals done {} -->", login=hidden.BOT,
              files=(".claude/agents/auto-fix.md",), lgtm=True,
              branch="improve/2026-12-26-1"):
        pull = {"number": 7, "head": {"ref": branch, "sha": self.HEAD,
                                      "repo": {"full_name":
                                               hidden.REPOSITORY}}}
        base = f"repos/{hidden.REPOSITORY}"
        answers = {
            f"{base}/pulls?state=open": [pull],
            f"{base}/pulls/7/files": [{"filename": name} for name in files],
            f"{base}/issues/7/comments": [{
                "user": {"login": login},
                "body": body.format(self.HEAD[:12])}]}

        class Rest:
            @staticmethod
            def get_all(path):
                return answers.get(path, [])
        with patch.object(hidden.review_step, "lgtm", return_value=lgtm):
            return hidden.improvement(Rest)

    def test_it_waits_for_the_lgtm_and_the_public_evaluations(self):
        self.assertEqual(self.found(), {
            "pr": 7, "head": self.HEAD, "agents": ["fix"], "due": True})
        self.assertTrue(self.found(
            "<!-- improve-evals hidden {} -->")["due"])
        for change in ({"lgtm": False}, {"login": "someone"},
                       {"body": "<!-- improve-evals done abcdef012345 -->"}):
            self.assertFalse(self.found(**change)["due"], change)

    def test_of_two_the_one_that_is_due_goes_first(self):
        def two(*due):
            pulls = [{"number": number, "head": {
                "ref": f"improve/{track}-2026-12-26-1", "sha": self.HEAD,
                "repo": {"full_name": hidden.REPOSITORY}}}
                for number, track in ((7, "fixes"), (8, "ideas"))]

            class Rest:
                @staticmethod
                def get_all(path):
                    if path.endswith("state=open"):
                        return pulls
                    if path.endswith("/files"):
                        return [{"filename": ".claude/agents/auto-fix.md"}]
                    number = int(path.split("/")[-2])
                    return [{"user": {"login": hidden.BOT}, "body":
                             f"<!-- improve-evals done {self.HEAD[:12]} -->"
                             }] if number in due else []
            with patch.object(hidden.review_step, "lgtm", return_value=True):
                return hidden.improvement(Rest)
        for due, number in (((), 7), ((7,), 7), ((8,), 8), ((7, 8), 7)):
            found = two(*due)
            self.assertEqual((found["pr"], found["due"]),
                             (number, bool(due)))

    def test_another_pull_request_is_none_of_its(self):
        self.assertIsNone(self.found(branch="auto/x"))
        self.assertIsNone(self.found(files=["CLAUDE.md"]))


class RoundTest(unittest.TestCase):
    def test_a_round_from_the_answers_to_what_is_kept(self):
        self.round("review-1", None)

    def test_a_round_notes_what_a_change_is_judged_against(self):
        # A rewrite asks later what the change was caught by (catches). Main's
        # definition may change after the change's own last round, so a round
        # of main's notes it too.
        note = self.round("review-1", True)
        self.assertEqual((note["against"], note["cases"]),
                         ("review-0", {"seen": "1"}))
        note = self.round("review-0", True)
        self.assertEqual((note["against"], note["rounds"]), ("review-0", 9))
        # Not before the pull request is due: nothing is judged then.
        self.assertNotIn("against", self.round("review-1", False))

    def round(self, key, due):
        """What two rounds of `key` leave in the change's own results, which
        had nine of them when the rounds are main's."""
        tasks = {"seen": dict(BUG), "vague": dict(BUG), "none": dict(CLEAN)}
        with tempfile.TemporaryDirectory() as folder, patch.object(
                hidden, "tasks_of", return_value=tasks), \
                patch.object(hidden, "cases_of",
                             return_value={"seen": "1"}), \
                patch.dict(os.environ, {"GITHUB_RUN_ID": "5"}):
            root = Path(folder)
            (root / "runs").mkdir()
            for name, findings in (
                    ("seen", review(point())),
                    ("vague", review(point(summary="something")))):
                (root / f"runs/review--{name}.json").write_text(
                    json.dumps(findings))
            if key != "review-1":
                (root / "review-1.json").write_text(json.dumps(
                    {"rounds": 9, "attempts": {}}))
            plan = root / "plan.json"
            plan.write_text(json.dumps({
                "model": MODEL, "found": {"due": due}, "rounds": [{
                    "agent": "review", "label": "main", "key": key,
                    "tasks": list(tasks)}],
                "keys": {"review": {"main": "review-0",
                                    "candidate": "review-1"}}}))
            hidden.main(["grade", "--plan", str(plan), "--runs",
                         f"{folder}/runs", "--source", folder, "--into",
                         f"{folder}/graded"])
            question = (root / "graded/question.md").read_text()
            self.assertNotIn("known", question)
            asked = json.loads((root / "graded/graded.json").read_text()
                               )["asked"]
            for judged, results in (
                    # The judge fails a known pair: no result for its task.
                    ({"answers": []}, {"seen": 1}),
                    ({"answers": [{"id": pair["id"],
                                   "same": pair.get("known", "yes")}
                                  for pair in asked]},
                     {"seen": 2, "vague": 1})):
                (root / "judged.json").write_text(json.dumps(judged))
                hidden.main(["record", "--plan", str(plan), "--graded",
                             f"{folder}/graded", "--judged",
                             f"{folder}/judged.json", "--results", folder])
                kept = hidden.load(folder, key)
                self.assertEqual({name: len(rows) for name, rows in
                                  kept["attempts"].items()}, results)
            self.assertEqual(kept["rounds"], 2)
            self.assertTrue(kept["attempts"]["vague"][0]["caught"])
            return hidden.load(folder, "review-1")


class GradeTest(unittest.TestCase):
    """What an answer can and cannot do to the round it is graded in."""
    UNIT = {"base": "b", "plant": [{"path": "a", "before": "good",
                                    "after": "bad"}],
            "files": [], "requires": [],
            "unit": {"test": "x", "run": "T.test_x"}}
    RIGHT = {"edits": [{"path": "a", "before": "bad", "after": "good"}]}

    def grade(self, results):
        """{task: passed} of a round whose tasks' grades are `results`."""
        tasks = {name: dict(self.UNIT, name=name) for name in results}

        def graded(case, answer, source):
            result = results[case["name"]]
            if isinstance(result, Exception):
                raise result
            return result
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(hidden, "tasks_of", side_effect=(
                    lambda agent: tasks if agent == "fix" else
                    {"seen": BUG})), \
                patch.object(hidden.eval_edits, "checkout"), \
                patch.object(hidden, "summary") as said, \
                patch.object(hidden, "grade_edit", side_effect=graded):
            root = Path(folder)
            for name in results:
                (root / f"fix--{name}.json").write_text("{}")
            (root / "review--seen.json").write_text(json.dumps(
                review(point(summary="half a character: \ud800"))))
            (root / "plan.json").write_text(json.dumps({"rounds": [
                {"agent": "fix", "tasks": list(results)},
                {"agent": "review", "tasks": ["seen"]}]}))
            hidden.main(["grade", "--plan", f"{folder}/plan.json", "--runs",
                         folder, "--source", folder, "--into", folder])
            found = json.loads((root / "graded.json").read_text())
            self.assertTrue(found["reviews"]["seen"])
        self.said = [call.args[0] for call in said.call_args_list]
        return {name: row["passed"] for name, row in
                found["edits"].get("fix", {}).items()}

    def test_a_grade_that_fails_costs_no_other_its_result(self):
        self.assertEqual(self.grade({
            "right": True, "wrong": False, "docker": RuntimeError("x"),
            "git": subprocess.CalledProcessError(128, "git"),
            "slow": subprocess.TimeoutExpired("docker", 1),
            "gone": FileNotFoundError("x"), "last": True}),
            {"right": True, "wrong": False, "last": True})
        self.assertIn("4 answers have no grade", self.said[0])
        self.assertEqual(self.grade({"right": True}), {"right": True})
        self.assertEqual(self.said, [])

    def test_an_answer_that_does_not_apply_is_wrong(self):
        with patch.object(hidden.eval_edits, "original",
                          return_value={"a": "good"}), \
                patch.object(hidden.eval_edits, "unit_passes",
                             return_value=True) as ran:
            def grade(answer):
                return hidden.grade_edit(self.UNIT, answer, "x")
            for answer in (None, {"edits": []}, {"edits": [
                    {"path": "b", "before": "bad", "after": "good"}]}):
                self.assertIs(grade(answer), False, answer)
            ran.assert_not_called()
            self.assertIs(grade(self.RIGHT), True)
            ran.side_effect = UnicodeEncodeError("utf-8", "x", 0, 1, "x")
            self.assertIs(grade(self.RIGHT), False)
            ran.side_effect = RuntimeError("Docker failed")
            with self.assertRaises(RuntimeError):
                grade(self.RIGHT)

    def unit(self, status, place="autoloop/engine"):
        """unit_passes() when `docker run` ends so, and what it ran."""
        ran = []

        def run(command, **options):
            ran.append(command)
            if command[:2] == ["docker", "run"]:
                if isinstance(status, Exception):
                    raise status
                return subprocess.CompletedProcess(command, status)
            if "add" in command:
                (Path(command[-2]) / place).mkdir(parents=True)
            return subprocess.CompletedProcess(command, 0)
        with patch.object(subprocess, "run", side_effect=run):
            try:
                return hidden.eval_edits.unit_passes(
                    self.UNIT, {"a": "good"}, "x"), ran
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                return type(error).__name__, ran

    def test_the_test_goes_beside_the_scripts_of_its_base(self):
        for place in ("autoloop/engine", ".claude/automation"):
            _, ran = self.unit(0, place)
            self.assertIn(f"/tree/{place}", ran[1])

    def test_only_docker_can_fail_without_an_answer(self):
        for status, result in (
                (0, True), (1, False), (125, "RuntimeError"),
                (137, "RuntimeError"),
                (subprocess.TimeoutExpired("docker", 1), "TimeoutExpired")):
            found, ran = self.unit(status)
            self.assertEqual(found, result, status)
            _, run, remove, tree = ran
            # Whatever happens, no container and no checkout is left.
            self.assertEqual(remove, ["docker", "rm", "--force",
                                      run[run.index("--name") + 1]])
            self.assertIn("remove", tree)

    @unittest.skipUnless(shutil.which("timeout"), "macOS has no timeout")
    def test_code_that_hangs_or_ends_python_has_failed(self):
        # The container's own command, with the timeout and the shell that
        # are here, on a stand-in for Python.
        _, ran = self.unit(0)
        command = ran[1][ran[1].index("-c") + 1:]
        with tempfile.TemporaryDirectory() as folder:
            python = Path(folder) / "python"
            for code, status in (("exit 0", 0), ("exit 1", 1), ("exit 3", 1),
                                 ("exit 125", 1), ("kill -9 $$", 1),
                                 ("exec sleep 60", 1)):
                python.write_text(f"#!/bin/sh\n{code}\n")
                python.chmod(0o755)
                self.assertEqual(subprocess.run(
                    ["/bin/sh", "-c", command[0].replace(
                        "/usr/bin/python3", str(python)), "sh", "0.5",
                     *command[3:]], check=False, timeout=30,
                    stderr=subprocess.DEVNULL).returncode, status, code)


HOME = "Amadeus-cyf/private"


def outputs(text):
    """[(name, value)] as GitHub reads a step's output file."""
    found, lines = [], text.split("\n")
    while lines[:-1]:
        name, sign, end = re.fullmatch(r"([^=<]+)(<<|=)(.*)",
                                       lines.pop(0)).groups()
        if sign == "=":
            found.append((name, end))
            continue
        value = lines[:lines.index(end)]
        del lines[:len(value) + 1]
        found.append((name, "\n".join(value)))
    return found


class Github:
    """The calls that exposed() makes."""

    def __init__(self, private=True, logins=("amadeus-cyf",)):
        self.private, self.logins = private, logins

    def get(self, path):
        assert path == f"repos/{HOME}", path
        return {"private": self.private}

    def get_all(self, path):
        assert path == f"repos/{HOME}/collaborators", path
        return [{"login": login} for login in self.logins]


class Tasks(unittest.TestCase):
    """With a folder of tasks, made from the public ones."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.tasks = self.root / "tasks"
        for name, value in (("TASKS", self.tasks),):
            changed = patch.object(hidden, name, value)
            changed.start()
            self.addCleanup(changed.stop)
        changed = patch.dict(os.environ, {"GITHUB_REPOSITORY": HOME})
        changed.start()
        self.addCleanup(changed.stop)

    def take(self, root, agent, name, source, **fields):
        """A public task under another name."""
        path = write.folder_of(root, agent, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        source = PROJECT / source
        if agent != "review":
            path.write_text(json.dumps(dict(
                json.loads(source.read_text()), **fields)))
            return
        shutil.copytree(source, path)
        task = json.loads((path / "task.json").read_text())
        (path / "task.json").write_text(json.dumps(dict(
            task, same="a.py: x", other="a.py: y", **fields)))


class ExposedTest(Tasks):
    def test_nothing_is_posted_on_tasks_that_a_session_may_have_seen(self):
        self.take(self.tasks, "fix", "one-task", FIX)
        self.assertIn("not written here", hidden.exposed(Github()))
        stamp = self.tasks / "written.json"
        stamp.write_text(json.dumps(hidden.written(HOME)))
        self.assertIsNone(hidden.exposed(Github()))
        self.assertIn("public", hidden.exposed(Github(private=False)))
        self.assertIn("another account", hidden.exposed(
            Github(logins=("Amadeus-cyf", "someone"))))
        stamp.write_text(json.dumps(hidden.written("Amadeus-cyf/other")))
        self.assertIn("not written here", hidden.exposed(Github()))
        stamp.write_text(json.dumps(hidden.written(HOME)))
        self.take(self.tasks, "fix", "one-more", FIX)
        self.assertIn("changed since", hidden.exposed(Github()))

    def test_a_round_that_would_post_does_not_start(self):
        with patch.object(hidden, "exposed", return_value="x"), \
                patch.object(hidden, "Rest"), \
                patch.object(hidden, "improvement") as asked:
            arguments = ["plan", "--results", str(self.root), "--into",
                         str(self.root / "plan")]
            with patch.dict(os.environ, {"POST": "on"}), \
                    self.assertRaisesRegex(SystemExit, "POST is on, but x"):
                hidden.main(arguments)
            asked.assert_not_called()
            asked.return_value = None
            with patch.dict(os.environ, {"POST": ""}):
                self.assertEqual(hidden.main(arguments), 0)


def git(folder, *command):
    return subprocess.run(
        ["git", "-C", str(folder), "-c", "user.name=x", "-c", "user.email=x",
         "-c", "commit.gpgsign=false", *command],
        check=True, capture_output=True, text=True).stdout.strip()


class BaseTest(unittest.TestCase):
    def test_only_a_commit_of_main_is_a_base(self):
        with tempfile.TemporaryDirectory() as folder:
            def commit(name):
                git(folder, "commit", "--quiet", "--allow-empty", "-m", name)
                return git(folder, "rev-parse", "HEAD")
            git(folder, "init", "--quiet", "--initial-branch=main")
            first, second = commit("first"), commit("second")
            git(folder, "checkout", "--quiet", "-b", "other", first)
            branch = commit("branch")
            git(folder, "checkout", "--quiet", "main")
            with patch.object(hidden, "PUBLIC", Path(folder)):
                for base, found in ((first, True), (second, True),
                                    (branch, False), ("f" * 40, False)):
                    self.assertIs(hidden.of_main(base), found, base)


class WriteTest(Tasks):
    def setUp(self):
        super().setUp()
        # CI's clone is shallow: it has the tasks' bases, but not the history
        # that makes them main's. BaseTest checks that part there too.
        if git(hidden.PUBLIC, "rev-parse",
               "--is-shallow-repository") != "false":
            changed = patch.object(hidden, "of_main", self.is_a_commit)
            changed.start()
            self.addCleanup(changed.stop)

    @staticmethod
    def is_a_commit(base):
        return subprocess.run(
            ["git", "cat-file", "-e", f"{base}^{{commit}}"],
            cwd=hidden.PUBLIC, capture_output=True,
            check=False).returncode == 0

    def test_a_stopped_writer_goes_on_from_what_it_wrote(self):
        new = self.root / "new"
        for agent, source in (("review", REVIEW), ("fix", FIX),
                              ("research", FIX)):
            self.assertEqual(write.begun(agent, new), "")
            for name in ("one-task", "two-tasks"):
                self.take(new, agent, name, source)
            self.assertIn(f"`{new}/{agent}/` holds 2 of its tasks",
                          write.begun(agent, new))
        text = (write.hidden.PUBLIC /
                ".github/workflows/hidden-write.yml").read_text()
        steps = text.split("\n      - ")
        take = next(step for step in steps
                    if step.startswith("name: Take what an earlier"))
        put = next(step for step in steps if "upload-artifact" in step and
                   "name: written-" in step)
        self.assertIn("if: github.run_attempt > 1", take)
        # No artifact is fine. A failed download is not: it ends the job
        # before the agent, and then nothing replaces the earlier tasks.
        self.assertIn("pattern: written-${{ matrix.agent }}\n"
                      "          merge-multiple: true\n", take)
        self.assertNotIn("continue-on-error", take)
        self.assertIn("if: always() && steps.claude.outcome != 'skipped'",
                      put)
        self.assertIn("overwrite: true", put)
        # Nothing goes on without every writer, and every doubter.
        self.assertNotIn("!cancelled()", text)

    def notices(self):
        """The script of each step that tells of a usage limit, once every
        job that runs an agent is known to have one."""
        scripts = []
        for name in ("hidden-write", "hidden-check"):
            text = (hidden.PUBLIC / f".github/workflows/{name}.yml"
                    ).read_text()
            for job in re.split(r"\n(?=  [a-z]+:\n)", text):
                steps = job.count("uses: anthropics/claude-code-action@")
                said = re.findall(
                    r"- name: Say when a usage limit stopped it\n"
                    r"        if: failure\(\)\n.*?"
                    r"        run: \|\n((?: {10}[^\n]*\n)+)", job, re.DOTALL)
                self.assertEqual(len(said), steps, job[:40])
                scripts += said
        return scripts

    @unittest.skipUnless(shutil.which("jq") and shutil.which("bash"),
                         "the step needs jq and bash")
    def test_a_log_has_the_time_of_a_limit_and_nothing_else(self):
        scripts = self.notices()
        self.assertEqual(len(scripts), 5)
        self.assertEqual(len(set(scripts)), 1)
        path = self.root / "transcript.json"

        def said(text):
            path.write_text(text)
            return subprocess.run(
                ["bash", "-e", "-c", scripts[0]], check=True,
                capture_output=True, text=True,
                env=dict(os.environ, TRANSCRIPT=str(path))).stdout

        def limit(status="rejected", **more):
            return {"type": "rate_limit_event",
                    "rate_limit_info": {"status": status, **more}}
        notice = "::notice title=usage limit::"
        for events, wanted in (
                ([limit("allowed"), limit(resetsAt=1798102800), {}],
                 f"{notice}resets 2026-12-24 09:00 UTC\n"),
                ([limit()], f"{notice}reset unknown\n"),
                ([limit(resetsAt=0)], f"{notice}reset unknown\n"),
                ([limit(resetsAt="one-task")], ""),
                ([limit(resetsAt=1798102800), limit("allowed")], ""),
                ([{"type": "result", "result": "one-task"}], ""),
                ([], ""), ("one-task", "")):
            self.assertEqual(said(json.dumps(events)), wanted, events)
        self.assertEqual(said("{"), "")

    def test_the_brief_has_the_format_and_every_agent_a_question(self):
        for agent in hidden.AGENTS:
            out = self.root / f"output-{agent}"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}):
                write.main(["brief", "--agent", agent, "--count", "0"])
                write.main(["doubt", "--agent", agent, "--new", "x"])
            found = outputs(out.read_text())
            self.assertEqual([name for name, _ in found],
                             ["text", "schema", "model"] * 2)
            for name, value in found:
                if name == "schema":
                    self.assertNotIn("'", value)     # it is quoted in these
                    json.loads(value)
            texts = [value for name, value in found if name == "text"]
            for text in texts:
                self.assertIn(write.FORMATS[agent], text)
                self.assertNotRegex(text, r"\$[a-z]")
                self.assertIn(f"new-tasks/{agent}/", text)
            count = sum(write.COUNTS[agent].values())
            self.assertIn(f"Write {count} tasks", texts[0])
            for folder in write.PUBLIC_TASKS[agent]:
                self.assertTrue((PROJECT / folder).is_dir(), folder)
        self.assertLess(max(map(len, write.rules().values())), 1500)

    def test_a_script_finds_a_bad_task(self):
        new = self.root / "new"
        unit = {"test": "x", "run": "T.test_x"}
        for name, fields in (
                ("good-task", {}), ("no-brief", {"brief": ""}),
                ("same-lines", {"plant": json.loads(
                    (PROJECT / FIX).read_text())["plant"]}),
                ("no-base", {"base": "f" * 40}), ("two-graders",
                                                  {"unit": unit}),
                ("no-grader", {"checks": []}),
                ("odd-unit", {"checks": [], "unit": dict(unit, test=1)}),
                ("no-unit", {"checks": [], "unit": {}}),
                ("exact-task", {"checks": [], "exact": True}),
                ("unit-task", {"checks": [], "unit": unit}),
                ("BAD", {})):
            self.take(new, "fix", name, FIX, **dict(OWN, **fields))
        self.break_some(new / "fix")
        found = write.faults("fix", new)
        self.assertEqual({name for name, said in found.items() if not said},
                         {"good-task.json", "unit-task.json"})
        self.assertEqual(found["same-lines.json"],
                         ("it is like a public task", "expire-overflow"))
        for name in ("two-graders", "no-grader", "exact-task"):
            self.assertIn("either `checks` or `unit`",
                          found[f"{name}.json"][1])
        for name in ("odd-unit", "no-unit"):
            self.assertIn("as text", found[f"{name}.json"][1])
        self.assertEqual(write.faults("fix", self.root / "none"), {})
        self.assertEqual(write.main(["check", "--agent", "fix", "--new",
                                     str(new)]), 1)

    @staticmethod
    def break_some(folder):
        """What a model may leave beside its tasks."""
        for name, text in (("cut-short.json", "{"), ("list-task.json", "[]"),
                           ("notes.md", "x")):
            (folder / name).write_text(text)
        for name in ("__pycache__", "a-folder.json", "good-task"):
            (folder / name).mkdir()

    def test_a_change_applies_whatever_the_folder_it_is_checked_from(self):
        self.take(self.root / "new", "review", "moved-lines", REVIEW,
                  locations=[{"path": "server/commands/string.cpp",
                              "lines": [1, 1]}])
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.root)
        # It holds together, and only its text is known.
        self.assertEqual(write.faults("review", "new"), {
            "moved-lines": ("it is like a public task", "append-empty")})

    def test_a_copy_of_a_public_task_is_found_on_another_commit(self):
        for agent, folders in write.PUBLIC_TASKS.items():
            if agent not in hidden.AGENTS:      # eval_designs_test.py
                continue
            new, copies = self.root / f"new-{agent}", {}
            for folder in folders:
                for path in (PROJECT / folder).iterdir():
                    copies[f"copy-{path.stem}"[:30].rstrip("-")] = path.stem
                    self.take(new, agent, f"copy-{path.stem}"[:30].rstrip(
                        "-"), path, base=write.head())
            self.assertGreaterEqual(len(copies), 6)
            # Whether a change applies there is another question.
            with patch.object(hidden, "problems", return_value=[]):
                found = write.faults(agent, new)
            self.assertEqual({name.removesuffix(".json"): said
                              for name, said in found.items()}, {
                name: ("it is like a public task", public)
                for name, public in copies.items()})

    def test_what_makes_two_tasks_alike(self):
        def review_task(*lines, base="a", first=1):
            return {"base": base, "changed": set(lines), "locations": [
                {"path": "x", "lines": [first, first + 1]}]}
        public = review_task("one", "two", "three", "four")
        for other, found in (
                (review_task("one", "two", "x", "y", base="b"), True),
                # Two changes may share an idiom, or line numbers of two
                # commits.
                (review_task("one", "x", "y", "z", base="b"), False),
                (review_task("x", first=2), True),
                (review_task("x", first=9), False),
                (review_task(base="b"), False)):
            self.assertIs(write.alike("review", other, public), found, other)
        # The public tasks themselves are different ones.
        for agent in ("review", "fix"):
            tasks = write.public_tasks(agent)
            for name, task in tasks.items():
                self.assertEqual([other for other in tasks if write.alike(
                    agent, task, tasks[other])], [name])

    def vet(self, agent, new, **ran):
        """The log of vet(), when the graders say `ran`."""
        with patch.object(write.eval_edits, "image"), \
                patch.object(hidden.eval_edits, "checkout"), \
                patch.object(write.eval_edits, "replies",
                             side_effect=ran.get("replies")), \
                patch.object(hidden.eval_edits, "unit_passes",
                             side_effect=ran.get("unit_passes")), \
                patch.object(hidden, "summary") as said:
            write.main(["vet", "--agent", agent, "--new", str(new),
                        "--source", "x"])
        return "\n".join(call.args[0] for call in said.call_args_list)

    def test_vetting_drops_what_cannot_be_read_and_keeps_the_rest(self):
        new = self.root / "new"
        self.take(new, "fix", "good-task", FIX, **OWN)
        self.take(new, "fix", "exact-task", FIX,
                  **dict(OWN, checks=[], exact=True))
        self.take(new, "fix", "secret-key", FIX, **dict(OWN, checks=[
            {"send": ["GET", "secret-key"], "is": "x", "has": "x"}]))
        self.break_some(new / "fix")
        text = self.vet("fix", new, replies=lambda *_: "passed")
        self.assertEqual([path.name for path in (new / "fix").iterdir()],
                         ["good-task.json"])
        # A log has the kinds of fault, and nothing of a task.
        self.assertEqual(text.split("\n")[0], "fix: 9 written, 1 hold.")
        self.assertEqual(sorted(text.split("\n")[1:]), [
            "- 2 dropped: it cannot be read",
            "- 2 dropped: it does not hold together",
            "- 4 dropped: it is no task"])

        self.take(new, "review", "same-task", REVIEW)
        (new / "review/loose.diff").write_text("x")
        (new / "review/no-files").mkdir()
        self.assertIn("review: 3 written, 0 hold.", self.vet("review", new))
        self.assertEqual(list((new / "review").iterdir()), [])

    def test_vetting_drops_what_does_not_tell(self):
        new, plant = self.root / "new", [{
            "path": "CMakeLists.txt", "before": "", "after": ""}]
        graders = {     # what the broken files give, and the good ones
            "tells-both": ("failed", "passed"),
            "passes-broken": ("passed", "passed"),
            "refuses-good": ("failed", "failed"),
            "builds-nothing": ("unconfigured", "passed"),
            "docker-fails": (RuntimeError("x"), "passed"),
            "wrong-point": (None, "passed"),
            "wrong-checks": (None, "failed")}
        for kind, names in (("checks", graders), ("unit", (
                "tells-both", "passes-broken", "refuses-good",
                "wrong-point", "wrong-checks"))):
            for name in names:
                self.take(new, "fix", f"{name}-{kind}", FIX, **dict(
                    OWN, **({} if kind == "checks" else {
                        "checks": [], "unit": {"test": "x", "run": "T.t"}})))

        def answer(case, files, _):
            found = graders[case["name"].rpartition("-")[0]][files == "good"]
            if isinstance(found, Exception):
                raise found
            self.assertIsNotNone(found, "nothing is planted there")
            return found

        def loaded(agent, root):
            return {name: dict(case, plant=[] if "wrong" in name else plant)
                    for name, case in tasks_of(agent, root).items()}
        tasks_of = hidden.tasks_of
        found = write.faults("fix", new)
        self.assertEqual(set(found.values()), {None})
        with patch.object(write, "faults", return_value=found), \
                patch.object(hidden, "tasks_of", side_effect=loaded), \
                patch.object(write.eval_edits, "planted",
                             return_value="broken"), \
                patch.object(write.eval_edits, "original",
                             return_value="good"):
            text = self.vet("fix", new, replies=answer, unit_passes=(
                lambda *arguments: answer(*arguments) == "passed"))
        self.assertIn("12 written, 4 hold", text)
        self.assertIn("8 dropped: its grader does not tell", text)
        self.assertEqual(sorted(hidden.tasks_of("fix", new)), [
            "tells-both-checks", "tells-both-unit", "wrong-point-checks",
            "wrong-point-unit"])

    def keep(self, verdict="right", ran=True, least=1, results=""):
        for agent, source in (("review", REVIEW), ("fix", FIX),
                              ("research", FIX)):
            root = self.root / "written" / agent
            for name in ("one-task", "other-task"):
                if not write.folder_of(root, agent, name).exists():
                    self.take(root, agent, name, source)
            answers = self.root / "answers" / agent
            answers.mkdir(parents=True, exist_ok=True)
            (answers / eval_transcript.FILE).write_text(json.dumps([
                {"message": {"content": [
                    {"type": "tool_use", "id": "1", "name": "Bash",
                     "input": {"command": "go"}}]}},
                {"message": {"content": [
                    {"type": "tool_result", "tool_use_id": "1",
                     "content": "it is so" if ran else ""}]}},
                {"type": "result", "structured_output": {"answers": [
                    {"name": "one-task", "verdict": verdict, "command": "go",
                     "output": "it is so", "why": "x"},
                    {"name": "other-task", "verdict": "right",
                     "command": "never ran", "output": "it",
                     "why": "x"}]}}]))
        write.main(["keep", "--written", str(self.root / "written"),
                    "--answers", str(self.root / "answers"), "--least",
                    str(least), "--results", results])

    def test_only_proven_tasks_are_kept_and_the_earlier_ones_go(self):
        self.take(self.tasks, "fix", "seen-before", FIX)
        for change in ({"verdict": "wrong"}, {"ran": False}, {"least": 2}):
            with self.assertRaisesRegex(SystemExit, "Too few tasks for "
                                                    "review, fix, research"):
                self.keep(**change)
            self.assertEqual(list(hidden.tasks_of("fix")), ["seen-before"])
        # A job that did not get to its end left nothing.
        none = str(self.root / "none")
        with self.assertRaisesRegex(SystemExit, "Too few"):
            write.main(["keep", "--written", none, "--answers", none])
        self.keep()
        for agent in hidden.AGENTS:
            self.assertEqual(list(hidden.tasks_of(agent)), ["one-task"])
        self.assertIsNone(hidden.exposed(Github()))

    def test_a_stopped_doubter_goes_on_from_what_it_answered(self):
        new, run = self.root / "new", self.root / "run"
        earlier, at = self.root / "earlier", os.getcwd()
        self.addCleanup(os.chdir, at)
        for name in ("one-task", "changed-task", "open-task"):
            self.take(new, "fix", name, FIX)
        row = {"verdict": "right", "command": "go", "output": "it is so",
               "why": "x"}

        def attempt(number, *arguments):
            """The brief of an attempt in a checkout of its own."""
            checkout, out = self.root / f"at-{number}", self.root / "out"
            checkout.mkdir()
            os.chdir(checkout)
            out.write_text("")
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}):
                write.main(["doubt", "--agent", "fix", "--new", str(new),
                            *arguments])
            os.chdir(at)
            return checkout, dict(outputs(out.read_text()))["text"]

        def ended(into, said, report):
            into.mkdir(exist_ok=True)
            (into / eval_transcript.FILE).write_text(json.dumps([
                {"message": {"content": [
                    {"type": "tool_use", "id": "1", "name": "Bash",
                     "input": {"command": said}}]}},
                {"message": {"content": [
                    {"type": "tool_result", "tool_use_id": "1",
                     "content": "it is so"}]}},
                {"type": "result", "structured_output": report}]))

        checkout, text = attempt(1, "--run", str(run), "--earlier",
                                 str(earlier))
        self.assertNotIn("An earlier attempt", text)
        for name in ("one-task", "changed-task"):
            (checkout / "verdicts" / f"{name}.json").write_text(
                json.dumps(row))
        ended(run, "go", None)                   # the limit: no report
        # An answer that the transcript does not show is asked for again,
        # as are all when the job was cut off and left no transcript.
        (checkout / "verdicts" / "open-task.json").write_text(
            json.dumps(dict(row, command="never ran")))
        shutil.copytree(checkout / "verdicts", run / "verdicts")
        run.rename(earlier)
        cut_off = self.root / "cut-off"
        shutil.copytree(earlier, cut_off)
        (cut_off / eval_transcript.FILE).unlink()
        checkout, text = attempt("cut-off", "--run", str(self.root / "none"),
                                 "--earlier", str(cut_off))
        self.assertNotIn("holds its answers", " ".join(text.split()))
        self.assertEqual(list((checkout / "verdicts").iterdir()), [])
        # A report that corrects a file is what is kept: a rerun of a job
        # that had got to its end.
        reported, shown = self.root / "reported", dict(row, name="open-task")
        shutil.copytree(earlier, reported)
        ended(reported, "go", {"answers": [shown]})
        checkout, _ = attempt("reported", "--run", str(self.root / "on"),
                              "--earlier", str(reported))
        shutil.copytree(checkout / "verdicts", self.root / "on/verdicts")
        self.assertIn("open-task", write.believed(self.root / "on",
                                                  ["one-task", "open-task"]))
        # One of its tasks was written again since.
        path = write.folder_of(new, "fix", "changed-task")
        path.write_text(json.dumps(dict(json.loads(path.read_text()),
                                        about="Another")))
        checkout, text = attempt(2, "--run", str(run), "--earlier",
                                 str(earlier))
        self.assertIn("`verdicts/` holds its answers to 1 of the tasks",
                      " ".join(text.split()))
        self.assertNotIn("one-task", text)
        self.assertEqual([file.name for file in
                          (checkout / "verdicts").iterdir()],
                         ["one-task.json"])
        ended(run, "look", {"answers": [
            dict(row, name="open-task", command="look"),
            dict(row, name="changed-task", command="never ran")]})
        shutil.copytree(checkout / "verdicts", run / "verdicts")
        names = ["one-task", "changed-task", "open-task"]
        self.assertEqual(write.believed(run, names),
                         ["one-task", "open-task"])
        # The first attempt's transcript is what proves its answer.
        shutil.rmtree(run / "earlier")
        self.assertEqual(write.believed(run, names), ["open-task"])

    def test_the_doubters_job_keeps_its_answers(self):
        text = (hidden.PUBLIC / ".github/workflows/hidden-write.yml"
                ).read_text()
        job = text.split("\n  doubt:\n")[1].split("\n  keep:\n")[0]
        steps = job.split("\n      - ")

        def step(start):
            return next(one for one in steps if start in one)
        take = step("name: Take what an earlier attempt answered")
        self.assertIn("if: github.run_attempt > 1", take)
        self.assertIn("pattern: doubt-${{ matrix.agent }}\n", take)
        self.assertNotIn("continue-on-error", take)
        self.assertIn('--run "${RUNNER_TEMP}/run" --earlier '
                      '"${RUNNER_TEMP}/earlier"', step("Write the brief"))
        self.assertIn(f"cp -R {write.VERDICTS} ", step("Keep the transcript"))
        self.assertIn("steps.claude.outcome != 'skipped'",
                      step("name: doubt-"))

    def note(self):
        (self.tasks / "written.json").write_text(json.dumps(
            hidden.written(HOME)))

    def caught(self, folder, agent="fix", count="passed", **catches):
        """Results in which each task was seen to catch changes that failed:
        for each, how often it was wrong in the three runs of every one."""
        cases = hidden.cases_of(agent)
        for number in range(max(map(len, catches.values()))):
            for key, runs in ((f"main{number}", 6), (f"bad{number}", 3)):
                more = {"against": f"{agent}-main{number}",
                        "cases": cases} if runs == 3 else {}
                Path(folder, f"{agent}-{key}.json").write_text(json.dumps(
                    dict(more, rounds=runs, attempts={name: [{
                        count: not more or number >= len(wrong) or
                        index >= wrong[number], "time": "2026-12-01"}
                        for index in range(runs)]
                        for name, wrong in catches.items()})))

    def fixes(self, *names):
        for name in names:
            self.take(self.tasks, "fix", name, FIX, **dict(
                OWN, brief=f"{name}: " + OWN["brief"]))
        self.note()

    def test_a_task_that_caught_a_change_stays(self):
        with tempfile.TemporaryDirectory() as results:
            # The names sort against the order that is expected.
            catches = {"a-caught-twice": (2, 3), "b-clearly": (3,),
                       "c-less": (2,), "d-less": (2,), "e-less": (2,),
                       "f-less": (2,), "g-never": ()}
            self.fixes(*catches)
            self.caught(results, **catches)
            self.assertEqual(write.stays("fix", ""), [])
            self.assertEqual(write.stays("research", results), [])
            stay = write.stays("fix", results)
            self.assertEqual(stay, ["a-caught-twice", "b-clearly", "f-less",
                                    "e-less", "d-less"])
            self.assertEqual(len(stay), write.MOST_STAY)
            # The writer learns the number, and no log has a name.
            with patch.object(hidden, "output") as output, patch.object(
                    hidden, "summary") as said:
                write.main(["staying", "--results", results])
                self.assertEqual(json.loads(output.call_args.args[1]), {
                    "review": {}, "fix": {"task": 5}, "research": {}})
                self.assertIn("5 fix", str(said.call_args_list))
                self.assertNotIn("less", str(said.call_args_list))
                write.main(["staying", "--results", ""])
                self.assertEqual(json.loads(output.call_args.args[1])["fix"],
                                 {})
            # A new task like one that stays goes, whatever its name, and
            # some new one has to be left.
            with self.assertRaisesRegex(SystemExit, "Too few tasks for fix:"):
                self.take(self.root / "written/fix", "fix", "one-task", FIX,
                          **dict(OWN, brief="b-clearly: " + OWN["brief"]))
                self.keep(results=results)
            self.assertEqual(sorted(hidden.tasks_of("fix")), sorted(catches))
            self.take(self.root / "written/fix", "fix", "one-task", FIX)
            before = {name: (self.tasks / f"fix/{name}.json").read_text()
                      for name in stay}
            self.keep(results=results)
            self.assertEqual(sorted(hidden.tasks_of("fix")),
                             sorted([*stay, "one-task"]))
            self.assertEqual(before, {
                name: (self.tasks / f"fix/{name}.json").read_text()
                for name in stay})
            self.assertEqual(list(hidden.tasks_of("research")), ["one-task"])
            self.assertIsNone(hidden.exposed(Github()))

    def test_a_task_that_someone_may_have_seen_does_not_stay(self):
        with tempfile.TemporaryDirectory() as results:
            self.fixes("by-hand")
            self.caught(results, **{"by-hand": (3,)})
            self.assertEqual(write.stays("fix", results), ["by-hand"])
            note = self.tasks / "written.json"
            for text in (None, json.dumps(hidden.written("other/home")),
                         json.dumps({"repository": HOME, "tasks": {}})):
                note.unlink() if text is None else note.write_text(text)
                self.assertIsNotNone(hidden.exposed(Github()))
                self.assertEqual(write.stays("fix", results), [])
            self.keep(results=results)
        self.assertEqual(list(hidden.tasks_of("fix")), ["one-task"])
        self.assertIsNone(hidden.exposed(Github()))

    def test_a_task_that_no_longer_holds_does_not_stay(self):
        with tempfile.TemporaryDirectory() as results:
            self.fixes("caught-a", "caught-b")
            self.caught(results, **{"caught-a": (3,), "caught-b": (3,)})
            with patch.object(write, "faults", return_value={
                    "caught-a.json": ("it is like a public task", ""),
                    "caught-b.json": None}):
                self.assertEqual(write.stays("fix", results), ["caught-b"])
                self.keep(results=results)
        self.assertEqual(sorted(hidden.tasks_of("fix")),
                         ["caught-b", "one-task"])

    def test_a_damaged_earlier_task_stops_no_rewrite(self):
        for damaged, content in (
                ("fix/old-task.json", b"{"), ("fix/old-task.json", b"\xff"),
                ("review/old-task/task.json", b"{"),
                ("review/old-task/base", b"{"),
                ("review/old-task/change.diff", b"+\xe9\n")):
            with self.subTest(damaged, content=content):
                shutil.rmtree(self.root / "written", ignore_errors=True)
                (self.tasks / damaged).parent.mkdir(parents=True,
                                                    exist_ok=True)
                (self.tasks / damaged).write_bytes(content)
                self.note()
                self.keep(results=str(self.root))
                for agent in hidden.AGENTS:
                    self.assertEqual(list(hidden.tasks_of(agent)),
                                     ["one-task"])

    def test_a_review_of_each_kind_stays(self):
        for name, source in (("bug-stays", REVIEW),
                             ("clean-stays", CLEAN_REVIEW)):
            self.take(self.tasks, "review", name, source)
        self.note()
        before = hidden.cases_of("review")
        written = self.root / "written/review"
        # One is like the bug that stays, one has the clean change's name.
        self.take(written, "review", "one-task", REVIEW)
        self.take(written, "review", "clean-stays",
                  "review-fix/eval/review-tasks/clean-append-tests")
        self.take(written, "review", "new-task",
                  "review-fix/eval/review-tasks/list-range")
        both = {"bug-stays": [(1.0, "t")], "clean-stays": [(1.0, "t")]}
        with patch.object(write, "faults", return_value={}), patch.object(
                hidden, "catches", side_effect=lambda results, agent, cases:
                both if agent == "review" else {}), patch.object(
                    write, "believed", side_effect=lambda folder, names:
                    list(names)), patch.object(write, "LEAST", {
                        "review": {"bug": 2, "clean": 1}, "fix": {"task": 1},
                        "research": {"task": 1}}):
            with patch.object(hidden, "output") as output:
                write.main(["staying", "--results", "some"])
            self.assertEqual(json.loads(output.call_args.args[1])["review"],
                             {"bug": 1, "clean": 1})
            self.keep(least=0, results="some")
        after = hidden.cases_of("review")
        self.assertEqual(sorted(after), ["bug-stays", "clean-stays",
                                         "new-task"])
        for name in both:
            self.assertEqual(after[name], before[name])

    def test_the_writer_makes_fewer_of_the_kind_that_stays(self):
        def text(*more):
            with patch.object(hidden, "output") as output:
                write.main(["brief", "--agent", *more])
            return output.call_args_list[0].args[1]

        self.assertEqual(text("fix", "--kept", '{"task": 5}'),
                         text("fix", "--count", "7"))
        plain = text("review")
        self.assertIn("Write 24 tasks", plain)
        self.assertNotIn("the shares above do not hold", plain)
        self.assertEqual(text("review", "--kept", "{}"), plain)
        said = text("review", "--kept", '{"bug": 5}')
        self.assertIn("Write 19 tasks", said)
        self.assertIn("19, write 11 with the truth `bug` and 8 with the "
                      "truth `clean`.", " ".join(said.split()))

    def test_reviews_need_enough_of_both_answers(self):
        self.assertEqual({agent: set(least) for agent, least in
                          write.LEAST.items()}, {
            "review": {"bug", "clean"}, "fix": {"task"},
            "research": {"task"}})
        with patch.object(write, "LEAST", {
                "review": {"bug": 1, "clean": 1}, "fix": {"task": 1},
                "research": {"task": 1}}):
            with self.assertRaisesRegex(SystemExit, "Too few tasks for "
                                                    "review: "):
                self.keep(least=0)
        with patch.object(write, "LEAST", {
                "review": {"clean": 1}, "fix": {"task": 1},
                "research": {"task": 1}}):
            root = self.root / "written/review"
            shutil.rmtree(root / "review/one-task")
            self.take(root, "review", "one-task", CLEAN_REVIEW)
            self.keep(least=0)
        self.assertEqual(list(hidden.tasks_of("review")), ["one-task"])

    def test_a_log_names_no_task(self):
        with patch.object(hidden, "summary") as said:
            self.keep()
        text = " ".join(str(call) for call in said.call_args_list)
        self.assertIn("2 held, 1 of them new and proven, 0 earlier stay; "
                      "task: 1 in all, 1 needed", text)
        self.assertNotIn("one-task", text)


class TranscriptTest(unittest.TestCase):
    CALLS = [("cd build && run it", "one line\nit is  wrong\n"),
             ("run that", "fine")]

    def test_a_command_counts_when_it_ran_and_printed_that(self):
        def ran(command, output):
            return eval_transcript.ran(
                {"command": command, "output": output}, self.CALLS)
        self.assertTrue(ran("run it", "it is wrong"))
        self.assertTrue(ran("run  it", "…\none line"))
        for command, output in (
                ("run it", " "), ("run it", "fine"), ("run it", "it"),
                ("run it", "it was wrong"), ("run that", "it is wrong"),
                (" ", "it is wrong"), ("run nothing", "it is wrong")):
            self.assertFalse(ran(command, output), (command, output))

    def test_a_transcripts_commands(self):
        def call(number, name="Bash"):
            return {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "x"},
                {"type": "tool_use", "id": number, "name": name,
                 "input": {"command": f"run {number}"}}]}}

        def result(number, content):
            return {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": number,
                 "content": content}]}}
        self.assertEqual(eval_transcript.commands([
            {"type": "system"}, call(1), call(2, "Read"), call(3), None,
            {"type": "system", "subtype": "permission_denied",
             "message": "not allowed"},
            {"type": "user", "message": {"content": ["y", None]}},
            result(3, [{"type": "text", "text": "b"}]), result(2, "no"),
            result(1, "a"), {"type": "user", "message": {"content": "y"}},
            {"type": "result"}]), [("run 3", "b"), ("run 1", "a")])
        self.assertEqual(eval_transcript.commands(None), [])

    def test_the_report_is_the_results(self):
        self.assertEqual(eval_transcript.report([
            {"type": "result", "structured_output": {"a": 1}}, None,
            {"type": "result", "structured_output": {"a": 2}},
            {"type": "system"}]), {"a": 2})
        for events in (None, [], {}, [{"type": "user"}],
                       [{"type": "result", "is_error": True}]):
            self.assertIsNone(eval_transcript.report(events), events)


class PinnedTest(unittest.TestCase):
    """The scripts from the commit that the owner named, and main's content
    from another checkout (HIDDEN_MAIN)."""

    # What the scripts, run as in the workflows, take from main.
    ASK = """\
import json, sys
sys.path.insert(0, sys.argv[1])
import eval_hidden as hidden
import eval_hidden_write as write
print(json.dumps({
    "definition": hidden.definition("HEAD", "fix"),
    "model": hidden.models.live(str(hidden.PUBLIC)),
    "head": write.head(), "of_main": hidden.of_main(write.head()),
    "public": sorted(write.public_tasks("fix")),
    "script": write.script(), "behind": hidden.behind()}))
"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.main = Path(folder.name).resolve() / "main"
        for name in ("autoloop", ".github/workflows", "scripts"):
            shutil.copytree(hidden.OWN / name, self.main / name,
                            ignore=shutil.ignore_patterns("__pycache__",
                                                          "eval"))
        tasks = self.main / hidden.loop_paths.PROJECT_PATH / FIX
        tasks.parent.mkdir(parents=True)
        shutil.copy(PROJECT / FIX, tasks.with_name("only-on-main.json"))
        self.definition = self.main / ".claude/agents/auto-fix.md"
        self.definition.parent.mkdir(parents=True)
        self.definition.write_text("You are main's.\n")
        (self.main / hidden.models.FILE).write_text(
            '{"claude": "claude-opus-9-9"}\n')
        self.git("init", "--quiet")
        self.git("add", "--all")
        self.git("-c", "user.name=a", "-c", "user.email=a@b", "commit",
                 "--quiet", "--no-verify", "--message", "main")

    def git(self, *command):
        return subprocess.run(["git", *command], cwd=self.main, check=True,
                              capture_output=True, text=True).stdout.strip()

    def ask(self, **env):
        done = subprocess.run(
            [sys.executable, "-B", "-c", self.ASK, str(hidden.AUTOMATION)],
            env={**{name: value for name, value in os.environ.items()
                    if name != "HIDDEN_MAIN"}, **env},
            capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_main_says_what_is_judged_and_the_pin_what_runs(self):
        said = self.ask(HIDDEN_MAIN=str(self.main))
        self.assertEqual(said, {
            "definition": "You are main's.\n", "model": "claude-opus-9-9",
            "head": self.git("rev-parse", "HEAD"), "of_main": True,
            "public": ["only-on-main"], "behind": [],
            "script": f"HIDDEN_MAIN={self.main} python3 "
                      f"{hidden.AUTOMATION / 'eval_hidden_write.py'}"})

    def test_the_owner_hears_what_waits_for_a_newer_commit(self):
        changed = ["autoloop/engine/eval_edits.py", *hidden.BESIDE]
        for name in changed:
            with open(self.main / name, "a", encoding="utf-8") as file:
                file.write("# changed\n")
        gone = "autoloop/engine/review-fix/review_step.py"
        (self.main / gone).unlink()
        # What the check does not run needs no look.
        with open(self.main / "autoloop/engine/coordinator.py", "a",
                  encoding="utf-8") as file:
            file.write("# changed\n")
        self.assertEqual(self.ask(HIDDEN_MAIN=str(self.main))["behind"],
                         sorted([*changed, gone]))
        with patch.object(hidden, "summary") as said, \
                patch.object(hidden, "behind", return_value=["a.py"]):
            hidden.say_behind()
            self.assertIn("`a.py`", said.call_args.args[0])
            hidden.behind.return_value = []
            hidden.say_behind()
            said.assert_called_once()

    def test_each_check_and_each_rewrite_says_it(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(hidden, "say_behind") as said, \
                patch.object(hidden, "TASKS", Path(folder)), \
                patch.object(hidden, "improvement", return_value=None), \
                patch.object(hidden, "summary"), \
                patch.dict(os.environ, POST="", GITHUB_OUTPUT=""):
            hidden.main(["plan", "--results", folder, "--into", folder])
            said.assert_called_once()
            write.main(["staying"])
            self.assertEqual(said.call_count, 2)

    def test_without_a_pin_all_is_in_one_checkout(self):
        said = self.ask()
        self.assertEqual(said["behind"], [])
        self.assertEqual(said["script"],
                         "python3 autoloop/engine/eval_hidden_write.py")
        self.assertIn(Path(FIX).stem, said["public"])


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        folder = hidden.PUBLIC / ".github/workflows"
        self.check, self.write = (
            (folder / f"hidden-{name}.yml").read_text()
            for name in ("check", "write"))

    def test_what_reads_the_tasks_comes_from_the_commit_the_owner_named(self):
        # A caller that names a commit gets that one's scripts, and no commit
        # at all ends the job in place of falling back on main.
        own = "${{ inputs.ref || job.workflow_sha || 'no commit' }}"
        for text, count in ((self.check, 4), (self.write, 5)):
            self.assertRegex(text, r"\n      ref:\n        description: .+\n"
                                   r"        type: string\n"
                                   r"        default: ''\n")
            pinned = 0
            for step in re.split(r"\n      - ", text):
                if "repository: Amadeus-cyf/erukv\n" not in step:
                    continue
                ref = re.search(r"\n          ref: (.*)\n", step)[1]
                path = re.search(r"\n          path: (.*)\n", step)
                if path and path[1] in ("pinned", "hidden/pinned"):
                    self.assertEqual(ref, own)
                    pinned += 1
                else:
                    self.assertIn(ref, ("main", "${{ matrix.base }}"))
            self.assertEqual(pinned, count)
            # Every script is one of those.
            lines = [line for line in text.split("\njobs:\n")[1].split("\n")
                     if re.search(r"(autoloop|scripts)/\S+\.(py|sh)", line)
                     and not line.lstrip().startswith("#")]
            self.assertGreater(len(lines), 0)
            for line in lines:
                for before in re.split(r"(?:autoloop|scripts)/[\w/-]+\."
                                       r"(?:py|sh)", line)[:-1]:
                    self.assertTrue(before.endswith("pinned/"), line)
        self.assertIn("\n  HIDDEN: pinned/autoloop/engine/eval_hidden.py\n",
                      self.check)
        self.assertIn("\n  HIDDEN_MAIN: ${{ github.workspace }}/public\n",
                      self.check)
        # A job that takes something of main's says where main is.
        for name, job in ((job.split(":")[0], job) for job in re.split(
                r"\n  (?=\w+:\n    name:)", self.write)[1:]):
            root = "" if name in ("write", "doubt") else "/public"
            self.assertIn("\n    env:\n      HIDDEN_MAIN: "
                          f"${{{{ github.workspace }}}}{root}\n", job, name)

    def test_the_owner_hears_of_all_that_runs_beside_the_tasks(self):
        # Python modules are found as they load, and the rest is in BESIDE.
        run = {path for text in (self.check, self.write)
               for path in re.findall(r"\bpinned/([\w./-]+\.\w+)", text)
               if not path.endswith(".py")}
        self.assertEqual(set(hidden.BESIDE), run | {
            ".github/workflows/hidden-check.yml",
            ".github/workflows/hidden-write.yml",
            write.CHECKER.relative_to(hidden.OWN).as_posix()})
        for name in hidden.BESIDE:
            self.assertTrue((hidden.OWN / name).is_file(), name)

    def test_the_jobs_that_read_tasks_have_the_history(self):
        # A task's files are read at its own commit, with `git show` in the
        # scripts' checkout (eval_edits.original). That commit may be older
        # than the pin, or newer, so a clone of depth 1 does not have it, and
        # every task for the fix and research agents would look broken.
        for text, names in ((self.check, ("plan", "grade")),
                            (self.write, ("stay", "write", "vet", "keep"))):
            jobs = {job.split(":")[0]: job for job in re.split(
                r"\n  (?=\w+:\n)", "\n" + text.split("\njobs:\n")[1])}
            for name in names:
                steps = [step for step in re.split(r"\n      - ", jobs[name])
                         if "repository: Amadeus-cyf/erukv\n" in step]
                self.assertEqual(len(steps), 2, name)
                for step in steps:
                    self.assertIn("\n          fetch-depth: 0\n", step, name)

    def test_only_a_repository_that_holds_the_tasks_starts_them(self):
        for text in (self.check, self.write):
            starts = text.split("\non:\n")[1].split("\npermissions: {}")[0]
            self.assertEqual(re.findall(r"^  (\w+):", starts, re.MULTILINE),
                             ["workflow_call"])

    def test_only_the_scripts_get_the_status_token(self):
        steps = re.split(r"\n      - ", self.check.split("\njobs:\n")[1])
        with_token = [step for step in steps if "STATUS_TOKEN" in step]
        self.assertEqual([step.split("\n")[0] for step in with_token],
                         ["name: Plan the round",
                          "name: Say what the results show"])
        for step in with_token:
            self.assertIn(
                f"          {hidden.project.STATUS_TOKEN}: ${{{{ secrets."
                f"{hidden.project.STATUS_TOKEN} || "
                "secrets.REDIS_SIMPLE_STATUS_TOKEN }}\n", step)
        # The caller passes one of the two names, whichever it has.
        declared = self.check.split("\n    secrets:\n")[1].split("\n\n")[0]
        for name in (hidden.project.STATUS_TOKEN,
                     "REDIS_SIMPLE_STATUS_TOKEN"):
            self.assertRegex(
                declared, rf"      {name}:\n +description: .+\n"
                          r" +required: false\b")

    def test_the_writers_reach_nothing_but_claude(self):
        jobs = re.split(r"\n  (?=\w+:\n    name:)", self.write)
        for name in ("write", "doubt"):
            text = next(job for job in jobs if job.startswith(f"{name}:"))
            self.assertLess(text.index("eval_sandbox.sh"),
                            text.index("claude-code-action@"))
            self.assertIn("path_to_claude_code_executable", text)
            self.assertNotIn("contents: write", text)
        for name in ("stay", "vet", "keep"):
            text = next(job for job in jobs if job.startswith(f"{name}:"))
            self.assertNotIn("secrets.", text)

    def test_the_writer_gets_the_number_that_stays(self):
        jobs = {job.split(":")[0]: job for job in re.split(
            r"\n  (?=\w+:\n    name:)", self.write)}
        for name in ("stay", "keep"):
            self.assertIn("archive origin/results", jobs[name])
            self.assertIn('--results "${RESULTS}"', jobs[name])
            # After a leak none may stay.
            self.assertIn("RESULTS: ${{ !inputs.fresh && 'results' || '' }}",
                          jobs[name])
        self.assertIn("kept: ${{ steps.stay.outputs.kept }}", jobs["stay"])
        self.assertIn("needs: stay\n", jobs["write"])
        self.assertIn("KEPT: ${{ toJSON(fromJSON(needs.stay.outputs.kept)"
                      "[matrix.agent]) }}", jobs["write"])
        self.assertIn('--kept "${KEPT}"', jobs["write"])

    def test_no_answer_goes_through_a_steps_environment(self):
        # GitHub prints `env:` in the log, which may name no task.
        self.assertNotIn("structured_output", self.write)
        self.assertNotIn("show_full_output", self.write)
        self.assertNotIn("display_report", self.write)

    def test_the_edits_graders_failing_to_start_ends_no_round(self):
        step = self.check.split("- name: Grade by script")[1]
        script = step.split("        run: |\n")[1].split("      - uses:")[0]
        with tempfile.TemporaryDirectory() as folder:
            for name in ("python3", "git"):
                path = Path(folder) / name
                path.write_text(
                    "#!/bin/sh\necho \"$*\" >> ran\n"
                    'case "$*" in *image*) exit 1;; esac\n')
                path.chmod(0o755)
            done = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", script], cwd=folder,
                env={"PATH": f"{folder}:{os.environ['PATH']}",
                     "EDITS": "[1]", "HIDDEN": "hidden.py"},
                capture_output=True, text=True, check=False)
            ran = (Path(folder) / "ran").read_text().split("\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("::warning::", done.stdout)
        self.assertTrue(ran[-2].startswith("hidden.py grade "), ran)

    def test_only_the_owner_changes_them(self):
        names = [".github/workflows/hidden-check.yml",
                 ".github/workflows/hidden-write.yml"]
        self.assertEqual(coordinator.protected_paths(names), names)
        self.assertEqual(hidden.improve_step.forbidden(
            [{"filename": f"autoloop/engine/{name}.py",
              "status": "modified"}
             for name in ("eval_hidden", "eval_hidden_write")]),
            ["autoloop/engine/eval_hidden.py",
             "autoloop/engine/eval_hidden_write.py"])


if __name__ == "__main__":
    unittest.main()

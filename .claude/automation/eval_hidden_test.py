"""Tests of the hidden check (eval_hidden.py) and of what writes its tasks."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import coordinator
import eval_hidden as hidden
import eval_hidden_write as write
import eval_transcript

FIX = "review-fix/eval/edit-tasks/expire-overflow.json"
REVIEW = "review-fix/eval/review-tasks/append-empty"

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

    def test_another_pull_request_is_none_of_its(self):
        self.assertIsNone(self.found(branch="auto/x"))
        self.assertIsNone(self.found(files=["CLAUDE.md"]))


class RoundTest(unittest.TestCase):
    def test_a_round_from_the_answers_to_what_is_kept(self):
        tasks = {"seen": dict(BUG), "vague": dict(BUG), "none": dict(CLEAN)}
        with tempfile.TemporaryDirectory() as folder, patch.object(
                hidden, "tasks_of", return_value=tasks), \
                patch.dict(os.environ, {"GITHUB_RUN_ID": "5"}):
            root = Path(folder)
            (root / "runs").mkdir()
            for name, findings in (
                    ("seen", review(point())),
                    ("vague", review(point(summary="something")))):
                (root / f"runs/review--{name}.json").write_text(
                    json.dumps(findings))
            plan = root / "plan.json"
            plan.write_text(json.dumps({"model": MODEL, "rounds": [{
                "agent": "review", "label": "main", "key": "review-1",
                "tasks": list(tasks)}]}))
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
                kept = hidden.load(folder, "review-1")
                self.assertEqual({name: len(rows) for name, rows in
                                  kept["attempts"].items()}, results)
            self.assertEqual(kept["rounds"], 2)
            self.assertTrue(kept["attempts"]["vague"][0]["caught"])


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
        source = hidden.AUTOMATION / source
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
            self.assertIn(f"Write {write.COUNTS[agent]} tasks", texts[0])
            for folder in write.PUBLIC_TASKS[agent]:
                self.assertTrue((hidden.AUTOMATION / folder).is_dir(), folder)
        self.assertLess(max(map(len, write.QUESTIONS.values())), 1500)

    def test_a_script_finds_a_bad_task(self):
        new = self.root / "new"
        for name, fields in (
                ("good-task", {"plant": [], "files": ["CMakeLists.txt"]}),
                ("no-brief", {"brief": ""}), ("same-lines", {}),
                ("no-base", {"base": "f" * 40}),
                ("BAD", {})):
            self.take(new, "fix", name, FIX, **fields)
        (new / "fix/not-json.json").write_text("x")
        found = write.faults("fix", new)
        self.assertIsNone(found["good-task"])
        self.assertIn("same lines", found["same-lines"])
        for name in ("no-brief", "no-base", "BAD", "not-json"):
            self.assertTrue(found[name], name)
        self.assertEqual(write.faults("fix", self.root / "none"), {})
        self.assertEqual(write.main(["check", "--agent", "fix", "--new",
                                     str(new)]), 1)

    def test_a_change_applies_whatever_the_folder_it_is_checked_from(self):
        self.take(self.root / "new", "review", "moved-lines", REVIEW,
                  locations=[{"path": "server/commands/string.cpp",
                              "lines": [1, 1]}])
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.root)
        self.assertEqual(write.faults("review", "new"),
                         {"moved-lines": None})

    def test_a_copy_of_a_public_review_task_is_found(self):
        new = self.root / "new"
        self.take(new, "review", "empty-write", REVIEW)
        self.assertIn("same lines", write.faults(
            "review", new)["empty-write"])

    def test_vetting_drops_what_does_not_tell(self):
        new, planted = self.root / "new", []
        for name in ("tells-both", "passes-broken", "refuses-good", "breaks"):
            self.take(new, "fix", name, FIX, about=name)
        self.take(new, "fix", "wrong-point", FIX, about="wrong-point",
                  plant=[], files=["CMakeLists.txt"])

        def grades(case, files, source):
            planted.append(case["name"])
            if case["name"] == "breaks":
                raise RuntimeError("its test is no test")
            return case["name"] == "passes-broken"
        with patch.object(write, "faults", return_value=dict.fromkeys((
                "tells-both", "passes-broken", "refuses-good", "breaks",
                "wrong-point"), None)), \
                patch.object(write, "grades", side_effect=grades), \
                patch.object(write, "checkout"), \
                patch.object(write.eval_edits, "image"), \
                patch.object(hidden, "grade_edit", side_effect=(
                    lambda case, answer, source:
                    case["name"] != "refuses-good")):
            with patch.object(hidden, "summary") as said:
                write.main(["vet", "--agent", "fix", "--new", str(new),
                            "--source", "x"])
        text = " ".join(str(call) for call in said.call_args_list)
        self.assertIn("5 written, 2 hold", text)
        self.assertIn("3 dropped: its grader does not tell", text)
        self.assertNotIn("passes-broken", text)
        self.assertEqual(sorted(hidden.tasks_of("fix", new)),
                         ["tells-both", "wrong-point"])
        self.assertNotIn("wrong-point", planted)

    def keep(self, verdict="right", ran=True, least=1):
        written, answers = self.root / "written", self.root / "answers"
        for agent, source in (("review", REVIEW), ("fix", FIX),
                              ("research", FIX)):
            for name in ("one-task", "other-task"):
                if not write.folder_of(written / agent, agent, name).exists():
                    self.take(written / agent, agent, name, source)
            (answers / agent).mkdir(parents=True, exist_ok=True)
            (answers / agent / "report.json").write_text(json.dumps({
                "answers": [
                    {"name": "one-task", "verdict": verdict, "command": "go",
                     "output": "it is so", "why": "x"},
                    {"name": "other-task", "verdict": "right",
                     "command": "never ran", "output": "it", "why": "x"}]}))
            (answers / agent / eval_transcript.FILE).write_text(
                json.dumps([
                    {"message": {"content": [
                        {"type": "tool_use", "id": "1", "name": "Bash",
                         "input": {"command": "go"}}]}},
                    {"message": {"content": [
                        {"type": "tool_result", "tool_use_id": "1",
                         "content": "it is so" if ran else ""}]}}]))
        write.main(["keep", "--written", str(written), "--answers",
                    str(answers), "--least", str(least)])

    def test_only_proven_tasks_are_kept_and_the_earlier_ones_go(self):
        self.take(self.tasks, "fix", "seen-before", FIX)
        for change in ({"verdict": "wrong"}, {"ran": False}, {"least": 2}):
            with self.assertRaisesRegex(SystemExit, "Too few tasks for "
                                                    "review, fix, research"):
                self.keep(**change)
            self.assertEqual(list(hidden.tasks_of("fix")), ["seen-before"])
        self.keep()
        for agent in hidden.AGENTS:
            self.assertEqual(list(hidden.tasks_of(agent)), ["one-task"])
        self.assertIsNone(hidden.exposed(Github()))

    def test_a_log_names_no_task(self):
        with patch.object(hidden, "summary") as said:
            self.keep()
        text = " ".join(str(call) for call in said.call_args_list)
        self.assertIn("2 held, 1 proven", text)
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
            {"type": "system"}, call(1), call(2, "Read"), call(3),
            result(3, [{"type": "text", "text": "b"}]), result(2, "no"),
            result(1, "a"), {"type": "user", "message": {"content": "y"}},
            {"type": "result"}]), [("run 3", "b"), ("run 1", "a")])
        self.assertEqual(eval_transcript.commands(None), [])


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        folder = hidden.PUBLIC / ".github/workflows"
        self.check, self.write = (
            (folder / f"hidden-{name}.yml").read_text()
            for name in ("check", "write"))

    def test_only_a_repository_that_holds_the_tasks_starts_them(self):
        for text in (self.check, self.write):
            starts = text.split("\non:\n")[1].split("\npermissions: {}")[0]
            self.assertEqual(re.findall(r"^  (\w+):", starts, re.MULTILINE),
                             ["workflow_call"])

    def test_the_writers_reach_nothing_but_claude(self):
        jobs = re.split(r"\n  (?=\w+:\n    name:)", self.write)
        for name in ("write", "doubt"):
            text = next(job for job in jobs if job.startswith(f"{name}:"))
            self.assertLess(text.index("eval_sandbox.sh"),
                            text.index("claude-code-action@"))
            self.assertIn("path_to_claude_code_executable", text)
            self.assertNotIn("contents: write", text)
        for name in ("vet", "keep"):
            text = next(job for job in jobs if job.startswith(f"{name}:"))
            self.assertNotIn("secrets.", text)

    def test_only_the_owner_changes_them(self):
        names = [".github/workflows/hidden-check.yml",
                 ".github/workflows/hidden-write.yml"]
        self.assertEqual(coordinator.protected_paths(names), names)
        self.assertEqual(hidden.improve_step.forbidden(
            [{"filename": f".claude/automation/{name}.py",
              "status": "modified"}
             for name in ("eval_hidden", "eval_hidden_write")]),
            [".claude/automation/eval_hidden.py",
             ".claude/automation/eval_hidden_write.py"])


if __name__ == "__main__":
    unittest.main()

"""Tests for eval_cases.py: the weekly evaluation tasks from real pull
requests."""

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
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eval_cases as cases
import eval_hidden_write as write
import eval_transcript

NOW = datetime.datetime(2026, 12, 28, 6, tzinfo=datetime.timezone.utc)
SINCE = NOW - datetime.timedelta(days=7)
ROOT = cases.ROOT


def ago(days):
    return (NOW - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def task(kind, number, found="2026-12-01", **fields):
    truth = cases.TRUTH[kind]
    return {"base": "a" * 40, "title": "T", "body": "B", "truth": truth,
            "about": "It loses | a key @someone", "locations": [] if
            truth == "clean" else [{"path": "a.py", "lines": [1, 2]}],
            "source": {"pr": number, "kind": kind, "head": "b" * 40,
                       "found": found}, **fields}


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.tasks = self.root / "tasks"
        self.tasks.mkdir()
        self.output = self.root / "output"
        for change in (patch.object(cases, "TASKS", self.tasks),
                       patch.dict(os.environ, {
                           "GITHUB_OUTPUT": str(self.output),
                           "GITHUB_RUN_ID": "99", "GITHUB_EVENT_NAME": "",
                           "GITHUB_STEP_SUMMARY": ""}),
                       contextlib.redirect_stdout(io.StringIO())):
            change.__enter__()
            self.addCleanup(change.__exit__, None, None, None)

    def put(self, root, name, content, diff="d\n"):
        folder = Path(root) / name
        folder.mkdir(parents=True)
        (folder / "task.json").write_text(json.dumps(content))
        (folder / "change.diff").write_text(diff)

    def outputs(self):
        text = self.output.read_text() if self.output.exists() else ""
        return dict(re.findall(r"(\w+)<<(?:EOF_\w+)\n(.*?)\nEOF_", text,
                               re.DOTALL))


class FindTest(Folder):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.git("init", "--quiet", "-b", "main", str(self.repo),
                 cwd=self.root)
        self.commit("Start", a="1\n" * 20)
        changed = patch.object(cases, "ROOT", self.repo)
        changed.start()
        self.addCleanup(changed.stop)

    def git(self, *arguments, cwd=None):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "-c", "commit.gpgsign=false", *arguments], check=True,
            cwd=cwd or self.repo, capture_output=True, text=True
            ).stdout.strip()

    def commit(self, title, **files):
        for name, text in files.items():
            path = self.repo / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "--all")
        self.git("commit", "--quiet", "--message", title)
        return self.git("rev-parse", "HEAD")

    def test_a_change_that_no_task_can_hold(self):
        start = self.git("rev-parse", "HEAD")
        for wanted, files in (
                (True, {"b": "x\n" * 30}), (False, {"b": "x\n" * 5}),
                (False, {"b": "x\n" * 2000}), (False, {"b": "\0" * 90}),
                (True, {".claude__agents__a.md": "x\n" * 30}),
                (False, {"x__eval__a.json": "x\n" * 30}),
                (False, {"x__eval_a.py": "x\n" * 30})):
            self.git("switch", "--quiet", "--detach", start)
            head = self.commit("Change", **files)
            self.assertEqual(cases.change(start, head) is not None, wanted,
                             list(files))

    def test_a_defect_that_reached_main(self):
        first = self.commit("Add b (#5)", b="one\ntwo\nthree\n")
        self.commit("Docs (#6)", c="x\n")
        second = self.commit("Fix b (#7)", b="one\n2\nthree\n")
        self.assertEqual(cases.corrections(SINCE), {5: [second]})
        case, evidence = cases.missed({"merge_commit_sha": first}, [second])
        self.assertEqual((case["kind"], case["head"]), ("missed", first))
        self.assertEqual(case["base"], self.git("rev-parse", f"{first}^"))
        self.assertIn("Fix b (#7)", evidence)
        self.assertIn("+2", evidence)

    def loop(self, *severities, status="fixed", last="lgtm", comment=1):
        points = [{"severity": severity, "comment": comment, "label": "1.1"}
                  for severity in severities]
        return SimpleNamespace(
            events=[{"kind": "round", "points": points},
                    {"kind": last, "points": []}],
            fix=lambda index: {"statuses": {"1.1": status}})

    def test_a_defect_that_a_review_found(self):
        base = self.git("rev-parse", "HEAD")
        self.git("switch", "--quiet", "--create", "feature")
        reviewed = self.commit("Add b", b="wrong\n" * 9)
        after = self.commit("Repair", b="right\n" * 9)
        self.git("switch", "--quiet", "main")
        self.commit("Other (#8)", c="x\n")
        self.git("remote", "add", "origin", str(self.repo))
        data = {"pull": {"head": {"sha": after}}, "review_comments": [
            {"id": 1, "original_commit_id": reviewed, "path": "b",
             "original_line": 3, "body": "**must-fix** It is wrong."}]}
        case, evidence = cases.caught(self.loop("must-fix", "nit"), data)
        self.assertEqual(case, {"kind": "caught", "base": base,
                                "head": reviewed})
        for part in ("b:3:", "It is wrong.", "+right"):
            self.assertIn(part, evidence)
        for loop in (self.loop("must-fix", "must-fix"), self.loop("nit"),
                     self.loop("must-fix", status="declined"),
                     self.loop("must-fix", comment=None)):
            self.assertIsNone(cases.caught(loop, data))

    def test_a_clean_change(self):
        pull = {"merge_commit_sha": self.commit("Add b (#5)", b="x\n")}
        self.assertEqual(cases.clean(pull, self.loop("nit"))[0]["kind"],
                         "clean")
        for loop in (self.loop("must-fix"), self.loop(last="final")):
            self.assertIsNone(cases.clean(pull, loop))

    def choose(self, pulls, later=(), rounds=None):
        """{pull request: kind} of what a run takes. `later` are the ones
        corrected since the last run."""
        rows = [{"number": number, "merged_at": ago(days), "title": "T",
                 "body": None} for number, days in pulls.items()]

        def case(kind):
            return {"kind": kind, "base": "a", "head": "b"}, "why"
        everything = {number: ["c"] for number in (*later, 90)}
        with patch.object(cases, "merged", return_value=rows), \
                patch.object(cases, "corrections", side_effect=lambda since:
                             everything if since < SINCE else
                             {number: ["c"] for number in later}), \
                patch.object(cases, "reviewed", side_effect=lambda _, pull,
                             __: (rounds or {}).get(pull["number"], "both")
                             and [pull["number"]]), \
                patch.object(cases, "missed",
                             side_effect=lambda *_: case("missed")), \
                patch.object(cases, "caught", side_effect=lambda number:
                             case("caught") if number % 2 else None,
                             create=True), \
                patch.object(cases, "clean",
                             side_effect=lambda *_: case("clean")), \
                patch.object(cases, "change", return_value="diff"):
            return {pull["number"]: found["kind"] for pull, found, _ in
                    cases.candidates(None, SINCE, NOW)}

    def test_each_case_is_taken_in_one_week_only(self):
        self.assertEqual(self.choose(
            {1: 1, 2: 1, 3: 8, 4: 8, 5: 15, 6: 40, 90: 8}, later=(6,)), {
                6: "missed",            # corrected this week, however old
                1: "caught",            # merged this week
                # 2 is too new to be called clean, and 5 was last week's.
                3: "clean", 4: "clean"})    # 90 was corrected earlier

    def test_no_more_than_there_is_room_for(self):
        many = {number: 1 for number in range(1, 40, 2)} | {
            number: 8 for number in range(2, 40, 2)}
        kinds = list(self.choose(many).values())
        self.assertEqual((kinds.count("caught"), kinds.count("clean")),
                         (12, 5))
        kinds = list(self.choose(many, later=range(2, 40, 2)).values())
        self.assertEqual((kinds.count("caught"), kinds.count("missed")),
                         (6, 6))
        for number in range(101, 109):
            self.put(self.tasks, f"real-{number}", task("caught", number))
        for number in range(109, 112):
            self.put(self.tasks, f"real-{number}", task("clean", number))
        self.put(self.tasks, "planted-one", {"truth": "clean"})
        self.put(self.tasks, "real-1", task("clean", 1))
        kinds = self.choose(many)
        self.assertNotIn(1, kinds)          # it is a task already
        self.assertEqual(sorted(kinds.values()),
                         ["caught"] * 6 + ["clean"] * 2)

    def test_the_candidates_are_written_also_when_there_are_none(self):
        pull = {"number": 5, "title": "Add b", "body": None}
        case = {"kind": "missed", "base": "a" * 40, "head": "b" * 40}
        with patch.object(cases, "Rest"), \
                patch.object(cases, "change", return_value="diff\n"), \
                patch.object(cases, "candidates", return_value=[
                    (pull, case, "Because")]) as asked:
            cases.main(["find", "--into", str(self.root / "one"),
                        "--since", "2026-12-20T00:00:00Z"])
            self.assertEqual(asked.call_args[0][1].isoformat(),
                             "2026-12-20T00:00:00+00:00")
            asked.return_value = []
            cases.main(["find", "--into", str(self.root / "none")])
        folder = self.root / "one/real-5"
        found = json.loads((folder / "candidate.json").read_text())
        self.assertEqual((found["truth"], found["body"],
                          found["source"]["pr"], found["source"]["kind"]),
                         ("bug", "", 5, "missed"))
        self.assertEqual((folder / "change.diff").read_text(), "diff\n")
        self.assertEqual((self.root / "none/looked.json").is_file(), True)
        self.assertTrue(self.output.read_text().count("found<<") == 2)


class DueTest(unittest.TestCase):
    def waits(self, claude="", **run):
        run = {"id": 7, "status": "completed", "conclusion": "success",
               "created_at": ago(2), "run_attempt": 1, **run}
        with patch.object(cases.subprocess, "run") as started:
            why = cases.waits(run if run["id"] else None, NOW, lambda: claude)
        return why, started.call_count

    def test_one_run_a_week_goes_on_until_it_ends(self):
        stopped = {"conclusion": "failure"}
        for run, wanted in (
                ({"id": None}, ("", 0)), ({"created_at": ago(6)}, ("", 0)),
                ({}, ("run 7 was less than a week ago", 0)),
                ({"status": "in_progress", "conclusion": None},
                 ("run 7 is under way", 0)),
                (stopped, ("run 7 had not ended, and goes on", 1)),
                (dict(stopped, created_at=ago(9)),
                 ("run 7 had not ended, and goes on", 1)),
                (dict(stopped, run_attempt=5),
                 ("run 7 did not end in 5 tries", 0)),
                (dict(stopped, run_attempt=5, created_at=ago(9)), ("", 0))):
            self.assertEqual(self.waits(**run), wanted, run)

    def test_nothing_starts_while_claude_waits(self):
        for run in ({"id": None}, {"conclusion": "failure"}):
            self.assertEqual(self.waits("a usage limit", **run),
                             ("a usage limit", 0))


class AnswersTest(Folder):
    def candidate(self, name, kind, number):
        folder = self.root / "candidates" / name
        folder.mkdir(parents=True)
        (folder / "candidate.json").write_text(json.dumps(
            task(kind, number)))
        (folder / "change.diff").write_text("the real change\n")

    def test_only_the_answer_is_the_agents(self):
        new = self.root / "new"
        for name, kind in (("real-1", "caught"), ("real-2", "clean"),
                           ("real-3", "missed")):
            self.candidate(name, kind, int(name[-1]))
        self.put(new / "review", "real-1", task(
            "caught", 88, base="c" * 40, about="Mine"), diff="easier\n")
        self.put(new / "review", "real-2", task("caught", 2))   # turned round
        self.put(new / "review", "real-9", task("caught", 9))   # made up
        (new / "review" / "real-3").mkdir()                     # unfinished
        with patch.object(write, "vet") as form:
            cases.main(["vet", "--from", str(self.root / "candidates"),
                        "--new", str(new)])
        self.assertEqual(form.call_args[0][0].agent, "review")
        self.assertEqual([path.name for path in (new / "review").iterdir()],
                         ["real-1"])
        kept = json.loads((new / "review/real-1/task.json").read_text())
        self.assertEqual((kept["base"], kept["source"]["pr"], kept["about"]),
                         ("a" * 40, 1, "Mine"))
        self.assertEqual((new / "review/real-1/change.diff").read_text(),
                         "the real change\n")
        self.assertEqual(self.outputs()["left"], "true")

    def keep(self, *kinds, right=True):
        """The outcome with a proven case of each kind, numbered from 201."""
        written = self.root / "written"
        names = [f"real-{number}" for number in range(201, 201 + len(kinds))]
        for name, kind in zip(names, kinds):
            self.put(written / "review", name, task(kind, int(name[5:]),
                                                    found="2026-12-28"))
        with patch.object(write, "believed",
                          return_value=names if right else []) as asked:
            cases.main(["keep", "--written", str(written), "--answers",
                        str(self.root / "doubt"), "--body",
                        str(self.root / "body.md")])
        self.assertEqual(asked.call_args[0][0], self.root / "doubt")

    def test_a_new_one_replaces_the_oldest_of_its_kind(self):
        for number in range(1, 9):
            self.put(self.tasks, f"real-{number}", task(
                "missed", number, found=f"2026-12-{20 - number:02}"))
        self.put(self.tasks, "real-9", task("clean", 9))
        self.put(self.tasks, "planted-one", {"truth": "bug"})
        self.keep("caught", "clean")
        self.assertEqual(sorted(path.name for path in self.tasks.iterdir()),
                         sorted(["planted-one", "real-201", "real-202"] +
                                [f"real-{n}" for n in (1, 2, 3, 4, 5, 6, 7,
                                                       9)]))
        self.assertEqual(self.outputs()["count"], "2")
        text = (self.root / "body.md").read_text()
        self.assertIn("| `real-201` | #201 | a defect that its review found |"
                      " It loses / a key @\u200bsomeone |", text)
        self.assertIn("as the oldest of their kind: `real-8`.", text)
        self.assertIn("nothing merges this but you", text)
        self.assertTrue(text.rstrip().endswith(cases.coordinator.PR_FOOTER))

    def test_never_more_than_there_may_be(self):
        self.keep(*["caught"] * 7, *["missed"] * 4, *["clean"] * 5)
        found = [one["source"]["kind"] for one in cases.real_tasks().values()]
        self.assertEqual([found.count(kind) for kind in cases.TRUTH],
                         [4, 4, 4])

    def test_nothing_proven_opens_nothing(self):
        self.keep("caught", right=False)
        self.assertEqual(self.outputs()["count"], "")
        self.assertFalse((self.root / "body.md").exists())
        self.assertEqual(list(self.tasks.iterdir()), [])

    def test_the_brief_is_whole(self):
        self.candidate("real-1", "caught", 1)
        cases.main(["brief", "--from", str(self.root / "candidates"),
                    "--new", str(self.root / "new")])
        found = self.outputs()
        self.assertIn("answers of 1 evaluation tasks", found["text"])
        self.assertIn(write.FORMATS["review"], found["text"])
        self.assertNotRegex(found["text"], r"\$[a-z]")
        self.assertTrue(found["model"].startswith("claude-"))


class RealTasksTest(unittest.TestCase):
    def test_what_the_repository_holds(self):
        """Each is the real change, with an answer of its kind."""
        found = cases.real_tasks()
        for truth, most in cases.MOST.items():
            self.assertLessEqual(sum(one["truth"] == truth
                                     for one in found.values()), most)
        self.assertEqual(sum(cases.MOST.values()), 12)
        for name, one in found.items():
            self.assertEqual(name, f"real-{one['source']['pr']}")
            self.assertEqual(one["truth"], cases.TRUTH[one["source"]["kind"]])


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.flow = (ROOT / ".github/workflows/real-cases.yml").read_text()
        parts = re.split(r"\n(?=  [a-z]+:\n)", self.flow.split("\njobs:")[1])
        self.jobs = {part.split(":")[0].strip(): part for part in parts}

    def test_no_job_merges_and_no_model_runs_where_it_is_opened(self):
        self.assertNotRegex(self.flow, r"pr merge|/merge\b|--auto\b")
        self.assertEqual({name for name, job in self.jobs.items()
                          if "claude-code-action@" in job},
                         {"write", "doubt"})
        self.assertEqual({name for name, job in self.jobs.items()
                          if "contents: write" in job}, {"open"})
        for name in ("write", "doubt"):
            job = self.jobs[name]
            self.assertIn("eval_sandbox.sh", job)
            self.assertIn("--effort xhigh", job)
            self.assertIn("    permissions:\n      contents: read\n    steps",
                          job)
        self.assertIn("LABEL: 'self-improve: cases'", self.jobs["open"])
        self.assertIn('branch="cases/', self.jobs["open"])

    def test_a_stopped_run_goes_on(self):
        for name, artifact in (("write", "written"), ("doubt", "doubt")):
            job = self.jobs[name]
            self.assertIn("if: github.run_attempt > 1", job)
            self.assertIn(f"pattern: {artifact}\n", job)
            self.assertIn(f"name: {artifact}\n", job)
            self.assertIn("overwrite: true", job)
        self.assertIn(f"name: {cases.FOUND}\n", self.jobs["find"])
        self.assertIn("actions: write", self.jobs["find"])

    def test_no_agent_works_for_a_pull_request_that_cannot_open(self):
        write = self.jobs["write"]
        self.assertLess(write.index("secrets.REVIEW_PUBLISH_TOKEN != ''"),
                        write.index("claude-code-action@"))

    def test_a_rerun_overwrites_no_open_pull_request(self):
        step = self.jobs["open"].split("- name: Open it\n")[1]
        found = step.index('endswith(\\"-${GITHUB_RUN_ID}\\")')
        guard = step.index('if [[ -z "${number}" ]]; then')
        self.assertLess(found, guard)
        self.assertLess(guard, step.index("git push --quiet --force"))
        self.assertLess(step.index("git push --quiet --force"),
                        step.index("\n          fi\n"))

    def test_the_prover_is_not_the_review_agent(self):
        self.assertIn("eval_hidden_write.py doubt", self.jobs["doubt"])
        self.assertNotIn("auto-review.md", self.flow)
        rules = " ".join((ROOT / ".claude/agents/auto-review.md"
                          ).read_text().split())
        section = rules.split("### Evaluation cases", 1)[1].split(
            "Severities:", 1)[0]
        for part in ("`cases/` branch", "`self-improve: cases`",
                     "eval_hidden_write.py doubt", "`change.diff`",
                     "`locations`", "`signs`", "Nothing gives it away",
                     "do not do its work of proving again"):
            self.assertIn(part, section)
        self.assertIn("Never edit `change.diff`, `base`, `truth` or "
                      "`source`", " ".join(
                          (ROOT / ".claude/agents/auto-fix.md"
                           ).read_text().split()))


if __name__ == "__main__":
    unittest.main()

"""Tests for eval_designs.py: evaluation cases from real designs."""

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
import eval_designs as designs
import eval_hidden as hidden
import eval_hidden_write as write

NOW = datetime.datetime(2026, 12, 28, 6, tzinfo=datetime.timezone.utc)
SINCE = NOW - datetime.timedelta(days=7)
PATH = "docs/designs/a.md"
FLAW = {"name": "lost-reply", "point": "1.1", "severity": "must-fix",
        "about": "A.", "same": "S.", "other": "O."}


class Folder(unittest.TestCase):
    """A repository whose main has a design (#5), and what happened to it."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.repo = self.root / "repo"
        self.git("init", "--quiet", "-b", "main", str(self.repo),
                 cwd=self.root)
        self.start = self.commit("Start", 60, a="1\n")
        self.git("switch", "--quiet", "--create", "design")
        self.first = self.commit("Design", 50, **{PATH: "one\ntwo\n"})
        self.git("switch", "--quiet", "main")
        for module, name in ((designs, "ROOT"), (cases, "ROOT"),
                             (hidden, "PUBLIC"),
                             (designs.common, "PUBLIC")):
            self.patch(module, name, self.repo)
        fetch = designs.git
        self.patch(designs, "git", lambda *arguments: "" if arguments[0] ==
                   "fetch" else fetch(*arguments))

    def patch(self, *arguments):
        change = patch.object(*arguments)
        change.start()
        self.addCleanup(change.stop)

    def git(self, *arguments, cwd=None, **environment):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "-c", "commit.gpgsign=false", *arguments], check=True,
            cwd=cwd or self.repo, capture_output=True, text=True,
            env=dict(os.environ, **environment)).stdout.strip()

    def commit(self, title, days, **files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "--all")
        when = (NOW - datetime.timedelta(days=days)).isoformat()
        self.git("commit", "--quiet", "--message", title,
                 GIT_COMMITTER_DATE=when, GIT_AUTHOR_DATE=when)
        return self.git("rev-parse", "HEAD")

    def merge(self, days, branch="auto/design-2026-12-01-5", **files):
        commit = self.commit("Design: A (#5)", days,
                             **(files or {PATH: "one\n2\n"}))
        return {"number": 5, "title": "Design: A", "body": "B",
                "head": {"ref": branch}, "merge_commit_sha": commit,
                "merged_at": (NOW - datetime.timedelta(days=days)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")}

    def rounds(self, pull, statuses=None, verified=("1.1", "1.2"),
               last="lgtm"):
        """The pull request's first review, with a must-fix, a should-fix
        and a nit."""
        points = [{"label": f"1.{number}", "severity": severity,
                   "comment": number} for number, severity in enumerate(
                       ("must-fix", "should-fix", "nit"), 1)]
        loop = SimpleNamespace(events=[
            {"kind": "round", "points": points, "checked": {}},
            {"kind": last, "points": [], "checked": {
                label: "verified" for label in verified}}],
            fix=lambda _: {"statuses": statuses or {
                "1.1": "fixed", "1.2": "fixed", "1.3": "fixed"}, "answers": [
                    (0, 0, "inline", {"in_reply_to_id": 1,
                                      "body": "fixed, since X"})]})
        return loop, {"pull": pull, "review_comments": [
            {"id": number, "body": f"Point {number}", "original_line": 2,
             "original_commit_id": self.first} for number in (1, 2, 3)]}

    def found(self, pull, **said):
        return {case["kind"]: (case, evidence) for case, evidence in
                designs.cases(pull, SINCE, NOW, cases.SETTLED,
                              lambda: self.rounds(pull, **said))}


class FindTest(Folder):
    def test_the_version_that_the_first_review_read(self):
        pull = self.merge(2)
        found = self.found(pull)
        self.assertEqual(list(found), ["reviewed"])
        case, evidence = found["reviewed"]
        self.assertEqual(case, {
            "kind": "reviewed", "head": self.first, "base": self.start,
            "diff": "one\ntwo\n", "more": {"path": PATH, "points": {
                "1.1": "must-fix", "1.2": "should-fix"}}})
        for text in ("Point 1.1 (must-fix), at line 2\n\nPoint 1",
                     "fixed, since X", "-two\n+2"):
            self.assertIn(text, evidence)

    def test_only_what_both_agents_confirmed_is_a_flaw(self):
        pull = self.merge(2)
        case, _ = self.found(pull, verified=("1.1",))["reviewed"]
        self.assertEqual(case["more"]["points"], {"1.1": "must-fix"})
        for said in ({"verified": ("1.2",)},       # no must-fix is left
                     {"statuses": {"1.1": "declined", "1.2": "fixed"}}):
            self.assertEqual(self.found(pull, **said), {})

    def test_a_merged_design_is_sound_until_it_is_corrected(self):
        pull = self.merge(9)
        commit = pull["merge_commit_sha"]
        case, _ = self.found(pull)["agreed"]
        self.assertEqual((case["head"], case["base"], case["more"]), (
            commit, self.start,
            {"path": PATH, "points": {}}))
        self.assertEqual(self.found(pull, last="final"), {})
        task = {"path": PATH, "flaws": []}
        # A phase changes its status beside its code.
        self.commit("Phase 1 (#6)", 3, **{PATH: "one\n2\nbuilt\n", "a": "2"})
        self.assertEqual(list(self.found(pull)), ["agreed"])
        self.assertEqual(designs.corrections(PATH, commit), [])
        fix = self.commit("Design: A, corrected (#7)", 2,
                          **{PATH: "one\n3\nbuilt\n"})
        case, evidence = self.found(pull)["corrected"]
        self.assertEqual(list(self.found(pull)), ["corrected"])
        self.assertEqual((case["diff"], case["more"]), ("one\n2\n", {
            "path": PATH, "points": {fix[:7]: None}}))
        self.assertIn(f"## {fix[:7]}", evidence)
        self.assertIn("-2\n+3", evidence)
        found = {}
        for kind in ("agreed", "corrected"):
            found["design-review", kind] = dict(task, source={
                "kind": kind, "pr": 2, "head": commit})
        with patch.object(cases, "real_tasks", return_value=found):
            self.assertEqual(cases.standing({2: ["x"]}), (
                {("design-review", "corrected"): found[
                    "design-review", "corrected"]},
                {("design-review", "agreed"): [fix]}))

    def test_when_a_design_that_is_called_sound_is_outdated(self):
        commit = self.merge(9)["merge_commit_sha"]
        sound = {"path": PATH, "flaws": []}
        made, real = dict(sound, document=commit), dict(
            sound, source={"head": commit})
        for task in (sound, made, real):
            self.assertEqual(designs.outdated(task), [])
        fix = self.commit("Design: A, corrected (#7)", 2,
                          **{PATH: "one\n3\n"})
        self.assertEqual(designs.outdated(sound), [])
        for task in (made, real):
            self.assertEqual(designs.outdated(task), [fix])
            self.assertEqual(designs.outdated(dict(task, flaws=[FLAW])), [])

    def test_one_corrected_before_the_last_run_is_never_agreed(self):
        pull = self.merge(9)
        self.commit("Design: A, corrected (#7)", 8, **{PATH: "one\n3\n"})
        self.assertEqual(self.found(pull), {})

    def test_each_is_taken_in_one_week_only(self):
        for days, kinds in ((2, ["reviewed"]), (9, ["agreed"]), (15, [])):
            self.git("switch", "--quiet", "--detach", self.start)
            self.assertEqual(list(self.found(self.merge(days))), kinds, days)

    def candidates(self, pull):
        with patch.object(cases, "merged", return_value=[pull]), \
                patch.object(cases, "corrections", return_value={
                    5: ["x"]}), \
                patch.object(cases, "missed", side_effect=AssertionError), \
                patch.object(cases, "features", return_value={}), \
                patch.object(cases, "reviewed",
                             side_effect=lambda *_: self.rounds(pull)):
            return [(number["number"], case["kind"]) for number, case, _ in
                    cases.candidates(None, SINCE, NOW)]

    def test_no_other_agent_gets_a_design(self):
        self.patch(cases, "HOMES", dict.fromkeys(
            cases.HOMES, self.root / "none"))
        pull = self.merge(2)
        self.assertEqual(self.candidates(pull), [(5, "reviewed")])
        # One that was made by hand is not made again.
        with patch.object(designs, "designs", return_value={"a": {
                "source": {"pr": 5, "kind": "reviewed"}}}):
            self.assertEqual(self.candidates(pull), [])

    def test_only_a_designs_pull_request_is_one(self):
        self.assertTrue(designs.is_design(self.merge(3)))
        self.assertFalse(designs.is_design(self.merge(
            2, branch="docs", **{PATH: "one\n"})))
        self.assertFalse(designs.is_design(self.merge(1, a="2\n")))

    def test_a_real_one_has_the_text_that_was_reviewed(self):
        self.patch(cases, "HOMES", {"design-review": self.root / "tasks"})
        task = {"source": {"head": self.first}, "path": PATH}
        (self.root / "tasks/x").mkdir(parents=True)
        for text, wanted in (("one\ntwo\n", True), ("one\n2\n", False)):
            (self.root / "tasks/x/design.md").write_text(text)
            self.assertIs(cases.real("design-review", "x", task), wanted)


class CaseTest(Folder):
    def setUp(self):
        super().setUp()
        self.merged = self.merge(2)["merge_commit_sha"]
        self.known = {"base": self.start, "path": PATH, "source": {
            "pr": 5, "kind": "reviewed", "head": self.first},
            "points": {"1.1": "must-fix", "1.2": "should-fix"}}
        self.candidate = self.root / "candidate"
        self.candidate.mkdir()
        (self.candidate / "design.md").write_text("one\ntwo\n")
        self.path = self.root / "new/design-review/real-5-reviewed"
        self.path.mkdir(parents=True)

    def restored(self, known=None, **fields):
        """What a writer's task becomes."""
        (self.candidate / "candidate.json").write_text(json.dumps(
            dict(self.known, **known or {})))
        (self.path / "design.md").write_text("changed")
        (self.path / "note.md").write_text("x")
        (self.path / "task.json").write_text(json.dumps(
            {"title": "T", "body": "B", "about": "A", "base": "HEAD",
             "document": "HEAD", "flaws": [FLAW], **fields}))
        why = designs.restored(self.path, self.candidate)
        return why or json.loads((self.path / "task.json").read_text())

    def test_only_the_answer_is_the_writers(self):
        plant = [{"before": "one", "after": "1"}]
        task = self.restored(flaws=[dict(FLAW, plant=plant), dict(
            FLAW, name="b", point="1.2", severity="must-fix")])
        self.assertEqual(task, {
            "title": "T", "body": "B", "about": "A", "base": self.start,
            "path": PATH, "source": self.known["source"], "flaws": [
                FLAW, dict(FLAW, name="b", point="1.2",
                           severity="should-fix")]})
        self.assertEqual(sorted(path.name for path in self.path.iterdir()),
                         ["design.md", "task.json"])
        self.assertEqual(designs.document("real-5-reviewed", task,
                                          self.path.parent), "one\ntwo\n")
        self.assertEqual(designs.faults("real-5-reviewed", task,
                                        self.path.parent), [])

    def test_one_that_was_merged_brings_its_document_too(self):
        # The agent that checks a case is told of design.md alone.
        self.patch(cases, "HOMES", {"design-review": self.path.parent})
        for points, flaws in (({}, []), ({"abc": None}, [
                dict(FLAW, point="abc")])):
            (self.candidate / "design.md").write_text("one\n2\n")
            task = self.restored({"points": points, "source": dict(
                self.known["source"], head=self.merged)}, flaws=flaws)
            self.assertNotIn("document", task)
            self.assertEqual((self.path / "design.md").read_text(),
                             "one\n2\n")
            self.assertTrue(cases.real("design-review", self.path.name, task))

    def test_another_answer_than_its_own(self):
        for known, fields, why in (
                ({}, {"flaws": []}, "another answer than its own"),
                ({}, {"flaws": None}, "another answer than its own"),
                ({"points": {}}, {}, "another answer than its own"),
                ({}, {"flaws": [dict(FLAW, point="9")]},
                 "a flaw that nobody found"),
                ({}, {"flaws": [dict(FLAW, point=["1.1"])]},
                 "a flaw that nobody found"),
                ({}, {"flaws": [dict(FLAW, point="1.2")]},
                 "no must-fix flaw")):
            self.assertEqual(self.restored(known, **fields), why)
        # A correction says nothing of its severity: the writer does.
        for severity, good in (("must-fix", True), ("nit", False)):
            found = self.restored({"points": {"abc": None}}, flaws=[
                dict(FLAW, point="abc", severity=severity)])
            self.assertEqual(isinstance(found, dict), good)

    def test_what_a_script_can_tell(self):
        self.restored()
        self.patch(write, "public_tasks", lambda _: {})
        self.assertEqual(write.faults("design-review", self.root / "new",
                                      real=True), {"real-5-reviewed": None})
        for other, kind in (({"pr": 5, "kind": "reviewed"},
                             "it is like a public task"),
                            ({"pr": 5, "kind": "agreed"}, None),
                            ({"pr": 6, "kind": "reviewed"}, None)):
            with patch.object(write, "public_tasks", return_value={
                    "pub": {"source": other}}):
                said = write.faults("design-review", self.root / "new",
                                    real=True)
            self.assertEqual((said["real-5-reviewed"] or [None])[0], kind)
        (self.path / "design.md").unlink()
        said = write.faults("design-review", self.root / "new")
        self.assertEqual(said["real-5-reviewed"][0],
                         "it does not hold together")

    def test_the_writers_own_check_takes_a_real_design(self):
        # Its `source` comes later (restored), and it is one flaw of a design
        # that a public task has too.
        self.restored()
        file = self.path / "task.json"
        task = json.loads(file.read_text())
        del task["source"]
        file.write_text(json.dumps(task))
        asked = re.search(r"eval_hidden_write\.py (check [^`]*)`",
                          cases.BRIEF)[1].replace("$agent", "design-review")
        with patch.object(write, "public_tasks", return_value={"pub": {
                "path": PATH, "source": {"pr": 5, "kind": "agreed"}}}), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            for arguments, wrong in ((asked.split(), 0), (
                    asked.replace(" --real", "").split(), 1)):
                arguments[arguments.index("new-tasks")] = str(
                    self.root / "new")
                self.assertEqual(write.main(arguments), wrong)
        self.assertIn("1 tasks hold together\n", said.getvalue())
        self.assertIn("needs 3 flaws or more", said.getvalue())

    def test_the_scripts_check_needs_no_build(self):
        (self.root / "from/design-review").mkdir(parents=True)
        self.candidate.rename(
            self.root / "from/design-review/real-5-reviewed")
        self.candidate = self.root / "from/design-review/real-5-reviewed"
        self.restored()
        output = self.root / "output"
        with patch.object(write, "public_tasks", lambda _: {}), \
                patch.object(write.eval_edits, "image",
                             side_effect=AssertionError), \
                patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": "",
                                        "GITHUB_OUTPUT": str(output)}), \
                contextlib.redirect_stdout(io.StringIO()):
            cases.main(["vet", "--from", str(self.root / "from"), "--new",
                        str(self.root / "new"), "--source", "none"])
        self.assertIn('["design-review"]', output.read_text())

    def test_the_agents_briefs(self):
        output = self.root / "output"
        (self.root / "from/design-review/real-5-reviewed").mkdir(parents=True)
        (self.root / "from/design-review/real-5-reviewed/candidate.json"
         ).write_text("{}")
        with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), \
                patch.object(cases.models, "live", return_value="m"), \
                contextlib.redirect_stdout(io.StringIO()):
            cases.main(["brief", "--agent", "design-review", "--from",
                        str(self.root / "from"), "--new",
                        str(self.root / "none")])
        text = output.read_text()
        for part in ("answers of 1 evaluation tasks", "- `design.md`: the",
                     "`auto-design-review`", "--agent design-review\n",
                     write.FORMATS["design-review"]):
            self.assertIn(part, text)
        self.assertNotRegex(text, r"\$[a-z]|%s")
        said = write.checking("design-review")
        self.assertIn("**Each of its `flaws` is one.**", said)
        self.assertIn("eval/design-tasks/`", said)

    def first_of(self, *kinds):
        """The one of these that is taken when there is room for one."""
        new, tasks = [], {f"real-{number}-{kind}": {"source": {
            "pr": number, "kind": kind}} for number, kind in
            enumerate(kinds, 5)}
        with patch.object(write, "believed", lambda _, tasks: list(tasks)), \
                patch.object(cases, "tasks_of", lambda agent, _: tasks if
                             agent == "design-review" else {}), \
                patch.object(cases, "wanted", return_value=dict.fromkeys(
                    cases.MOST, 1)), \
                patch.object(cases, "body", side_effect=lambda found, *_:
                             new.extend(found) or ""), \
                patch.object(cases.shutil, "copyfile"), \
                patch.object(cases, "real_tasks", return_value={}), \
                patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": "",
                                        "GITHUB_OUTPUT": ""}), \
                contextlib.redirect_stdout(io.StringIO()):
            cases.keep(SimpleNamespace(written=self.root, answers="a",
                                       body=self.root / "other.md"))
        (_, name), = new
        return name

    def test_a_proven_one_goes_to_the_others(self):
        homes = {agent: self.root / "tasks" / agent for agent in cases.HOMES}
        for home in homes.values():
            home.mkdir(parents=True)
        self.patch(cases, "HOMES", homes)
        old = homes["design-review"] / "real-4-agreed"
        old.mkdir()
        (old / "task.json").write_text(json.dumps({
            "path": PATH, "flaws": [], "source": {
                "pr": 4, "kind": "agreed", "head": self.merged,
                "found": "2026-12-01"}}))
        self.commit("Design: A, corrected (#7)", 1, **{PATH: "one\n3\n"})
        self.restored({"source": dict(self.known["source"],
                                      found="2026-12-28")})
        with patch.object(write, "believed", lambda _, tasks: list(tasks)), \
                patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": "",
                                        "GITHUB_OUTPUT": ""}), \
                contextlib.redirect_stdout(io.StringIO()):
            cases.main(["keep", "--written", str(self.root / "new"),
                        "--answers", str(self.root / "answers"), "--body",
                        str(self.root / "body.md")])
        self.assertEqual([path.name for path in
                          homes["design-review"].iterdir()],
                         ["real-5-reviewed"])
        self.assertEqual(self.first_of("reviewed", "corrected"),
                         "real-6-corrected")
        text = (self.root / "body.md").read_text()
        self.assertIn("| auto-design-review | `real-5-reviewed` | #5 | the "
                      "flaws that its first review found | A |", text)
        self.assertIn("since main has corrected it: `real-4-agreed` (by ",
                      text)


if __name__ == "__main__":
    unittest.main()

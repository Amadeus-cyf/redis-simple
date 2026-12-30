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
    truth = cases.GROUPS[kind]
    common = {"base": "a" * 40, "about": "It loses | a key @someone",
              "source": {"pr": number, "kind": kind, "head": "b" * 40,
                         "found": found}}
    if cases.AGENTS[truth] != "review":
        return {**common, "brief": "B", "plant": [], "checks": [], **fields}
    return {**common, "title": "T", "body": "B", "truth": truth,
            "locations": [] if truth == "clean" else [
                {"path": "a.py", "lines": [1, 2]}], **fields}


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        homes = {agent: self.root / "tasks" / agent for agent in cases.HOMES}
        for home in homes.values():
            home.mkdir(parents=True)
        self.tasks = homes["review"]
        self.output = self.root / "output"
        for change in (patch.object(cases, "HOMES", homes),
                       patch.dict(os.environ, {
                           "GITHUB_OUTPUT": str(self.output),
                           "GITHUB_RUN_ID": "99", "GITHUB_EVENT_NAME": "",
                           "GITHUB_STEP_SUMMARY": ""}),
                       contextlib.redirect_stdout(io.StringIO())):
            change.__enter__()
            self.addCleanup(change.__exit__, None, None, None)

    def put_edit(self, root, name, content):
        Path(root).mkdir(parents=True, exist_ok=True)
        (Path(root) / f"{name}.json").write_text(json.dumps(content))

    def put(self, root, name, content, diff="d\n"):
        folder = Path(root) / name
        folder.mkdir(parents=True)
        (folder / "task.json").write_text(json.dumps(content))
        (folder / "change.diff").write_text(diff)

    def candidate(self, name, kind, number, diff="the real change\n",
                  **fields):
        folder = self.root / "candidates" / cases.AGENTS[
            cases.GROUPS[kind]] / name
        folder.mkdir(parents=True)
        (folder / "candidate.json").write_text(json.dumps(
            task(kind, number, **fields)))
        (folder / "change.diff").write_text(diff)

    def vet(self, new):
        with patch.object(write, "vet") as form:
            cases.main(["vet", "--from", str(self.root / "candidates"),
                        "--new", str(new), "--source", "x"])
        return form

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
        for changed in (patch.object(cases, "ROOT", self.repo),
                        patch.object(cases.eval_edits, "HERE", self.repo)):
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
        far = "".join(f"{n}\n" for n in range(30))
        self.commit("Start b", b=far)
        first = self.commit("Add b (#5)", b="one\ntwo\nthree\n" + far)
        self.commit("Docs (#6)", c="x\n")
        second = self.commit("Fix b (#7)", b="one\n2\nthree\n" + far.replace(
            "29", "other line"), a="other file\n")
        self.assertEqual(cases.corrections(SINCE), {5: [second]})
        case, evidence = cases.missed({"merge_commit_sha": first}, [second])
        self.assertEqual((case["kind"], case["head"]), ("missed", first))
        self.assertEqual(case["base"], self.git("rev-parse", f"{first}^"))
        for part in ("Fix b (#7)", "\n-two\n+2\n", "git show"):
            self.assertIn(part, evidence)
        # The rest of a long patch would push the lines that count out.
        for part in ("other line", "other file"):
            self.assertNotIn(part, evidence)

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
        data = {"pull": {"head": {"sha": after}}, "reviews": [
            {"id": 7, "body": "One **must-fix**: line 6, in the body."},
            {"id": 8, "body": ""}], "review_comments": [
            {"id": 1, "original_commit_id": reviewed, "path": "b",
             "original_line": 3, "body": "**must-fix** It is wrong."}]}
        case, evidence = cases.caught(self.loop("must-fix", "nit"), data)
        self.assertEqual(case, {"kind": "caught", "base": base,
                                "head": reviewed})
        for part in ("b:3:", "It is wrong.", "+right"):
            self.assertIn(part, evidence)
        self.assertNotIn("Later reviews", evidence)
        # A later review's point may be a second defect of this change.
        again = self.loop("must-fix")
        again.events += [{"id": 8, "points": [
            {"severity": "must-fix", "comment": 2},
            {"severity": "nit", "comment": 3}]}]
        _, evidence = cases.caught(again, dict(data, review_comments=[
            *data["review_comments"], {"id": 2, "body": "So is line 5."},
            {"id": 3, "body": "A word is missing."}]))
        self.assertIn("make no case then.\n\nSo is line 5.", evidence)
        self.assertNotIn("A word is missing.", evidence)
        # One that only the review's body lists has no comment.
        again.events += [{"id": 7, "points": [
            {"severity": "must-fix", "comment": None}] * 2}]
        _, evidence = cases.caught(again, dict(data, review_comments=[
            *data["review_comments"], {"id": 2, "body": "So is line 5."}]))
        self.assertTrue(evidence.endswith(
            "make no case then.\n\nSo is line 5.\n\nOne **must-fix**: line "
            "6, in the body."), evidence)
        again.events[-1]["points"] = [{"severity": "nit", "comment": None}]
        again.events[-2]["points"] = []
        self.assertNotIn("Later reviews", cases.caught(again, data)[1])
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

    def test_a_real_tasks_change_is_compared_with_its_pull_requests(self):
        start = self.git("rev-parse", "HEAD")
        head = self.commit("Add b", b="x\n" * 30)
        kept = task("missed", 5, base=start)
        kept["source"]["head"] = head
        for diff, wanted in ((cases.diff_of(start, head), True),
                             (cases.diff_of(start, head).replace(
                                 "+x\n", "+y\n", 1), False)):
            self.put(self.tasks, "real-5", kept, diff=diff)
            self.assertEqual(cases.real("review", "real-5", cases.real_tasks(
                )["review", "real-5"]), wanted)
            cases.shutil.rmtree(self.tasks / "real-5")
        self.assertRegex(cases.diff_of(start, head),
                         r"\nindex 0{40}\.\.[0-9a-f]{40}\n")

    REPAIRED = "one\ntwo is right\nthree\n"

    def repairs(self, *severities, answer="fixed in {}", path="x.py",
                checked="verified", after=None, renamed=False):
        """What repair() makes of a pull request whose points were
        repaired in one commit, that changed `path` and its test. Another
        may then change or rename the file."""
        self.git("switch", "--quiet", "-C", "feature", "main")
        self.commit("Add x", **{path: "one\ntwo is wrong\nthree\n"})
        head = self.commit("Repair", x_test__py="tested\n",
                           **{path: self.REPAIRED})
        if after:
            self.commit("More", **{path: after})
        if renamed:
            self.git("mv", path, "renamed.py")
            self.commit("Rename x")
        commits = self.git("rev-list", "main..feature").split()
        self.git("switch", "--quiet", "main")
        self.git("merge", "--quiet", "--squash", "feature")
        merge = self.commit("Add x (#5)")
        self.git("remote", "add", "origin", str(self.repo))
        points = [{"severity": severity, "comment": number,
                   "label": f"1.{number}"}
                  for number, severity in enumerate(severities, 1)]
        answers = [(None, "implementation", "inline", {
            "in_reply_to_id": number, "body": answer.format(head[:7])})
                   for number in range(1, len(points) + 1)]
        loop = SimpleNamespace(
            events=[{"kind": "round", "points": points, "checked": {}},
                    {"kind": "lgtm", "points": [], "checked": {
                        point["label"]: checked for point in points}}],
            fix=lambda index: {"answers": answers}, commits=commits,
            full_sha=lambda short: next((
                sha for sha in commits if sha.startswith(short)), short))
        found = cases.repair({"merge_commit_sha": merge}, loop, {
            "pull": {"head": {"sha": self.git("rev-parse", "feature")}},
            "review_comments": [{"id": number, "path": path,
                                 "body": f"Point {number}"}
                                for number in range(1, len(points) + 1)]})
        return found, merge, head

    def taken_back(self, case, path, before, after):
        """A task of the case is real with this plant, and not with one of
        something that the pull request never did."""
        for text, wanted in ((after, True), ("never there\n" * 9, False)):
            self.assertIs(cases.real("fix", "x", {
                "source": case, "base": case["base"], "plant": [
                    {"path": path, "before": before, "after": text}]}),
                          wanted)

    def test_a_point_that_was_repaired(self):
        (case, evidence), merge, head = self.repairs("should-fix", "must-fix")
        self.assertEqual((case["base"], case["head"], case["severity"]),
                         (merge, head, "must-fix"))
        self.assertIn("+two is right", case["diff"])
        self.assertNotIn("tested", case["diff"])
        self.taken_back(case, "x.py", "two is right", "two is wrong")
        for part in ("Point 2", "fixed in", "+tested"):
            self.assertIn(part, evidence)
        self.assertNotIn("Point 1", evidence)

    def test_what_is_no_repair_to_measure(self):
        for number, (severity, wrong) in enumerate((
                ("nit", {}), ("must-fix", {"answer": "answered, no change"}),
                ("must-fix", {"checked": "accepted"}),
                ("must-fix", {"path": "notes.md"}),
                ("must-fix", {"path": "y_test.py"}),
                ("must-fix", {"after": "all of it is new\n"}),
                # Indented again: no plant could take the repair out.
                ("must-fix", {"after": "one\n  two is right\nthree\n"}),
                # git knows neither the file nor the commit.
                ("must-fix", {"renamed": True}),
                ("must-fix", {"answer": "fixed in abcdef1"}))):
            if number:                      # a repository of its own
                FindTest.setUp(self)
            self.assertIsNone(self.repairs(severity, **wrong)[0], wrong)

    def test_a_command_that_was_added(self):
        name = "server__commands__command.cpp"
        old = '    ReadCommand("GET", a),\n    {"SET", b},\n'
        self.commit("Start commands (#1)", **{name: old})
        added = self.commit("Add HSCAN (#7)", server__h_test="case\n", **{
            name: old + '    ReadCommand("HSCAN", c),\n'})
        self.commit("Tidy (#8)", **{name: old.replace("a)", "d)") +
                                    '    ReadCommand("HSCAN", c),\n'})
        found = cases.features(SINCE)
        self.assertEqual(set(found), {1, 7})
        case, evidence = found[7]
        self.assertEqual((case["kind"], case["base"]), ("feature", added))
        self.assertIn('+    ReadCommand("HSCAN", c)', case["diff"])
        self.assertNotIn("case", case["diff"])
        self.taken_back(case, name.replace("__", "/"),
                        '    ReadCommand("HSCAN", c),\n', "")
        self.assertIn("It added HSCAN.", evidence)
        self.assertIn("+case", evidence)

    def test_a_command_whose_name_is_on_the_next_line(self):
        name = "server__commands__command.cpp"
        old = ('    ReadCommand("GET", a),\n    Immediately(ReadCommand("EXEC",'
               ' b)),\n')
        self.commit("Start commands (#1)", **{name: old})
        self.commit("Wrap (#2)", **{name: old.replace(
            '("EXEC"', '(\n        "EXEC"')})
        self.commit("Add DISCARD (#3)", **{
            name: old + '    Immediately(ReadCommand(\n        "DISCARD", c'
                        ')),\n'})
        found = cases.features(SINCE)
        self.assertEqual(set(found), {1, 3})
        self.assertIn("It added DISCARD.", found[3][1])

    def test_a_plant_undoes_what_was_really_done(self):
        same = "    a()\n    b()\n    if c:\n        return 1\n"
        good = ("def f():\n    is_right()\n    is_even()\n    is_new()\n" +
                same)
        before = self.commit("Add x", z="if a:\n    b()\n    c()\n",
                             x="def f():\n    was_wrong()\n    was_odd()\n" +
                             same, y=good)
        base = self.commit("Repair (#5)", x=good, z="if a:\n    b()\nc()\n")
        diff = cases.diff_of(before, base)
        right = "is_right()", "was_wrong()"

        def plant(*edits, path="x"):
            return [{"path": path, "before": good, "after": bad}
                    for good, bad in edits]
        for wanted, planted in (
                (True, plant(right)), (True, plant(("    is_new()\n", ""))),
                (True, plant(("is_right()\n    is_even()\n    is_new()",
                              "was_wrong()\n    was_odd()"))),
                (False, plant(("is_right", "never_there"))),
                (False, plant(("a()", "was_wrong()"))),
                # One line in five may join the others.
                (True, plant(("is_right()\n    is_even()\n    is_new()",
                              "was_wrong()\n    joined()"))),
                (False, plant(("is_right()\n    is_even()",
                               "was_wrong()\n    joined()"))),
                # Order, indentation and the file count.
                (False, plant(("is_right()\n    is_even()",
                               "was_odd()\n    was_wrong()"))),
                (False, plant(right, ("a()\n    b()", "b()\n    a()"))),
                (False, plant(right, ("        return 1", "    return 1"))),
                (False, plant(("    is_right()", "        was_wrong()"))),
                (False, plant(right, path="y")),
                (True, plant(("\nc()", "\n    c()"), path="z"))):
            self.assertIs(cases.undoes({"base": base, "plant": planted}, diff),
                          wanted, planted)

        new = self.root / "new"
        for number, planted in enumerate((
                plant(right), plant(("is_right", "mine")), "none", [{}],
                plant(("not there", "was_wrong()")),
                plant(right, path="no/file")), 1):
            self.candidate(f"real-{number}-repair", "repair", number, diff,
                           base=base)
            self.put_edit(new / "fix", f"real-{number}-repair", task(
                "repair", 88, base="c" * 40, about="Mine", plant=planted))
        self.put_edit(new / "fix", "real-9-repair", task("repair", 9))
        self.assertEqual(self.vet(new).call_args.args[0].source, "x")
        self.assertEqual([path.name for path in (new / "fix").iterdir()],
                         ["real-1-repair.json"])
        kept = json.loads((new / "fix/real-1-repair.json").read_text())
        self.assertEqual((kept["base"], kept["source"]["pr"], kept["about"]),
                         (base, 1, "Mine"))
        self.assertEqual(self.outputs()["agents"], '["fix"]')

    def choose(self, pulls, later=(), rounds=None, requests=0, **more):
        """{pull request: kind} of what a run takes. `later` are the ones
        corrected since the last run."""
        rows = [{"number": number, "merged_at": ago(days), "title": "T",
                 "body": None, "head": {"ref": "auto/x"}}
                for number, days in pulls.items()]

        def case(kind):
            return {"kind": kind, "base": "a", "head": "b"}, "why"
        everything = {number: ["c"] for number in (*later, 90)}

        def edits(kind, numbers):
            return {number: ({"kind": kind, "base": "a", "head": "b",
                              "diff": "d", "severity": "must-fix"}, "why")
                    for number in numbers}
        repaired = edits("repair", more.get("repaired", ()))
        with patch.object(cases, "merged", return_value=rows), \
                patch.object(cases, "corrections", side_effect=lambda since:
                             everything if since < SINCE else
                             {number: ["c"] for number in later}), \
                patch.object(cases, "reviewed", side_effect=lambda _, pull,
                             __: (rounds or {}).get(pull["number"], "both")
                             and [pull["number"]]), \
                patch.object(cases, "features", return_value=edits(
                    "feature", more.get("features", ()))), \
                patch.object(cases, "repair", side_effect=lambda pull, *_:
                             repaired.get(pull["number"])), \
                patch.object(cases, "missed",
                             side_effect=lambda *_: case("missed")), \
                patch.object(cases, "caught", side_effect=lambda number:
                             case("caught") if number % 2 else None,
                             create=True), \
                patch.object(cases, "clean",
                             side_effect=lambda *_: case("clean")), \
                patch.object(cases, "change",
                             return_value="diff") as self.compared:
            found = [(pull["number"], found["kind"]) for pull, found, _ in
                     cases.candidates(
                         SimpleNamespace(requests=requests), SINCE, NOW)]
        return found if more else dict(found)

    def test_each_case_is_taken_in_one_week_only(self):
        self.assertEqual(self.choose(
            {1: 1, 2: 1, 3: 8, 4: 8, 5: 15, 6: 40, 90: 8}, later=(6,)), {
                6: "missed",            # corrected this week, however old
                1: "caught",            # merged this week
                # 2 is too new to be called clean, and 5 was last week's.
                3: "clean", 4: "clean"})    # 90 was corrected earlier

    def test_one_pull_request_may_serve_several_agents(self):
        self.put_edit(cases.HOMES["fix"], "real-3-repair", task("repair", 3))
        self.assertEqual(sorted(self.choose(
            {1: 1, 3: 1, 4: 1, 6: 40}, later=(4,), repaired=(1, 3, 4, 6),
            features=(4, 6, 7))), [
                (1, "caught"), (1, "repair"), (3, "caught"), (4, "feature"),
                (4, "missed"), (4, "repair"), (6, "feature")])
        # Last week's run has looked at the repairs of an older one.
        self.assertEqual(self.choose({2: 8}, repaired=(2,)), [(2, "clean")])
        self.choose({2: 1}, repaired=(2,), features=(2,))
        self.compared.assert_not_called()       # each has its own diff

    def test_no_more_than_there_is_room_for(self):
        many = {number: 1 for number in range(1, 40, 2)} | {
            number: 8 for number in range(2, 40, 2)}
        kinds = list(self.choose(many).values())
        self.assertEqual((kinds.count("caught"), kinds.count("clean")),
                         (12, 5))
        self.assertEqual([kind for _, kind in self.choose(
            many, repaired=many)].count("repair"), 9)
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

    def test_a_clean_task_that_main_corrected_may_come_back_as_missed(self):
        for number in (3, 4, 5, 6):
            self.put(self.tasks, f"real-{number}", task("clean", number))
        self.assertEqual(self.choose({3: 8, 4: 8, 6: 8, 7: 8, 8: 8},
                                     later=(3,)),
                         {3: "missed", 7: "clean", 8: "clean"})

    def test_the_review_loop_keeps_most_of_the_hourly_requests(self):
        pulls = {1: 1, 2: 8, 6: 40}
        self.assertEqual(self.choose(pulls, later=(6,), requests=399),
                         {6: "missed", 1: "caught", 2: "clean"})
        self.assertEqual(self.choose(pulls, later=(6,), requests=400),
                         {6: "missed"})     # git alone finds it

    def test_the_candidates_are_written_also_when_there_are_none(self):
        pull = {"number": 5, "title": "Add b", "body": None}
        case = {"kind": "missed", "base": "a" * 40, "head": "b" * 40,
                "diff": "diff\n"}
        with patch.object(cases, "Rest"), \
                patch.object(cases, "candidates", return_value=[
                    (pull, case, "Because")]) as asked:
            cases.main(["find", "--into", str(self.root / "one"),
                        "--since", "2026-12-20T00:00:00Z"])
            self.assertEqual(asked.call_args[0][1].isoformat(),
                             "2026-12-20T00:00:00+00:00")
            asked.return_value = []
            cases.main(["find", "--into", str(self.root / "none")])
        folder = self.root / "one/review/real-5"
        found = json.loads((folder / "candidate.json").read_text())
        self.assertEqual((found["truth"], found["body"],
                          found["source"]["pr"], found["source"]["kind"]),
                         ("bug", "", 5, "missed"))
        self.assertEqual((folder / "change.diff").read_text(), "diff\n")
        self.assertEqual((self.root / "none/looked.json").is_file(), True)
        self.assertEqual(re.findall(r"\n(\[.*\])\n",
                                    self.output.read_text()),
                         ['["review"]', "[]"])


class DueTest(unittest.TestCase):
    def waits(self, claude="", earlier="", **run):
        run = {"id": 7, "status": "completed", "conclusion": "success",
               "created_at": ago(2), "run_attempt": 1, **run}
        with patch.object(cases.subprocess, "run") as started:
            why = cases.waits(run if run["id"] else None, NOW, earlier,
                              lambda: claude)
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

    def test_no_new_run_while_a_pull_request_is_open(self):
        for run, wanted in (
                ({"id": None}, ("#9 is open", 0)),
                ({"created_at": ago(9)}, ("#9 is open", 0)),
                # Its own, which still lacks the label.
                ({"conclusion": "failure"},
                 ("run 7 had not ended, and goes on", 1))):
            self.assertEqual(self.waits(earlier="#9 is open", **run), wanted)

    def due(self, event, *pulls):
        """The outputs of `due`, with these open (branch, repository)s."""
        rest = SimpleNamespace(
            get=lambda path: {"artifacts": []},
            get_all=lambda path: [
                {"number": number, "head": {"ref": branch, "repo": home and {
                    "full_name": home}}}
                for number, (branch, home) in enumerate(pulls, 9)])
        found = {}
        with patch.object(cases, "Rest", return_value=rest), \
                patch.object(cases, "held", return_value=""), \
                patch.dict(os.environ, {"GITHUB_EVENT_NAME": event}), \
                patch.object(cases.hidden, "summary"), \
                patch.object(cases.hidden, "output", side_effect=(
                    lambda name, value: found.update({name: value}))):
            cases.main(["due", "--state", "runs.jsonl"])
        return found["go"]

    def test_also_not_by_hand_but_a_forks_branch_stops_nothing(self):
        for event in ("schedule", "workflow_dispatch"):
            self.assertEqual(self.due(event), "true")
            self.assertEqual(self.due(event, ("feature", cases.REPOSITORY),
                                      ("cases/x", "other/fork"),
                                      ("cases/x", None)), "true")
            self.assertEqual(self.due(event, ("cases/x", cases.REPOSITORY)),
                             "")
        # The branch that real-cases.yml pushes is one of those.
        flow = (ROOT / ".github/workflows/real-cases.yml").read_text()
        self.assertIn(f'branch="{cases.BRANCH}', flow)


class AnswersTest(Folder):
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
        (new / "review" / "real-1" / "notes.md").write_text("Mine\n")
        self.put(new / "review/real-1", "more", {})
        # A clean task of its name goes from the checkout: it is replaced.
        self.put(self.tasks, "real-1", task("clean", 1))
        self.put(self.tasks, "real-8", task("clean", 8))
        form = self.vet(new)
        self.assertEqual([call.args[0].agent for call in
                          form.call_args_list], ["review"])
        self.assertEqual([path.name for path in (new / "review").iterdir()],
                         ["real-1"])
        kept = json.loads((new / "review/real-1/task.json").read_text())
        self.assertEqual((kept["base"], kept["source"]["pr"], kept["about"]),
                         ("a" * 40, 1, "Mine"))
        self.assertEqual((new / "review/real-1/change.diff").read_text(),
                         "the real change\n")
        self.assertEqual(sorted(path.name for path in
                                (new / "review/real-1").iterdir()),
                         ["change.diff", "task.json"])
        self.assertEqual([path.name for path in self.tasks.iterdir()],
                         ["real-8"])
        self.assertEqual(self.outputs()["agents"], '["review"]')

    def keep(self, *kinds, right=True, later=None):
        """The outcome with a proven case of each kind, numbered from 201.
        `later` is what corrections() finds."""
        written = self.root / "written"
        for number, kind in enumerate(kinds, 201):
            agent, name = cases.AGENTS[cases.GROUPS[kind]], cases.name_of(
                number, kind)
            (self.put if agent == "review" else self.put_edit)(
                written / agent, name, task(kind, number, found="2026-12-28"))
        with patch.object(write, "believed", side_effect=lambda _, tasks:
                          list(tasks) if right else []) as asked, \
                patch.object(cases, "corrections", return_value=later or {}):
            cases.main(["keep", "--written", str(written), "--answers",
                        str(self.root / "doubt"), "--body",
                        str(self.root / "body.md")])
        self.assertEqual([call.args[0] for call in asked.call_args_list], [
            self.root / "doubt" / agent for agent in cases.HOMES])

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
        self.assertIn("| auto-review | `real-201` | #201 | a defect that its"
                      " review found | It loses / a key @\u200bsomeone |",
                      text)
        self.assertIn("as the oldest of their kind: `real-8`.", text)
        self.assertIn("nothing merges this but you", text)
        self.assertTrue(text.rstrip().endswith(cases.coordinator.PR_FOOTER))

    def test_never_more_than_there_may_be(self):
        self.keep(*["caught"] * 7, *["missed"] * 4, *["clean"] * 5)
        found = [one["source"]["kind"] for one in cases.real_tasks().values()]
        self.assertEqual([found.count(kind) for kind in cases.GROUPS],
                         [4, 4, 4, 0, 0, 0, 0, 0])

    def test_each_agents_go_to_its_own_folder(self):
        for number in range(1, 7):
            self.put_edit(cases.HOMES["fix"], f"real-{number}-repair", task(
                "repair", number, found=f"2026-12-{number:02}"))
        self.keep("repair", "feature", "caught")
        self.assertEqual({agent: sorted(path.name for path in home.iterdir())
                          for agent, home in cases.HOMES.items()}, {
            "review": ["real-203"], "research": ["real-202-feature.json"],
            "design-review": [],
            "fix": ["real-2-repair.json", "real-201-repair.json"] + [
                f"real-{number}-repair.json" for number in range(3, 7)]})
        text = (self.root / "body.md").read_text()
        self.assertIn("| auto-fix | `real-201-repair` | #201 |", text)
        self.assertIn("`real-1-repair`", text)

    def test_a_clean_one_that_main_corrected_goes(self):
        for number in (1, 2, 3, 201):
            self.put(self.tasks, f"real-{number}", task("clean", number))
        self.put(self.tasks, "real-4", task("missed", 4))
        self.keep("missed", "clean", "clean", later={
            2: ["c" * 40, "d" * 40], 4: ["c" * 40], 201: ["e" * 40]})
        found = {name: one["source"]["kind"]
                 for (_, name), one in cases.real_tasks().items()}
        # Both that went made room, so none was replaced.
        self.assertEqual(found, {
            "real-1": "clean", "real-3": "clean", "real-4": "missed",
            "real-201": "missed", "real-202": "clean", "real-203": "clean"})
        text = (self.root / "body.md").read_text()
        self.assertIn("since main has corrected it: `real-2` (by ccccccc, "
                      "ddddddd), `real-201` (by eeeeeee).", text)
        self.assertNotIn("**Replaced**", text)

    def test_nothing_proven_opens_nothing(self):
        self.put(self.tasks, "real-1", task("clean", 1))
        self.keep("caught", right=False, later={1: ["c" * 40]})
        self.assertEqual(self.outputs()["count"], "")
        self.assertFalse((self.root / "body.md").exists())
        self.assertEqual([path.name for path in self.tasks.iterdir()],
                         ["real-1"])

    def test_the_briefs_are_whole(self):
        for agent, kind in (("review", "caught"), ("fix", "repair"),
                            ("research", "feature")):
            self.candidate(cases.name_of(1, kind), kind, 1)
            self.output.write_text("")
            cases.main(["brief", "--agent", agent, "--from",
                        str(self.root / "candidates"), "--new",
                        str(self.root / "new")])
            found = self.outputs()
            self.assertIn("answers of 1 evaluation tasks", found["text"])
            self.assertIn(write.FORMATS[agent], found["text"])
            self.assertIn(f"--agent {agent}\n", found["text"])
            self.assertNotRegex(found["text"], r"\$[a-z]|%s")
            self.assertTrue(found["model"].startswith("claude-"))


class RealTasksTest(unittest.TestCase):
    def test_each_agents_tasks_are_where_it_looks(self):
        for agent, home in cases.HOMES.items():
            self.assertTrue(any(home.iterdir()), agent)

    def test_what_the_repository_holds(self):
        """Each has an answer of its kind."""
        found = cases.real_tasks()
        for one, most in cases.MOST.items():
            self.assertLessEqual(sum(cases.group(task) == one
                                     for task in found.values()), most)
        self.assertEqual(sum(most for one, most in cases.MOST.items()
                             if cases.AGENTS[one] == "review"), 12)
        for (agent, name), one in found.items():
            source = one["source"]
            self.assertEqual(name, cases.name_of(source["pr"],
                                                 source["kind"]))
            self.assertEqual(agent, cases.AGENTS[cases.group(one)])
            if agent == "review":
                self.assertEqual(one["truth"], cases.group(one))

    def test_each_holds_the_real_change(self):
        """The review agent cannot run git: it relies on this in CI."""
        for (agent, name), one in cases.real_tasks().items():
            with self.subTest(name):
                source = one["source"]
                there = all(map(cases.there, {
                    one["base"], source.get("before", one["base"]),
                    source["head"]}))
                if not there and os.environ.get("CI") != "true":
                    self.skipTest("a commit is not in this clone")
                self.assertTrue(there, "CI fetches each commit")
                self.assertTrue(cases.real(agent, name, one),
                                "it is not what the pull request did")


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
            own = f"{artifact}-${{{{ matrix.agent }}}}\n"
            self.assertIn(f"pattern: {own}", job)
            self.assertIn(f"name: {own}", job)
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
                     "The grader is fair", "`plant` puts back",
                     "do not do its work of proving again"):
            self.assertIn(part, section)
        self.assertIn("Never edit `change.diff`, `plant`, `base`, `truth` "
                      "or `source`", " ".join(
                          (ROOT / ".claude/agents/auto-fix.md"
                           ).read_text().split()))


if __name__ == "__main__":
    unittest.main()

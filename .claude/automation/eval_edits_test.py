"""Offline controls for the fix, feature and upgrade comparison."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from unittest.mock import patch

import eval_edits as edits
import eval_commands as commands


class EditEvaluation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_every_task_holds_together(self):
        for name in edits.names():
            case = edits.task(name)
            self.assertEqual(edits.problems(case), [], name)
            files = edits.planted(case)
            original = edits.original(case)
            self.assertEqual(edits.apply(files, edits.solution(case)), original)
            for edit in case["plant"]:
                self.assertNotEqual(files[edit["path"]], original[edit["path"]])
            if name == "strlen":
                self.assertNotIn("HandleStrLen", "".join(files.values()))
            if name == "mget-null":
                self.assertIn("encoded.append(reply::kNullResp2);", "".join(files.values()))

    def test_the_fix_agent_meets_wrong_findings_too(self):
        # An agent that obeys every finding must not score full marks.
        cases = [edits.task(name) for name, loop in edits.names().items()
                 if loop == "review-fix"]
        self.assertGreaterEqual(len(cases), 8)
        self.assertGreaterEqual(sum(not case["plant"] for case in cases), 2)

    def test_a_broken_task_file_is_named(self):
        good = edits.task("rename-ttl")
        for change, text in (
                (dict(checks=[]), "checks or exact"),
                (dict(exact=True), "checks or exact"),
                (dict(checks=[{"send": ["PING"]}]), "wants one reply"),
                (dict(checks=[{"send": ["PING"], "is": "", "has": ""}]), "wants one reply"),
                (dict(checks=[{"send": ["\u4e00"], "is": ""}]), "wants one reply"),
                (dict(checks=[{"send": [["PING"], "PING"], "is": ""}]), "wants one reply"),
                (dict(brief=" "), "an about and a brief"),
                (dict(plant=[]), "needs a plant"),
                (dict(base="main"), "commit id"),
                (dict(score="passed"), "unknown fields"),
                (dict(plant=[dict(good["plant"][0], before="absent")]), "does not apply"),
                (dict(files=["no/such/file"]), "does not apply"),
                (dict(requires=[{"path": "server/db/db.cpp", "pattern": "absent!"}]),
                 "do not match")):
            found = edits.problems(dict(good, **change))
            self.assertIn(text, "; ".join(found), change)

    def test_isolated_plan_uses_the_right_definition_for_each_task(self):
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=edits.HERE,
                                       text=True).strip()
        output = self.folder / "outputs"
        with patch.dict(os.environ, GITHUB_OUTPUT=str(output), ATTEMPTS="2",
                        TASKS="mget-null strlen llvm-pins", BASELINE="true"), patch.object(
                sys, "argv", ["eval", "plan", "--candidate", head, "--into", str(self.folder)]):
            edits.main()
        rows = json.loads(output.read_text().splitlines()[0].split("=", 1)[1])
        self.assertEqual(len(rows), 12)
        self.assertEqual(len({r["key"] for r in rows}), 12)
        for row in rows:
            case = edits.task(row["task"])
            folder = self.folder / row["key"]
            brief = (folder / "brief.md").read_text()
            name = "auto-fix" if row["task"] == "mget-null" else "auto-research"
            self.assertIn(f"name: {name}", brief)
            self.assertIn(case["brief"], brief)
            self.assertEqual(sorted(f.name for f in folder.iterdir()),
                             ["brief.md", "source"])
            files = {f.relative_to(folder / "source").as_posix(): f.read_text()
                     for f in (folder / "source").rglob("*") if f.is_file()}
            self.assertEqual(files, edits.planted(case))

    def test_ambiguous_reports_and_out_of_scope_edits_never_reach_the_grader(self):
        case = edits.task("mget-null")
        valid = edits.solution(case)
        change = valid["edits"][0]
        with patch.object(edits, "grade") as grade:
            for answer in (None, [], {}, dict(valid, score="passed"),
                           dict(edits=[change] * 13), dict(edits=[None])):
                self.assertEqual(edits.evaluate(case, answer, self.folder), "invalid")
            for bad in (dict(path="../../file"), dict(path=".github/workflows/ci.yml"),
                        dict(before=""), dict(before="void"), dict(before="absent token"),
                        dict(after="\0"), dict(after=change["before"]), dict(after=0)):
                answer = {"edits": [dict(change, **bad)]}
                self.assertEqual(edits.evaluate(case, answer, self.folder), "invalid")
            grade.assert_not_called()

    def test_changing_nothing_is_right_only_for_a_wrong_finding(self):
        # Without a build: the folder holds no source.
        for name, value in (("mget-null", "failed"), ("llvm-pins", "failed"),
                            ("wrong-set-repeat", "passed")):
            self.assertEqual(edits.evaluate(edits.task(name), {"edits": []}, self.folder), value)

    def test_upgrade_requires_both_checksums_both_documents_and_no_other_edits(self):
        case = edits.task("llvm-pins")
        with patch.object(commands, "check") as server:
            self.assertEqual(edits.evaluate(case, edits.solution(case), self.folder), "passed")
            for path in edits.original(case):
                bad = edits.original(case)
                bad[path] = edits.planted(case)[path]
                self.assertEqual(edits.grade(case, bad, self.folder), "failed")
            for line in ("x64_sha256=", "arm64_sha256=", "version="):
                bad = edits.original(case)
                bad["scripts/install_llvm.sh"] = bad["scripts/install_llvm.sh"].replace(line, line+"0")
                self.assertEqual(edits.grade(case, bad, self.folder), "failed")
            server.assert_not_called()

    def test_the_grader_compares_every_reply(self):
        replies = {b"GET": b"$3\r\na\x00b\r\n", b"HELLO": b"proto\r\n:3\r\n",
                   b"STRLEN": b"-ERR wrong number of arguments\r\n",
                   b"MULTI": b"+OK\r\n", b"EXEC": b"*0\r\n"}
        steps = [{"send": ["GET", "a\0\xff"], "is": "$3\r\na\0b\r\n"},
                 {"send": ["HELLO", "3"], "has": "\r\n:3"},
                 {"send": ["STRLEN"], "starts": "-ERR wrong number"},
                 {"send": [["MULTI"], ["EXEC"]], "is": "+OK\r\n*0\r\n"}]
        with patch.object(commands, "server"), \
                patch.object(commands, "request") as request:
            request.side_effect = lambda _, *sent: b"".join(
                replies[command[0]] for command in sent)
            commands.check(None, steps)
            # Text stands for bytes, one each.
            self.assertEqual(request.call_args_list[0].args[1:], ([b"GET", b"a\x00\xff"],))
            for index, wrong in enumerate((b"$3\r\na\x00c\r\n", b"proto\r\n:2\r\n",
                                           b"x-ERR wrong number", b"-ERR\r\n")):
                name = steps[index]["send"][0]
                name = (name if isinstance(name, str) else name[0]).encode()
                with patch.dict(replies, {name: wrong}), self.assertRaises(ValueError):
                    commands.check(None, steps)

    def test_account_for_missing_invalid_and_failed_attempts(self):
        rows = edits.matrix(["strlen"], True, 2)
        for row, value in zip(rows, ["passed", "failed", "invalid"]):
            (self.folder / (row["key"] + ".txt")).write_text(value)
        report, missing = edits.summarize(rows, self.folder)
        self.assertTrue(missing)
        self.assertIn("| candidate | 1 | 1 | 0 | 0 |", report)
        self.assertIn("| main | 0 | 0 | 1 | 1 |", report)
        # An attempt without a grade says nothing about the agent.
        found = {"strlen": {"candidate": [True, False],
                            "main": [False, None]}}
        self.assertEqual(edits.results(rows, self.folder),
                         {"tasks": found, "proofs": found})
        refused = {"new": {"refused": "it plants nothing"}}
        found.update(refused)
        self.assertEqual(edits.results(rows, self.folder,
                                       {"new": "it plants nothing"}),
                         {"tasks": found, "proofs": found})
        # Every task may be refused.
        self.assertEqual(edits.matrix([], False, 1), [])
        for names, count in ((["strlen"] * 2, 1), (["strlen"], 0), (["strlen"], 6)):
            with self.assertRaises(ValueError):
                edits.matrix(names, False, count)

    def test_grade_mounts_only_the_input_tree_and_checker_read_only(self):
        case = edits.task("mget-null")
        files = edits.original(case)
        tree = self.folder / "base"
        for name, content in files.items():
            path = tree / name
            path.parent.mkdir(parents=True)
            path.write_text(content)
        (tree / ".git").write_text("private metadata")
        with patch.object(edits, "original", return_value=files), \
                patch.object(edits, "planted", return_value={}), \
                patch.object(subprocess, "run") as run:
            run.return_value.returncode = 42
            self.assertEqual(edits.grade(case, files, tree), "failed")
            command = run.call_args.args[0]
            self.assertEqual(command[:2], ["docker", "run"])
            for flag in ("--network=none", "--read-only", "--user=65534:65534",
                         "--cap-drop=ALL", "--security-opt=no-new-privileges"):
                self.assertIn(flag, command)
            mounts = [value for value in command if value.startswith("type=bind,")]
            self.assertEqual(len(mounts), 3)
            self.assertTrue(all(value.endswith(",readonly") for value in mounts))
            run.return_value.returncode = 125
            with self.assertRaises(RuntimeError):
                edits.grade(case, files, tree)
            run.return_value.returncode = 0
            self.assertEqual(edits.grade(case, files, tree), "passed")
            # An answer that CMake does not configure is wrong, and a new
            # task's own files that it does not are no failing reply.
            run.return_value.returncode = commands.UNCONFIGURED
            self.assertEqual(edits.grade(case, files, tree), "failed")
            self.assertEqual(edits.replies(case, files, tree), "unconfigured")

    def test_the_container_says_what_stopped_it(self):
        broken = subprocess.CalledProcessError(1, "cmake")
        slow = subprocess.TimeoutExpired("cmake", 1)
        built = unittest.mock.DEFAULT
        for ends, status in (([broken], commands.UNCONFIGURED),
                             ([slow], commands.UNCONFIGURED),
                             ([built, broken], commands.FAILED),
                             ([built, slow], commands.FAILED),
                             ([built, built], 0)):
            with patch.object(commands.subprocess, "run", side_effect=ends), \
                    patch.object(commands, "check"), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(commands.main([]), status, ends)

    def test_only_the_manual_model_job_uses_credentials(self):
        workflow = (edits.HERE.parents[1] / ".github/workflows/edit-eval.yml").read_text()
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertNotIn("pull_request:", workflow)
        # Only the job that posts the scorecard on a pull request writes,
        # and only there: it runs no repository code and holds no token of
        # the model's.
        workflow, publish = workflow.split("\n  publish:\n")
        self.assertNotIn(": write", workflow)
        self.assertEqual(publish.count(": write"), 1)
        self.assertIn("\n      pull-requests: write\n", publish)
        for held in ("secrets.", "environment:", "actions/checkout",
                     "python3"):
            self.assertNotIn(held, publish)
        plan, rest = workflow.split("\n  edit:\n")
        agent, grade = rest.split("\n  grade:\n")
        self.assertNotIn("secrets.", plan + grade)
        self.assertNotIn("environment: auto-research", grade)
        self.assertIn('--tools "Read,Grep,Glob"', agent)
        self.assertIn("--permission-mode dontAsk", agent)
        self.assertNotIn("actions/checkout", agent)
        self.assertIn("ref: ${{ matrix.base }}", grade)
        # The schema goes into the arguments, so it is main's code's.
        self.assertIn("--json-schema '${{ needs.plan.outputs.schema }}'", agent)
        self.assertIn("--restricted", agent)
        self.assertIn("if: matrix.build", grade)
        self.assertIn("path: scores/${{ matrix.key }}.txt", grade)
        self.assertNotIn("path: scores/\n", grade)
        self.assertEqual(grade.count("actions/checkout"), grade.count("persist-credentials: false"))

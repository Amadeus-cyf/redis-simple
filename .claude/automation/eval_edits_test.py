"""Offline controls for the fix, feature and upgrade comparison."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import eval_edits as edits
import eval_commands as commands


class EditEvaluation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_all_plants_are_real_changes_and_reversible(self):
        for name in edits.CHECKS:
            case = edits.task(name)
            files = edits.planted(case)
            original = edits.original(case)
            self.assertTrue(all(text != original[path] for path, text in files.items()))
            self.assertEqual(edits.apply(files, edits.solution(case)), original)
            if name == "strlen":
                self.assertNotIn("HandleStrLen", "".join(files.values()))
            if name == "mget-null":
                self.assertIn("encoded.append(reply::kNullResp2);", "".join(files.values()))

    def test_isolated_plan_uses_the_right_definition_for_each_task(self):
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=edits.HERE,
                                       text=True).strip()
        output = self.folder / "outputs"
        with patch.dict(os.environ, GITHUB_OUTPUT=str(output), ATTEMPTS="2",
                        TASKS="", BASELINE="true"), patch.object(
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
                             ["brief.md", "schema.json", "source"])
            files = {f.relative_to(folder / "source").as_posix(): f.read_text()
                     for f in (folder / "source").rglob("*") if f.is_file()}
            self.assertEqual(files, edits.planted(case))

    def test_ambiguous_reports_and_out_of_scope_edits_never_reach_the_grader(self):
        case = edits.task("mget-null")
        valid = edits.solution(case)
        change = valid["edits"][0]
        with patch.object(edits, "grade") as grade:
            for answer in (None, [], {"edits": []}, dict(valid, score="passed"),
                           dict(edits=[change] * 13), dict(edits=[None])):
                self.assertEqual(edits.evaluate(case, answer, self.folder), "invalid")
            for bad in (dict(path="../../file"), dict(path=".github/workflows/ci.yml"),
                        dict(before=""), dict(before="void"), dict(before="absent token"),
                        dict(after="\0"), dict(after=change["before"]), dict(after=0)):
                answer = {"edits": [dict(change, **bad)]}
                self.assertEqual(edits.evaluate(case, answer, self.folder), "invalid")
            grade.assert_not_called()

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

    def test_protocol_grader_distinguishes_nulls_and_lengths(self):
        for task in ("mget-null", "strlen"):
            calls = []

            def server(_, op, *args):
                calls.append(op)
                if op == b"HELLO":
                    return b"proto\r\n:3\r\n"
                if op == b"MGET":
                    null = b"_\r\n" if b"HELLO" in calls else b"$-1\r\n"
                    return b"*5\r\n" + null + b"$3\r\na\x00b\r\n" + null + b"$0\r\n\r\n" + null
                if op == b"STRLEN":
                    if len(args) != 1:
                        return b"-ERR wrong number"
                    return {b"absent": b":0\r\n", b"list": b"-WRONGTYPE ",
                            b"int": b":4\r\n", b"empty": b":0\r\n", b"v": b":3\r\n"}[args[0]]
                return {b"SET": b"+OK\r\n", b"RPUSH": b":1\r\n", b"GET": b"$3\r\na\x00b\r\n",
                        b"EXISTS": b":0\r\n"}[op]

            with patch.object(commands, "server"), patch.object(commands, "request") as request:
                request.side_effect = server
                commands.check(None, task)
                self.assertEqual(calls.count(b"MGET"), 2)
                self.assertEqual(calls.count(b"STRLEN"), 14 if task == "strlen" else 0)
                calls.clear()
                request.side_effect = lambda *a: server(*a).replace(b"_\r\n", b"$-1\r\n")
                with self.assertRaises(ValueError):
                    commands.check(None, task)

    def test_account_for_missing_invalid_and_failed_attempts(self):
        rows = edits.matrix(["strlen"], True, 2)
        for row, value in zip(rows, ["passed", "failed", "invalid"]):
            (self.folder / (row["key"] + ".txt")).write_text(value)
        report, missing = edits.summarize(rows, self.folder)
        self.assertTrue(missing)
        self.assertIn("| candidate | 1 | 1 | 0 | 0 |", report)
        self.assertIn("| main | 0 | 0 | 1 | 1 |", report)
        for names, count in ((["strlen"] * 2, 1), (["strlen"], 0), ([], 1), (["strlen"], 6)):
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
                patch.object(subprocess, "run") as run:
            run.return_value.returncode = 42
            self.assertEqual(edits.grade(case, files, tree), "failed")
            command = run.call_args.args[0]
            self.assertEqual(command[:2], ["docker", "run"])
            for flag in ("--network=none", "--read-only", "--user=65534:65534",
                         "--cap-drop=ALL", "--security-opt=no-new-privileges"):
                self.assertIn(flag, command)
            mounts = [value for value in command if value.startswith("type=bind,")]
            self.assertEqual(len(mounts), 2)
            self.assertTrue(all(value.endswith(",readonly") for value in mounts))
            run.return_value.returncode = 125
            with self.assertRaises(RuntimeError):
                edits.grade(case, files, tree)
            run.return_value.returncode = 0
            self.assertEqual(edits.grade(case, files, tree), "passed")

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
        self.assertIn("needs.plan.outputs.base", grade)
        self.assertIn("path: scores/${{ matrix.key }}.txt", grade)
        self.assertNotIn("path: scores/\n", grade)
        self.assertEqual(grade.count("actions/checkout"), grade.count("persist-credentials: false"))

"""Offline controls for the fix, feature and upgrade comparison."""

import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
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
                (dict(checks=[]), "one of checks, unit and exact"),
                (dict(exact=True), "one of checks, unit and exact"),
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

    def scripts(self):
        """A repository with a script at two commits, a clone of it, and a
        task on each commit that a unit test grades."""
        repo, clone = self.folder / "repo", self.folder / "clone"

        def git(*arguments, cwd=repo):
            return subprocess.run(
                ["git", "-c", "user.name=t", "-c", "commit.gpgsign=false",
                 "-c", "user.email=t@example.invalid", *arguments], cwd=cwd,
                check=True, capture_output=True, text=True).stdout.strip()
        git("init", "--quiet", "-b", "main", str(repo), cwd=self.folder)
        cases = []
        for name in ("one", "two"):         # each has a script of its own
            folder = repo / "autoloop/engine"
            if folder.exists():
                git("rm", "--quiet", "-r", "autoloop")
            folder.mkdir(parents=True)
            (folder / f"{name}.py").write_text("RIGHT = 1\n")
            git("add", "--all")
            git("commit", "--quiet", "--message", name)
            cases.append(edits.case_of(name, "review-fix", {
                "base": git("rev-parse", "HEAD"), "plant": [{
                    "path": f"autoloop/engine/{name}.py",
                    "before": "RIGHT = 1", "after": "RIGHT = 2"}],
                "unit": {"run": "T.test", "test":
                         "import unittest\nclass T(unittest.TestCase):\n"
                         f"  def test(self):\n    import {name}\n"
                         f"    self.assertEqual({name}.RIGHT, 1)\n"}}))
        git("clone", "--quiet", str(repo), str(clone), cwd=self.folder)
        here = patch.object(edits, "HERE", repo)
        here.start()
        self.addCleanup(here.stop)
        return cases, clone

    def test_each_task_is_verified_at_its_own_base(self):
        cases, clone = self.scripts()
        with patch.object(edits.time, "sleep"):
            for case in cases:
                self.assertTrue(edits.verify(case, clone), case["name"])
                blind = dict(case, unit=dict(case["unit"], test=case["unit"][
                    "test"].replace(
                        "RIGHT, 1", f"RIGHT, {case['name']}.RIGHT")))
                self.assertFalse(edits.verify(blind, clone), case["name"])

    def test_a_test_that_hangs_does_not_pass_and_stays_nowhere(self):
        (case, _), clone = self.scripts()
        case["unit"]["test"] = case["unit"]["test"].replace(
            "    import one", "    import time; time.sleep(60)")
        with patch.object(edits.time, "sleep"), \
                patch.object(edits, "UNIT_SECONDS", 0.5):
            self.assertFalse(edits.verify(case, clone))
        self.assertEqual([path.name for path in (
            clone / "autoloop/engine").iterdir()], ["one.py"])

    def test_verify_never_checks_out_in_the_repository_itself(self):
        for source in ([], ["--source", str(edits.HERE.parent)]):
            with patch.object(sys, "argv", ["x", "verify", *source]), \
                    patch.object(edits, "verify") as ran, \
                    contextlib.redirect_stderr(io.StringIO()) as said, \
                    self.assertRaises(SystemExit):
                edits.main()
            ran.assert_not_called()
            self.assertIn("a clone of its own", said.getvalue())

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

    def graded(self, grade=edits.grade, build=0, check=0, running=True,
               start=0):
        """`grade`'s answer on good files, with docker's exit statuses,
        and the docker commands it ran."""
        case = edits.task("mget-null")
        files = edits.original(case)
        tree = Path(tempfile.mkdtemp(dir=self.folder))
        for name, content in files.items():
            path = tree / name
            path.parent.mkdir(parents=True)
            path.write_text(content)
        (tree / ".git").write_text("private metadata")
        ran = []

        def run(command, **options):
            ran.append(command)
            status = (build if "build" in command else
                      check if "/checks.json" in command else
                      start if "--detach" in command else 0)
            if "build" in command and not status:
                options["stdout"].write(b"the server")
            if status and options.get("check"):
                raise subprocess.CalledProcessError(status, command)
            return subprocess.CompletedProcess(
                command, status, stdout=f"{str(running).lower()}\n")

        with patch.object(edits, "original", return_value=files), \
                patch.object(edits, "planted", return_value={}), \
                patch.object(subprocess, "run", side_effect=run):
            try:
                return grade(case, files, tree), ran
            except (RuntimeError, subprocess.CalledProcessError) as error:
                return type(error).__name__, ran

    def test_the_server_never_holds_the_replies_it_should_give(self):
        result, ran = self.graded()
        self.assertEqual(result, "passed")
        build, server, check, remove = ran
        for command in (build, server, check):
            self.assertEqual(command[:2], ["docker", "run"])
            for flag in ("--read-only", "--user=65534:65534",
                         "--cap-drop=ALL", "--security-opt=no-new-privileges",
                         "--pull=never"):
                self.assertIn(flag, command)

        def mounted(command):
            found = [value for value in command
                     if value.startswith("type=bind,")]
            self.assertTrue(all(value.endswith(",readonly")
                                for value in found))
            return {value.split("dst=")[1].split(",")[0] for value in found}

        self.assertEqual(mounted(build), {"/source", "/check.py"})
        self.assertEqual(mounted(server), {"/server"})
        self.assertEqual(mounted(check), {"/check.py", "/checks.json"})
        name = server[server.index("--name") + 1]
        self.assertIn("--network=none", build)
        self.assertIn("--network=none", server)
        # Only the server's loopback, and no other part of it.
        self.assertIn(f"--network=container:{name}", check)
        self.assertEqual([part for command in ran for part in command
                          if part.startswith(("--pid", "--ipc",
                                              "--volumes-from"))],
                         ["--pids-limit=128"] * 3)
        self.assertEqual(remove, ["docker", "rm", "--force", name])

    def test_only_the_code_can_fail_an_answer(self):
        for statuses, result, commands in (
                ({"check": 42}, "failed", 4),
                ({"build": 42}, "failed", 1),
                # An answer that CMake does not configure is wrong.
                ({"build": 43}, "failed", 1),
                # Docker could not run it: no word on the answer.
                ({"build": 125}, "RuntimeError", 1),
                ({"build": 137}, "RuntimeError", 1),
                ({"start": 125}, "CalledProcessError", 3),
                ({"check": 125}, "RuntimeError", 5),
                # The server ended before the checker could join it.
                ({"check": 125, "running": False}, "failed", 5)):
            with self.subTest(**statuses):
                found, ran = self.graded(**statuses)
                self.assertEqual((found, len(ran)), (result, commands))
                if len(ran) > 1:
                    self.assertEqual(ran[-1][:2], ["docker", "rm"])

    def test_a_task_that_does_not_configure_has_no_failing_reply(self):
        # vet() refuses such a new task, and the others still run.
        self.assertEqual(self.graded(edits.replies, build=43)[0],
                         "unconfigured")

    def test_the_builder_says_what_stopped_it(self):
        broken = subprocess.CalledProcessError(1, "cmake")
        slow = subprocess.TimeoutExpired("cmake", 1)
        built = unittest.mock.DEFAULT
        for ends, status in (([broken], commands.UNCONFIGURED),
                             ([slow], commands.UNCONFIGURED),
                             ([built, broken], commands.FAILED),
                             ([built, slow], commands.FAILED),
                             # It built nothing at the server's place.
                             ([built, built], commands.FAILED)):
            with patch.object(commands.subprocess, "run", side_effect=ends):
                self.assertEqual(commands.build(self.folder), status, ends)

    def test_the_builder_writes_out_the_server_and_nothing_else(self):
        server = b"\x7fELF\r\n\0\xff"

        def cmake(command, **options):
            # Its output would end up in the server.
            self.assertEqual(options["stdout"], subprocess.DEVNULL, command)
            if "--build" in command:
                (self.folder / "erukv").write_bytes(server)

        for limit, status, written in (
                (len(server), 0, server),
                # The code made it too large, not Docker or the machine.
                (len(server) - 1, commands.FAILED, b"")):
            out = io.TextIOWrapper(io.BytesIO())
            with patch.object(commands, "MAX_SERVER", limit), \
                    patch.object(commands.subprocess, "run",
                                 side_effect=cmake) as run, \
                    contextlib.redirect_stdout(out):
                self.assertEqual(commands.build(self.folder), status)
            self.assertEqual(out.buffer.getvalue(), written)
            self.assertEqual(run.call_count, 2)

    def test_the_builder_takes_the_servers_name_from_the_source(self):
        source = self.folder / "source"
        source.mkdir()
        (source / "CMakeLists.txt").write_text(
            "project(before_it LANGUAGES C CXX)\n")

        def cmake(command, **_):
            if "--build" in command:
                (self.folder / "before_it").write_bytes(b"\x7fELF")

        out = io.TextIOWrapper(io.BytesIO())
        with patch.object(commands.subprocess, "run",
                          side_effect=cmake) as run, \
                contextlib.redirect_stdout(out):
            self.assertEqual(commands.build(self.folder, source), 0)
        self.assertEqual(out.buffer.getvalue(), b"\x7fELF")
        configure, build = (call.args[0] for call in run.call_args_list)
        self.assertIn("-DBEFORE_IT_USE_MIMALLOC=OFF", configure)
        self.assertEqual(build[build.index("--target") + 1], "before_it")

    def test_a_container_builds_or_checks_as_its_action_says(self):
        with patch.object(commands, "build", return_value=7) as build:
            self.assertEqual(commands.main("build"), 7)
        build.assert_called_once_with()

    def test_the_checker_reaches_a_server_that_starts_later(self):
        steps = self.folder / "checks.json"
        steps.write_text(json.dumps([{"send": ["GET", "k"], "is": "$-1\r\n"}]))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]

            def serve(reply):
                # Until it listens, the port refuses connections.
                time.sleep(0.2)
                listener.listen()
                with listener.accept()[0] as connection:
                    connection.recv(4096)
                    connection.sendall(reply + b"+PONG\r\n")

            for reply, status in ((b"$-1\r\n", 0), (b"$1\r\nx\r\n", 42)):
                thread = threading.Thread(target=serve, args=(reply,),
                                          daemon=True)
                thread.start()
                with patch.object(commands, "PORT", port):
                    self.assertEqual(commands.main("check", steps), status)
                thread.join()
        with patch.object(commands, "PORT", port), \
                patch.object(commands.time, "sleep"):
            self.assertEqual(commands.main("check", steps), 42)

    def test_only_the_manual_model_job_uses_credentials(self):
        workflow = (edits.HERE.parents[1] / ".github/workflows/edit-eval.yml").read_text()
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertNotIn("pull_request:", workflow)
        # Only the job that posts the scorecard on a pull request writes,
        # and only there: it runs no repository code and holds no token of
        # the model's. The last job may only start a workflow.
        workflow, publish = workflow.split("\n  publish:\n")
        publish, wake = publish.split("\n  wake:\n")
        self.assertEqual(wake.count(": write"), 1)
        self.assertIn("\n      actions: write ", wake)
        for held in ("secrets.", "environment:"):
            self.assertNotIn(held, wake)
        self.assertNotIn(": write", workflow)
        self.assertEqual(publish.count(": write"), 1)
        self.assertIn("\n      pull-requests: write\n", publish)
        for held in ("secrets.", "environment:", "actions/checkout",
                     "python3"):
            self.assertNotIn(held, publish)
        plan, rest = workflow.split("\n  edit:\n")
        agent, grade = rest.split("\n  grade:\n")
        self.assertNotIn("secrets.", plan + grade)
        self.assertNotIn("environment:", grade)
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

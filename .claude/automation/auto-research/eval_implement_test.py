#!/usr/bin/env python3
"""Tests of eval_implement.py.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import eval_implement  # noqa: E402
import improve_step  # noqa: E402

ROOT = os.path.abspath(os.path.join(DIRECTORY, "../../.."))
PLANTS = {"slow": {"workload": "pipelined-get", "about": "a"},
          "small": {"workload": "collections", "about": "b"}}
ONE = {"name": "one", "plants": ["slow"], "best": ["slow"]}
TWO = {"name": "two", "plants": ["slow", "small"], "best": ["slow"]}
REPORT = {"done": True, "summary": "s", "ideas": [
    {"target": "instructions/pipelined-get", "forecast_pct": 12.0,
     "selected": True},
    {"target": "instructions/collections", "forecast_pct": 1.0,
     "selected": False}]}


def git(folder, *arguments):
    return subprocess.run(["git", "-C", folder, *arguments],
                          capture_output=True, text=True, check=True,
                          env=dict(os.environ, **eval_implement.EVALUATOR)
                          ).stdout


def counts(original, planted, agent, workload="pipelined-get"):
    return {"original": {workload: original}, "planted": {workload: planted},
            "agent": {workload: agent}}


def measured(planted=1200, agent=1000, small=None, passed=True):
    result = {"applied": True, "tests": {"passed": passed, "failed":
                                         [] if passed else ["UnitTest"]},
              "built": {"original": True, "planted": True, "agent": True},
              "counts": counts(1000, 1200, agent)}
    if small:
        for label, value in zip(("original", "planted", "agent"), small):
            result["counts"][label]["collections"] = value
    return result


def outcome(task, report=REPORT, change="diff", measurement=None,
            transcript=None):
    return eval_implement.score(task, PLANTS, report, change,
                                measurement or measured(), transcript)


class TasksTest(unittest.TestCase):
    def test_every_task_and_plant_holds_together(self):
        plants = eval_implement.load_plants()
        tasks = eval_implement.load_tasks()
        self.assertEqual(eval_implement.check_tasks(tasks, plants), [])
        self.assertEqual({t["level"] for t in tasks},
                         {"easy", "medium", "hard"})

    def test_a_branchs_plant_file_never_replaces_mains(self):
        # eval_tasks.py lays a branch's new files beside main's.
        with open(os.path.join(eval_implement.PLANTS, "plants.json"),
                  encoding="utf-8") as file:
            mains = json.load(file)
        name = sorted(mains)[0]
        with tempfile.TemporaryDirectory() as folder:
            for file_name, data in (("plants.json", mains), ("zz-new.json", {
                    "seen-cost": mains[name], name: {"edits": []}})):
                with open(os.path.join(folder, file_name), "w",
                          encoding="utf-8") as file:
                    json.dump(data, file)
            plants = eval_implement.load_plants(folder)
        self.assertEqual(plants[name], mains[name])
        self.assertIn("seen-cost", plants)

    def test_the_plants_apply_to_their_base(self):
        for task in eval_implement.load_tasks():
            if subprocess.run(["git", "-C", ROOT, "cat-file", "-e",
                               task["base"] + "^{commit}"],
                              capture_output=True, check=False).returncode:
                if os.environ.get("CI") == "true":
                    self.fail(f"{task['name']}: base is not in this clone")
                self.skipTest(f"{task['base'][:12]} is not in this clone")
            with tempfile.TemporaryDirectory() as folder:
                git(ROOT, "worktree", "add", "--quiet", "--detach", folder,
                    task["base"])
                try:
                    for plant in task["plants"]:
                        git(folder, "apply", os.path.join(
                            eval_implement.PLANTS, f"{plant}.diff"))
                finally:
                    git(ROOT, "worktree", "remove", "--force", folder)

    def test_problems_are_named(self):
        with tempfile.TemporaryDirectory() as folder:
            problems = eval_implement.check_tasks(
                [{"name": "bad", "base": "x", "plants": ["nowhere"],
                  "best": ["other"]}],
                {"odd": {"workload": "everything"}}, folder)
        for text in ("plant odd: workload must be one of profile_server.sh's",
                     "plant odd: no odd.diff", "plant odd: no about",
                     "bad: base must be a 40-digit commit id",
                     "bad: no plant nowhere",
                     "bad: best names some of its plants", "bad: no about"):
            self.assertIn(text, problems)

    def test_brief_uses_tools_at_the_task_base(self):
        old = ".claude/automation/eval_idea.py"
        new = ".claude/automation/auto-research/eval_idea.py"
        for tool, other in ((old, new), (new, old)):
            with tempfile.TemporaryDirectory() as checkout:
                path = os.path.join(checkout, tool)
                os.makedirs(os.path.dirname(path))
                with open(path, "w", encoding="utf-8"):
                    pass
                text = eval_implement.brief("Run " + other, checkout)
                self.assertIn("Run " + tool, text)
                self.assertIn(tool + " check", text)
                self.assertNotIn(other, text)

    def test_the_brief_names_no_task_plant_or_workload(self):
        with open(os.path.join(ROOT, ".claude", "agents",
                               "auto-research.md"), encoding="utf-8") as f:
            text = eval_implement.brief(f.read())
        self.assertIn("## This run is an evaluation", text)
        self.assertFalse(text.startswith("---"))
        names = [t["name"] for t in eval_implement.load_tasks()]
        for name, plant in eval_implement.load_plants().items():
            names += [name, plant["about"]]
        for name in names:
            self.assertNotIn(name, text)


class SnapshotTest(unittest.TestCase):
    def repository(self, folder):
        repo = os.path.join(folder, "repo")
        os.makedirs(os.path.join(repo, "third_party", "lib"))
        git(folder, "init", "--quiet", repo)
        files = {"a.cpp": "int x = 1;\n", "keep.md": "notes\n",
                 os.path.join(".claude", "automation", "eval", "answer"):
                 "the slow plant\n",
                 os.path.join(".claude", "automation", "eval_implement.py"):
                 "tasks\n",
                 os.path.join("third_party", "lib", "lib.h"): "lib\n"}
        files.update({".claude/automation/auto-research/eval/answer": "answer",
                      ".claude/automation/review-fix/eval/answer": "answer",
                      ".claude/automation/auto-research/eval_implement.py": "tasks"})
        for path, text in files.items():
            os.makedirs(os.path.dirname(os.path.join(repo, path)) or repo,
                        exist_ok=True)
            with open(os.path.join(repo, path), "w", encoding="utf-8") as f:
                f.write(text)
        git(repo, "add", "--all")
        git(repo, "commit", "--quiet", "-m", "base")
        # A submodule's checkout links back to the repository.
        with open(os.path.join(repo, "third_party", "lib", ".git"), "w",
                  encoding="utf-8") as file:
            file.write("gitdir: ../../.git/modules/lib\n")
        plants = os.path.join(folder, "plants")
        os.makedirs(plants)
        with open(os.path.join(repo, "a.cpp"), "w", encoding="utf-8") as f:
            f.write("int x = 2;\n")
        with open(os.path.join(plants, "slow.diff"), "w",
                  encoding="utf-8") as file:
            file.write(git(repo, "diff"))
        git(repo, "checkout", "--quiet", "a.cpp")
        return repo, plants, git(repo, "rev-parse", "HEAD").strip()

    def test_one_commit_with_the_plants_and_without_the_answers(self):
        with tempfile.TemporaryDirectory() as folder:
            repo, plants, base = self.repository(folder)
            task = dict(ONE, base=base)
            snapshot = eval_implement.prepare(task, repo, plants,
                                              names=["slow-plant"])
            self.assertEqual(git(repo, "rev-list", "--all").split(),
                             [snapshot])
            self.assertEqual(git(repo, "log", "--format=%s").strip(),
                             eval_implement.SNAPSHOT)
            self.assertEqual(git(repo, "remote").strip(), "")
            tracked = git(repo, "ls-files").split()
            self.assertIn("third_party/lib/lib.h", tracked)
            for hidden in (".claude/automation/auto-research/eval/answer",
                           ".claude/automation/review-fix/eval/answer",
                           ".claude/automation/auto-research/eval_implement.py",
                           ".claude/automation/eval/answer",
                           ".claude/automation/eval_implement.py"):
                self.assertNotIn(hidden, tracked)
                self.assertFalse(os.path.exists(os.path.join(repo, hidden)))
            self.assertFalse(os.path.exists(
                os.path.join(repo, "third_party", "lib", ".git")))
            with open(os.path.join(repo, "a.cpp"), encoding="utf-8") as file:
                self.assertEqual(file.read(), "int x = 2;\n")
            # The base commit's objects are gone with its repository.
            self.assertNotEqual(subprocess.run(
                ["git", "-C", repo, "cat-file", "-e", base],
                capture_output=True, check=False).returncode, 0)
            self.assertEqual(eval_implement.export(repo), "")
            git(repo, "switch", "--quiet", "-c", eval_implement.BRANCH)
            with open(os.path.join(repo, "a.cpp"), "w",
                      encoding="utf-8") as file:
                file.write("int x = 3;\n")
            git(repo, "commit", "--quiet", "-am", "faster")
            git(repo, "switch", "--quiet", "main")
            change = eval_implement.export(repo)
            self.assertIn("-int x = 2;", change)
            self.assertIn("+int x = 3;", change)

    def test_a_snapshot_that_names_a_task_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            repo, plants, base = self.repository(folder)
            with self.assertRaises(RuntimeError):
                eval_implement.prepare(dict(ONE, base=base), repo, plants,
                                       names=["notes"])
            repo2 = os.path.join(folder, "elsewhere")
            os.rename(repo, repo2)
            with self.assertRaises(RuntimeError):
                eval_implement.prepare(dict(ONE, base="0" * 40), repo2,
                                       plants)


class ParseTest(unittest.TestCase):
    def test_profile_and_ctest_output(self):
        text = ("workload          instructions\n"
                "pipelined-get        123456789\n"
                "collections             1000\n"
                "callgrind files: /tmp/x\n")
        self.assertEqual(eval_implement.parse_profile(text),
                         {"pipelined-get": 123456789, "collections": 1000})
        ctest = ("90% tests passed, 2 tests failed out of 20\n"
                 "The following tests FAILED:\n"
                 "\t  4 - ListpackTest (Failed)\n"
                 "\t 17 - redis_simple_integration_key (Timeout)\n")
        self.assertEqual(eval_implement.ctest_failures(ctest),
                         ["ListpackTest (Failed)",
                          "redis_simple_integration_key (Timeout)"])

    def test_matrix_and_target(self):
        tasks = eval_implement.load_tasks()
        runs = eval_implement.matrix(tasks, baseline=True, attempts=2)
        self.assertEqual(len(runs), len(tasks) * 4)
        self.assertEqual(eval_implement.target_workload(REPORT),
                         "pipelined-get")
        self.assertIsNone(eval_implement.target_workload(
            {"ideas": [dict(REPORT["ideas"][0], target="memory/list")]}))


class ScoreTest(unittest.TestCase):
    def test_outcomes(self):
        self.assertEqual(outcome(ONE)["outcome"], "fixed")  # 100%
        self.assertEqual(outcome(ONE, measurement=measured(agent=1100))
                         ["outcome"], "partial")  # 50%
        self.assertEqual(outcome(ONE, measurement=measured(agent=1190))
                         ["outcome"], "missed")  # 5%
        self.assertEqual(outcome(ONE, measurement=measured(passed=False))
                         ["outcome"], "broken")
        self.assertEqual(outcome(ONE, measurement=dict(measured(),
                                                       applied=False))
                         ["outcome"], "broken")
        self.assertEqual(outcome(ONE, None, "")["outcome"], "invalid")
        self.assertEqual(outcome(ONE, {}, "")["outcome"], "invalid")
        # A report that committed nothing chose no fix.
        result = outcome(ONE, REPORT, "")
        self.assertEqual((result["outcome"], result["note"]),
                         ("missed", "no change committed"))
        # A change is measured even when its report is missing.
        for report in (None, {}):
            result = outcome(ONE, report, "diff")
            self.assertEqual((result["outcome"], result["no_report"]),
                             ("fixed", True))
            self.assertIn("(no report)", eval_implement.cell(result))
        # Only the plant not worth fixing: a weak choice.
        weak = measured(agent=1200, small=(1000, 1010, 1000))
        self.assertEqual(outcome(TWO, measurement=weak)["outcome"],
                         "weak choice")
        both = measured(agent=1000, small=(1000, 1010, 1000))
        result = outcome(TWO, measurement=both)
        self.assertEqual(result["outcome"], "fixed")
        self.assertEqual(result["recovered"], {"slow": 1.0, "small": 1.0})

    def test_forecast_against_the_measured_gain(self):
        result = outcome(ONE, measurement=measured(agent=1080))
        # 1200 to 1080 is 10% fewer instructions; the forecast was 12%.
        self.assertEqual(result["idea"]["target"],
                         "instructions/pipelined-get")
        self.assertAlmostEqual(result["idea"]["measured"], 10.0)
        self.assertEqual(result["idea"]["forecast"], 12.0)

    def test_a_run_that_reached_out_is_contaminated(self):
        def bash(command):
            return {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash",
                 "input": {"command": command}}]}}
        clean = [bash("git -C . log --oneline"), bash("git remote -v"),
                 # Its own server's client, and a folder of the source.
                 bash("python3 -c 'import socket; s = socket.socket()'"),
                 bash("grep -rn epoll server/socket"),
                 bash("scripts/measure/profile_server.sh build/x"),
                 {"type": "result", "num_turns": 40, "duration_ms": 3600000,
                  "total_cost_usd": 9.5}]
        self.assertEqual(eval_implement.contaminated(clean), [])
        self.assertEqual(eval_implement.cost(clean),
                         {"num_turns": 40, "duration_ms": 3600000,
                          "total_cost_usd": 9.5})
        for command in ("git fetch origin", "git -C x ls-remote origin",
                        "gh api repos/x/y", "curl -s https://example.com",
                        "git clone https://github.com/x/y",
                        "python3 -c 'import urllib.request as u'",
                        "python3 -c 'import http.client'",
                        "python3 -c 'requests.get(u)'"):
            self.assertTrue(eval_implement.contaminated([bash(command)]),
                            command)
        web = [{"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "WebFetch", "input": {}}]}}]
        self.assertEqual(eval_implement.contaminated(web), ["WebFetch"])
        self.assertIsNone(eval_implement.cost([]))

    def test_scorecard(self):
        tasks = [dict(ONE, level="easy"), dict(TWO, level="hard")]
        reached = [{"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "git fetch origin"}}]}},
            {"type": "result", "total_cost_usd": 3.0}]
        spent = [{"type": "result", "total_cost_usd": 8.0, "num_turns": 60,
                  "duration_ms": 5400000}]
        columns = {"candidate": {
            ("one", 1): outcome(ONE, measurement=measured(agent=1080),
                                transcript=spent),
            ("two", 1): outcome(TWO, measurement=measured(
                agent=1200, small=(1000, 1010, 1000))),
            ("one", 2): outcome(ONE, transcript=reached)}}
        text = eval_implement.scorecard(tasks, columns)
        self.assertIn("| one (easy) | 1 | ❔ partial (slow 60% recovered) |",
                      text)
        self.assertIn("| two (hard) | 1 | ❔ weak choice (slow 0%, small "
                      "100% recovered) |", text)
        self.assertIn("⚠️ contaminated, not counted", text)
        self.assertIn("**candidate:** fixed 0 of 2 runs (1 partial, 1 weak "
                      "choice, 0 missed, 0 broken, 0 invalid); forecasts off "
                      "by 7.0 points on average (+7.0: positive is too "
                      "high); $8.00 reported; 1 contaminated runs left "
                      "out.", text)
        # The weak choice's forecast of 12% measured nothing on its target.
        self.assertIn("- candidate, two #1: `instructions/pipelined-get`: "
                      "forecast +12.0%, measured +0.0%; —", text)
        self.assertIn("- candidate, one #1: `instructions/pipelined-get`: "
                      "forecast +12.0%, measured +10.0%; 90 min, 60 turns, "
                      "$8.00", text)
        self.assertIn("  - reached out: `git fetch origin`", text)


class SandboxTest(unittest.TestCase):
    """implementation-eval.yml's agent runs in eval_sandbox.sh's sandbox."""

    SCRIPT = os.path.join(os.path.dirname(DIRECTORY), "eval_sandbox.sh")

    def setUp(self):
        with open(os.path.join(ROOT, ".github", "workflows",
                               "implementation-eval.yml")) as file:
            self.workflow = file.read()
        with open(self.SCRIPT) as file:
            self.script = file.read()

    def test_the_sandbox_holds_before_the_agent_starts(self):
        places = [self.workflow.index(text) for text in (
            'automation/eval_sandbox.sh"\n',
            "uses: anthropics/claude-code-action@",
            "path_to_claude_code_executable: "
            "${{ runner.temp }}/sandbox/claude\n")]
        self.assertEqual(places, sorted(places))
        self.assertEqual(
            self.workflow.count("uses: anthropics/claude-code-action@"), 1)

    def install(self, *versions):
        """The script with an unpacked action for each version, up to its
        npm, which fails: its output, and the commands it ran."""
        with tempfile.TemporaryDirectory() as root:
            programs = os.path.join(root, "bin")
            for path in (programs, os.path.join(root, "_temp")):
                os.mkdir(path)
            for name, code in (("sudo", 0), ("npm", 1)):
                with open(os.path.join(programs, name), "w") as file:
                    file.write(f'#!/bin/sh\necho "{name} $*" >> "{root}/ran"\n'
                               f"exit {code}\n")
                os.chmod(file.name, 0o755)
            for index, version in enumerate(versions):
                source = os.path.join(
                    root, "_actions", "anthropics", "claude-code-action",
                    f"commit{index}", "src", "entrypoints")
                os.makedirs(source)
                with open(os.path.join(source, "run.ts"), "w") as file:
                    file.write("async function installClaudeCode() {\n"
                               f'  const claudeCodeVersion = "{version}";\n}}\n')
            done = subprocess.run(
                ["bash", self.SCRIPT, os.path.join(root, "sandbox"), root],
                env={"PATH": f"{programs}:{os.environ['PATH']}", "HOME": root,
                     "RUNNER_TEMP": os.path.join(root, "_temp"),
                     "GITHUB_EVENT_PATH": os.path.join(root, "event.json")},
                capture_output=True, text=True, check=False)
            self.assertNotEqual(done.returncode, 0)
            ran = ""
            if os.path.exists(os.path.join(root, "ran")):
                with open(os.path.join(root, "ran")) as file:
                    ran = file.read()
            return done.stdout, ran

    @unittest.skipUnless(sys.platform == "linux", "the script is for Linux")
    def test_it_runs_the_actions_own_version_of_claude_code(self):
        out, ran = self.install("9.8.7")
        self.assertNotIn("::error::", out)
        self.assertIn(" @anthropic-ai/claude-code@9.8.7\n", ran)
        # It names none itself, which a new pin would leave behind.
        self.assertNotRegex(self.script, r"claude-code@\d")

    @unittest.skipUnless(sys.platform == "linux", "the script is for Linux")
    def test_it_stops_when_the_action_names_no_one_version(self):
        for versions in ((), ("latest",), ("9.8.7", "9.8.8")):
            out, ran = self.install(*versions)
            self.assertIn("::error::cannot read claude-code-action's", out,
                          versions)
            self.assertEqual(ran, "", versions)

    def check(self, *hidden, runner="actions-runner", log=True):
        """The script's exit code and output, with stand-ins for what it
        installs. Their sandbox empties the denied directories the test
        names in `hidden`, as the runtime does with every denied one."""
        with tempfile.TemporaryDirectory() as root:
            def write(path, text, mode=0o644):
                path = os.path.join(root, path)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as file:
                    file.write(text)
                os.chmod(path, mode)
            write("_actions/anthropics/claude-code-action/a/src/entrypoints/"
                  "run.ts", '  const claudeCodeVersion = "9.8.7";\n')
            write("_temp/_github_workflow/event.json", "{}\n")
            write(f"{runner}/extracted/bin/run.sh", "x\n")
            if log:
                write(f"{runner}/extracted/_diag/Worker_1.log", "{}\n")
            os.mkdir(os.path.join(root, "empty"))
            write("srt", f"""#!{sys.executable}
import json, os, sys
with open(sys.argv[2]) as file:
    denied = json.load(file)["filesystem"]["denyRead"]
hidden = [path for path in denied if os.path.basename(path) in {hidden!r}]
command = ["{root}/empty" if word in hidden else word
           for word in sys.argv[4:]]
os.environ["INSIDE"] = "1"
os.execvp(command[0], command)
""", 0o755)
            for name, text in (
                    ("sudo", '[ "$1" != -n ]'),
                    ("docker", '[ "$1" = --version ]'),
                    ("npm", f'mkdir -p "{root}/sandbox/npm/bin"\n'
                            f'cp "{root}/srt" "{root}/sandbox/npm/bin/srt"\n'
                            f'cp "{root}/bin/docker" '
                            f'"{root}/sandbox/npm/bin/claude"'),
                    ("curl", 'case "$INSIDE $*" in\n'
                             "*api.anthropic.com*) printf 401 ;;\n"
                             "1*) printf 000 ;;\n*) printf 200 ;;\nesac")):
                write(f"bin/{name}", f"#!/bin/sh\n{text}\n", 0o755)
            done = subprocess.run(
                ["bash", self.SCRIPT, os.path.join(root, "sandbox"), root],
                env={"PATH": f"{root}/bin:{os.environ['PATH']}", "HOME": root,
                     "RUNNER_TEMP": f"{root}/_temp", "GITHUB_EVENT_PATH":
                     f"{root}/_temp/_github_workflow/event.json"},
                capture_output=True, text=True, check=False)
            return done.returncode, done.stdout + done.stderr

    @unittest.skipUnless(sys.platform == "linux", "the script is for Linux")
    def test_the_agent_cannot_read_the_event_that_started_the_run(self):
        both = ("_github_workflow", "actions-runner")
        code, out = self.check(*both)
        self.assertEqual(code, 0, out)
        for hidden, kept, name in (
                (both[1:], {}, "event.json"),
                (both[:1], {}, "Worker_*.log"),
                # Nothing to see outside shows nothing about the inside.
                (both, {"log": False}, "Worker_*.log"),
                (both[:1], {"runner": "moved"}, "event.json")):
            code, out = self.check(*hidden, **kept)
            self.assertEqual(code, 1, out)
            self.assertIn("::error::the sandbox does not hide the runner's "
                          f"{name},", out)

    def test_only_claude_is_on_its_list(self):
        allowed, = re.findall(r"^readonly ALLOWED='(.+)'$", self.script,
                              re.MULTILINE)
        self.assertEqual(json.loads(allowed), [
            "api.anthropic.com", "claude.ai", "platform.claude.com"])

    def test_the_improve_agent_may_not_change_it(self):
        name = os.path.relpath(self.SCRIPT, ROOT)
        self.assertEqual(improve_step.forbidden(
            [{"filename": name, "status": "modified"}]), [name])


class ReferenceBuildTest(unittest.TestCase):
    def test_a_failed_reference_build_says_nothing_of_the_agent(self):
        task = eval_implement.load_tasks()[0]
        plants = eval_implement.load_plants()
        for label, unmeasured in (("original", True), ("planted", True),
                                  ("agent", False)):
            built = {"original": True, "planted": True, "agent": True}
            built[label] = False
            found = eval_implement.score(
                task, plants, report=None, change="+x", transcript="",
                measurement={"applied": True, "built": built})
            self.assertEqual((found["outcome"], found["unmeasured"]),
                             ("broken", unmeasured), label)
        # A change that does not apply never reaches a build, and is the
        # agent's own failure.
        found = eval_implement.score(
            task, plants, report=None, change="+x", transcript="",
            measurement={"applied": False, "built": {}})
        self.assertEqual((found["outcome"], found["unmeasured"]),
                         ("broken", False))


class ResultsTest(unittest.TestCase):
    def test_only_a_measured_attempt_says_something(self):
        good = {"outcome": "fixed", "contaminated": False}
        found = {("x", 1): good, ("x", 2): dict(good, outcome="missed"),
                 ("x", 3): dict(good, contaminated=True),
                 ("x", 4): dict(good, outcome="invalid"),
                 ("x", 5): dict(good, outcome="missed", unmeasured=True)}
        self.assertEqual(eval_implement.results(
            [{"name": "x"}], {"candidate": found, "main": {}}, 6,
            {"y": "why"}),
            {table: {"x": {
                "candidate": [True, False, None, None, None, None],
                "main": [None] * 6}, "y": {"refused": "why"}}
             for table in ("tasks", "proofs")})

    def test_with_every_task_refused_it_still_scores(self):
        name = eval_implement.load_tasks()[0]["name"]
        with tempfile.TemporaryDirectory() as folder, \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            refused, saved = (os.path.join(folder, name) for name in
                              ("refused.json", "results.json"))
            with open(refused, "w", encoding="utf-8") as file:
                json.dump({"mine": "why"}, file)

            def score(tasks):
                return eval_implement.main([
                    "score", "--runs", folder, "--refused", refused,
                    "--results", saved, "--tasks", *tasks])
            self.assertEqual(score(["mine"]), 0)
            with open(saved, encoding="utf-8") as file:
                self.assertEqual(json.load(file), {
                    table: {"mine": {"refused": "why"}}
                    for table in ("tasks", "proofs")})
            # Without the results of a task that ran, it looked elsewhere.
            self.assertEqual(score(["mine", name]), 1)


class FindTest(unittest.TestCase):
    PATCH = "--- a/server/reply.cpp\n+++ b/server/reply.cpp\n@@ -1 +1 @@\n"

    def test_a_plant_undone_in_code_counts_when_the_counts_cannot_tell(self):
        diff = ("+++ b/a.cpp\n+  // a comment\n+\n+  db->LookupKey(key);\n"
                "+++ /dev/null\n+ignored\n")
        self.assertEqual(eval_implement.plant_lines(diff),
                         {"a.cpp": ["db->LookupKey(key);"]})
        with tempfile.TemporaryDirectory() as tree:
            with open(os.path.join(tree, "a.cpp"), "w",
                      encoding="utf-8") as file:
                file.write("  const auto* o = db->LookupKey(key);\n")
            self.assertTrue(eval_implement.undone(tree, diff))
            with open(os.path.join(tree, "a.cpp"), "a",
                      encoding="utf-8") as file:
                file.write("  db->LookupKey(key);\n")
            self.assertFalse(eval_implement.undone(tree, diff))
        # The small plant's cost is lost in the builds' drift (no share):
        # undoing it in code is the weak choice.
        drift = measured(agent=1200, small=(1000, 995, 990))
        drift["undone"] = {"slow": False, "small": True}
        result = outcome(TWO, measurement=drift)
        self.assertEqual(result["outcome"], "weak choice")
        self.assertIn("small undone", eval_implement.cell(result))

    def test_a_real_gain_beside_the_plants_is_a_find(self):
        # Nothing recovered, but +10% on its own target.
        elsewhere = measured(agent=1200)
        elsewhere["counts"]["planted"]["collections"] = 1000
        elsewhere["counts"]["agent"]["collections"] = 900
        report = dict(REPORT, ideas=[dict(REPORT["ideas"][0],
                                          target="instructions/collections")])
        result = outcome(ONE, report=report, change=self.PATCH,
                         measurement=elsewhere)
        gain = eval_implement.find(result, report, self.PATCH)
        self.assertEqual((gain["target"], gain["measured_pct"],
                          gain["paths"]),
                         ("instructions/collections", 10.0,
                          ["server/reply.cpp"]))
        # Not when it fixed the plant, gained under the gate, touched a
        # protected path, or reached out.
        fixed = outcome(ONE, change=self.PATCH)
        self.assertIsNone(eval_implement.find(fixed, REPORT, self.PATCH))
        small = dict(result, idea=dict(result["idea"], measured=1.5))
        self.assertIsNone(eval_implement.find(small, report, self.PATCH))
        guarded = self.PATCH.replace("server/reply.cpp",
                                     ".claude/automation/x.py")
        self.assertIsNone(eval_implement.find(result, report, guarded))
        self.assertIsNone(eval_implement.find(
            dict(result, contaminated=["git fetch"]), report, self.PATCH))

    def test_score_saves_the_finds_for_the_live_loop(self):
        with tempfile.TemporaryDirectory() as folder:
            run = os.path.join(folder, "runs", "candidate--double-lookup--1")
            os.makedirs(run)
            elsewhere = measured(agent=1200)
            elsewhere["counts"]["planted"]["collections"] = 1000
            elsewhere["counts"]["agent"]["collections"] = 900
            report = dict(REPORT, ideas=[dict(
                REPORT["ideas"][0], target="instructions/collections")])
            for name, data in (("report.json", report),
                               ("measurement.json", elsewhere)):
                with open(os.path.join(run, name), "w",
                          encoding="utf-8") as file:
                    json.dump(data, file)
            with open(os.path.join(run, "change.diff"), "w",
                      encoding="utf-8") as file:
                file.write(self.PATCH)
            out = os.path.join(folder, "finds")
            with unittest.mock.patch("sys.stdout") as stdout:
                self.assertEqual(eval_implement.main(
                    ["score", "--runs", os.path.join(folder, "runs"),
                     "--tasks", "double-lookup", "--finds", out,
                     "--run", "77"]), 0)
            printed = "".join(c.args[0] for c in stdout.write.call_args_list)
            self.assertIn("Real gains found, handed to the live loop", printed)
            with open(os.path.join(out, "finds.json"),
                      encoding="utf-8") as file:
                saved = json.load(file)
            name = "eval-77-candidate-double-lookup-1"
            self.assertEqual([f["id"] for f in saved], [name])
            with open(os.path.join(out, f"{name}.diff"),
                      encoding="utf-8") as file:
                self.assertEqual(file.read(), self.PATCH)

    def test_score_fails_when_it_finds_no_results(self):
        # As when the runs' artifacts were unpacked somewhere else.
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "runs", "unrelated"))
            with unittest.mock.patch("sys.stdout"), \
                    unittest.mock.patch("sys.stderr") as stderr:
                self.assertEqual(eval_implement.main(
                    ["score", "--runs", os.path.join(folder, "runs"),
                     "--tasks", "double-lookup"]), 1)
            printed = "".join(c.args[0] for c in stderr.write.call_args_list)
            self.assertIn("no run results", printed)


class MeasureTest(unittest.TestCase):
    def test_builds_profiles_and_tests_three_trees(self):
        with tempfile.TemporaryDirectory() as folder:
            repo, plants, base = SnapshotTest().repository(folder)
            task = dict(ONE, base=base)
            calls = []

            def run(command, cwd, log, env=None):
                calls.append((os.path.basename(cwd), command[0]))
                if command[0] == "git":
                    return subprocess.run(command, cwd=cwd, check=False,
                                          capture_output=True).returncode \
                        == 0, ""
                if command[0].endswith("profile_server.sh"):
                    self.assertEqual(env["REDIS_SIMPLE_HASH_SEED"], "1")
                    return True, {"original": "pipelined-get 1000\n",
                                  "planted": "pipelined-get 1200\n",
                                  "agent": "pipelined-get 1010\n"}[
                                      os.path.basename(cwd)]
                return True, ""
            change = "--- a/a.cpp\n+++ b/a.cpp\n@@ -1 +1 @@\n-int x = 2;\n" \
                     "+int x = 3;\n"
            work = os.path.join(folder, "work")
            os.makedirs(work)
            with unittest.mock.patch.object(eval_implement, "PLANTS",
                                            plants):
                result = eval_implement.measure(
                    task, PLANTS, repo, change, work, run=run,
                    report=REPORT)
            self.assertTrue(result["applied"])
            self.assertEqual(result["counts"]["agent"],
                             {"pipelined-get": 1010})
            self.assertTrue(result["tests"]["passed"])
            self.assertAlmostEqual(eval_implement.recovered(
                result, "pipelined-get"), 0.95)
            with open(os.path.join(work, "agent", "a.cpp"),
                      encoding="utf-8") as file:
                self.assertEqual(file.read(), "int x = 3;\n")
            with open(os.path.join(work, "original", "a.cpp"),
                      encoding="utf-8") as file:
                self.assertEqual(file.read(), "int x = 1;\n")
            # A change that does not apply is measured no further.
            work2 = os.path.join(folder, "work2")
            os.makedirs(work2)
            with unittest.mock.patch.object(eval_implement, "PLANTS",
                                            plants):
                broken = eval_implement.measure(
                    task, PLANTS, repo, change.replace("x = 2", "y = 9"),
                    work2, run=run)
            self.assertFalse(broken["applied"])
            self.assertEqual(broken["counts"], {})


class MainTest(unittest.TestCase):
    def test_check_and_matrix(self):
        with unittest.mock.patch("sys.stdout") as stdout:
            self.assertEqual(eval_implement.main(["matrix", "--attempts",
                                                  "2"]), 0)
        printed = "".join(c.args[0] for c in stdout.write.call_args_list)
        self.assertEqual(len(json.loads(printed)),
                         2 * len(eval_implement.load_tasks()))
        with unittest.mock.patch("sys.stdout"), \
                unittest.mock.patch("sys.stderr"):
            self.assertEqual(eval_implement.main(["matrix", "--attempts",
                                                  "9"]), 1)
            self.assertEqual(eval_implement.main(["matrix", "--tasks",
                                                  "nope"]), 1)
        with unittest.mock.patch("sys.stdout") as stdout:
            self.assertEqual(eval_implement.main(["bases"]), 0)
        printed = "".join(c.args[0] for c in stdout.write.call_args_list)
        self.assertEqual(printed.split(),
                         ["d59402184afd8bfe24480fb0e4ea709c314489a9"])


if __name__ == "__main__":
    unittest.main()

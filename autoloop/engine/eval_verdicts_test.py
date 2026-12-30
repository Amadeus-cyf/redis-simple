"""Tests for eval_verdicts.py, what the evaluations of the design review
agent and of the case checker share, and for their workflows."""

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
import coordinator
import eval_case_check
import eval_design_review
import eval_transcript
import eval_verdicts

ROOT = eval_verdicts.ROOT
AGENTS = {"case-check": eval_case_check,
          "design-review": eval_design_review}


def transcript(report, commands=()):
    events = [{"message": {"content": [
        {"type": "tool_use", "name": "Bash", "id": "1",
         "input": {"command": command}},
        {"tool_use_id": "1", "content": printed}]}}
              for command, printed in commands]
    return json.dumps(events + [{"type": "result",
                                 "structured_output": report}])


class Folder(unittest.TestCase):
    """Also for the tests of the two evaluations."""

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
        return eval_verdicts.runs_in(self.root / "runs")

    def output(self, run, **arguments):
        """What a step hands on, {name: value}."""
        found = {}
        with patch.object(eval_verdicts.common, "output", found.__setitem__), \
                patch.dict(os.environ, {"BUILT": "/tmp/built"}):
            run(SimpleNamespace(**arguments))
        return found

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
        eval_verdicts.commit(into, "one")
        (into / "docs/a.md").write_text("later")
        eval_verdicts.commit(into, "two")
        (into / "third/.git").write_text("gitdir: ../.git/modules/third")
        return into


class RunTest(Folder):
    def test_each_version_of_the_rules_is_the_right_one(self):
        run = subprocess.run
        with patch.object(eval_verdicts.subprocess, "run",
                          lambda command, **more:
                          SimpleNamespace(stdout=command[2])
                          if command[2].endswith("rules.md")
                          else run(command, **more)):
            found = self.output(
                lambda given: eval_verdicts.plan(
                    given, "rules.md", {"a": "1" * 40, "b": "2" * 40}, {},
                    lambda name, folder: (folder / "case").write_text(name)),
                candidate="c" * 40, into=str(self.root / "in"),
                baseline=False, attempts=1, tasks=["b"])
        for label, commit in (("candidate", "c" * 40), ("main", "HEAD")):
            self.assertEqual(
                (self.root / f"in/rules/{label}.md").read_text(),
                f"{commit}:rules.md")
        self.assertEqual(json.loads(found["matrix"]), [{
            "label": "candidate", "task": "b", "attempt": 1,
            "base": "2" * 40}])
        self.assertEqual([path.name for path in (
            self.root / "in/cases").iterdir()], ["b"])
        with self.assertRaisesRegex(SystemExit, "no such task: .'c'"):
            eval_verdicts.chosen(SimpleNamespace(tasks=["a", "c"]), "ab")

    def test_nothing_in_the_checkout_leads_to_an_answer(self):
        into = self.checkout()
        base = eval_verdicts.alone(into)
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


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.trigger, jobs = (
            ROOT / ".github/workflows/verdict-eval.yml").read_text().split(
                "\njobs:")
        parts = re.split(r"\n(?=  [a-z]+:\n)", jobs)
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
        inputs = re.findall(r"^      ([a-z_]+):$", self.trigger.split(
            "\n    inputs:\n")[1], re.MULTILINE)
        self.assertIn("definition_ref", inputs)
        for agent in AGENTS:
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

    def test_each_evaluation_hands_on_the_models_token(self):
        # A secret that a caller leaves out is empty in the called workflow,
        # with no error (coordinator_test.py has the same for the loops).
        used = sorted(set(re.findall(r"\bsecrets\.(\w+)",
                                     "".join(self.jobs.values()))))
        self.assertEqual(used, ["CLAUDE_CODE_OAUTH_TOKEN"])
        declared = self.trigger.partition("\n    secrets:\n")[2].partition(
            "\n    inputs:\n")[0]
        self.assertEqual(re.findall(r"^      (\w+):$", declared,
                                    re.MULTILINE), used)
        passed = "".join(f"      {name}: ${{{{ secrets.{name} }}}}\n"
                         for name in used)
        for agent in AGENTS:
            flow = (ROOT / f".github/workflows/{agent}-eval.yml").read_text()
            self.assertIn(f"\n    secrets:\n{passed}    with:\n", flow)
        # The value is an environment's, so only a job that names it gets it.
        for name, job in self.jobs.items():
            if "secrets." in job:
                self.assertIn("\n    environment:\n      name: agents\n",
                              job, name)

    def test_only_the_owner_changes_one(self):
        for name in ("verdict", *AGENTS):
            self.assertIn(f".github/workflows/{name}-eval.yml",
                          coordinator.PROTECTED)

    def test_each_agent_has_a_script_of_its_own(self):
        # verdict-eval.yml makes the script's name from the agent's.
        self.assertEqual(sum(job.count('eval_${AGENT//-/_}.py')
                             for job in self.jobs.values()), 3)
        for agent, script in AGENTS.items():
            self.assertEqual(script.__name__,
                             f"eval_{agent.replace('-', '_')}")
            self.assertTrue((ROOT / script.RULES).is_file())
        judged = "".join(self.jobs[name] for name in ("exam", "ask", "judge"))
        self.assertEqual(set(re.findall(r"eval_\w+\.py", judged)),
                         {"eval_design_review.py"})

    def test_no_answer_is_left_when_a_model_starts(self):
        for name, held in (("run", '"${RUNNER_TEMP}/evaluator" '
                            '"${RUNNER_TEMP}/inputs"'),
                           ("exam", '"${RUNNER_TEMP}/exam"'),
                           ("judge", '"${RUNNER_TEMP}/asked"')):
            before, _, after = self.jobs[name].partition("claude-code-action@")
            self.assertIn(f"rm -rf {held}", before)
            self.assertNotIn("actions/checkout", before.split("rm -rf")[1])
            self.assertNotIn("claude-code-action@", after)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests of restart.py: how a loop is started again, at once or once
Claude's quota is back.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import coordinator  # noqa: E402
from gh_rest import RestError  # noqa: E402
import owed  # noqa: E402
import restart  # noqa: E402

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
# 15:50 in Tokyo on 2026-12-25.
BACK = int(datetime.datetime(2026, 12, 25, 6, 50,
                             tzinfo=datetime.timezone.utc).timestamp())


class FakeRest:
    def __init__(self, runs=None):
        self.runs = runs

    def get(self, path):
        if self.runs is None:
            raise RestError("gh api: HTTP 502")
        return {"workflow_runs": self.runs}


def given(arguments):
    """The inputs of a `gh workflow run`."""
    return dict(arguments[number + 1].split("=", 1)
                for number, one in enumerate(arguments) if one == "-f")


def inputs(name):
    """{input: its lines} of a workflow's dispatch."""
    text = (WORKFLOWS / name).read_text()
    block = text.split("  workflow_dispatch:\n    inputs:\n", 1)[1]
    found, key = {}, None
    for line in block.splitlines():
        if line and not line.startswith("      "):
            break
        if line.startswith("      ") and line[6:7].strip():
            key = line.strip().rstrip(":")
            found[key] = []
        elif key:
            found[key].append(line.strip())
    return found


class StartTest(unittest.TestCase):
    def test_each_loop_gets_only_inputs_it_has(self):
        # Research's run is told no work: it finds what is owed (owed.py).
        for loop, expected in (
                ("review", {"kind": "auto", "hint": "goes on after a wait"}),
                ("research", {"resume": "true"})):
            arguments = restart.start(loop)
            name = restart.LOOPS[loop]
            self.assertEqual(arguments[:5],
                             ["workflow", "run", name, "--ref", "main"])
            self.assertLessEqual(set(given(arguments)), set(inputs(name)))
            self.assertEqual(given(arguments), expected)


class LaterTest(unittest.TestCase):
    def later(self, runs, loop="review"):
        return restart.later(FakeRest(runs), "o/r", loop, BACK)

    def test_it_starts_one_wait_for_each_loop_and_time(self):
        wanted = self.later([])
        self.assertEqual(wanted[:5],
                         ["workflow", "run", "resume.yml", "--ref", "main"])
        self.assertEqual(given(wanted), {
            "loop": "review", "until": str(BACK), "at": "2026-12-25 15:50"})
        self.assertEqual(set(given(wanted)), set(inputs("resume.yml")))
        same = {"display_title": "resume review at 2026-12-25 15:50"}
        for status in ("queued", "in_progress", "pending"):
            self.assertIsNone(self.later([dict(same, status=status)]))
        for other in (dict(same, status="completed"),
                      {"display_title": "resume review at 2026-12-25 20:50",
                       "status": "in_progress"},
                      {"display_title": "resume research at 2026-12-25 "
                       "15:50", "status": "in_progress"}):
            self.assertEqual(self.later([other]), wanted)
        # GitHub cannot say: a second wait replaces the first.
        self.assertEqual(self.later(None), wanted)

    def test_the_workflow_names_its_runs_so(self):
        text = (WORKFLOWS / "resume.yml").read_text()
        self.assertIn("\nrun-name: " + restart.TITLE.format(
            loop="${{ inputs.loop }}", at="${{ inputs.at }}") + "\n", text)
        self.assertIn("group: resume-${{ inputs.loop }}\n"
                      "  cancel-in-progress: true\n", text)
        self.assertIn(f"options: [{', '.join(restart.LOOPS)}]", text)

    def test_the_job_outlives_the_longest_sleep(self):
        text = (WORKFLOWS / "resume.yml").read_text()
        minutes = int(text.split("timeout-minutes: ")[1].split("\n")[0])
        self.assertEqual(restart.LONGEST / 60 + 20, minutes)
        self.assertLess(minutes, 360)

    def test_it_holds_no_secret_and_starts_no_model(self):
        text = (WORKFLOWS / "resume.yml").read_text()
        for absent in ("secrets.", "claude-code-action", "environment:"):
            self.assertNotIn(absent, text)


class CommandTest(unittest.TestCase):
    def test_one_loop_starts_another(self):
        with unittest.mock.patch.object(restart, "gh") as gh:
            for loop in restart.LOOPS:
                restart.main(["now", "--loop", loop])
                gh.assert_called_with(restart.start(loop))

    def main(self, *arguments, plan=None):
        with tempfile.TemporaryDirectory() as folder, \
                unittest.mock.patch.object(restart, "gh") as gh, \
                unittest.mock.patch.object(restart, "Rest",
                                           lambda: FakeRest([])), \
                unittest.mock.patch.object(restart.time, "sleep") as sleep, \
                unittest.mock.patch.object(restart.time, "time",
                                           lambda: BACK - 3600), \
                unittest.mock.patch("sys.stdout"):
            if plan is not None:
                path = Path(folder) / "plan.json"
                path.write_text(json.dumps(plan))
                arguments = (*arguments, "--plan", str(path))
            self.assertEqual(restart.main(list(arguments)), 0)
        started, = (call.args[0] for call in gh.call_args_list)
        return started, [call.args[0] for call in sleep.call_args_list]

    def test_the_plan_says_which_loop(self):
        plan = {"loop": "research", "hint": "design:pub/sub"}
        self.assertEqual(self.main("now", plan=plan)[0],
                         restart.start("research"))
        started, slept = self.main("later", "--until", str(BACK), plan=plan)
        self.assertEqual(given(started)["loop"], "research")
        self.assertEqual(slept, [])

    def test_it_sleeps_until_the_reset_and_no_longer_than_a_job(self):
        for until, pause in ((BACK, 3600 + restart.SPARE),
                             (BACK - 7200, 0),
                             (BACK + 7 * 86400, restart.LONGEST)):
            started, slept = self.main("wait", "--until", str(until),
                                       "--loop", "review")
            self.assertEqual(slept, [pause])
            self.assertEqual(started, restart.start("review"))


class MainCiTest(unittest.TestCase):
    """The end of a ci run that a workflow's own token started wakes nothing,
    so its last job does."""

    def test_each_loop_starts_once_it_has_ended(self):
        calls = []
        with unittest.mock.patch.object(restart, "Rest") as rest, \
                unittest.mock.patch.object(restart, "gh", calls.append), \
                unittest.mock.patch.object(restart.time, "time",
                                           return_value=1798560000.5):
            rest.return_value.get.return_value = {"workflow_runs": []}
            self.assertEqual(restart.main(["main-ci"]), 0)
        self.assertEqual([call[6] for call in calls],
                         ["loop=review", "loop=research", "loop=self-improve"])
        # An evaluation is only the self-improve loop's to go on with.
        with unittest.mock.patch.object(restart, "Rest") as rest, \
                unittest.mock.patch.object(restart, "gh", calls.append), \
                unittest.mock.patch.object(restart.time, "time",
                                           return_value=1798560000.5):
            rest.return_value.get.return_value = {"workflow_runs": []}
            self.assertEqual(restart.main(["ended"]), 0)
        self.assertEqual([call[6] for call in calls[3:]],
                         ["loop=self-improve"])
        for call in calls:
            # resume.yml adds SPARE, by when the run has ended.
            self.assertEqual(call[:5], ["workflow", "run", "resume.yml",
                                        "--ref", "main"])
            self.assertIn("until=1798560000", call)

    def test_the_last_job_of_ci_asks_for_it(self):
        text = (WORKFLOWS / "ci.yml").read_text()
        self.assertIn("\n  workflow_dispatch:\n", text.split("\njobs:\n")[0])
        jobs = re.findall(r"^  ([\w-]+):$", text.split("\njobs:\n")[1], re.M)
        wake = text.split("\n  wake:\n")[1]
        # It waits for every other job: one that is left out could still run.
        needs = re.search(r"needs: \[(.*)\]", wake)[1].split(", ")
        self.assertEqual(sorted(needs), sorted(
            set(jobs) - {"wake", "improve-proofs"}))
        for part in ("always()", "github.event_name == 'workflow_dispatch'",
                     "github.ref == 'refs/heads/main'",
                     "continue-on-error: true", "restart.py main-ci"):
            self.assertIn(part, wake)


class RecordTest(unittest.TestCase):
    """automation.yml's Record job, which starts it."""

    def test_record_starts_the_wait_and_a_refused_research_turn(self):
        text = (WORKFLOWS / "automation.yml").read_text()
        record = text.split("\n  record:\n")[1]
        steps = {step.split("\n")[0]: step
                 for step in record.split("\n      - name: ")}
        wait = steps["Have the loop started again after a wait or a failure"]
        for part in ("steps.record.outputs.quota_back != ''",
                     "steps.record_2.outputs.quota_back != ''",
                     "github.ref == 'refs/heads/main'",
                     "continue-on-error: true", "restart.py later"):
            self.assertIn(part, wait)
        turn = steps["Go on with what else the loop owes"]
        for part in ("inputs.loop != 'review'", "restart.py now",
                     "--plan"):
            self.assertIn(part, turn)
        other = steps["Start the loop whose turn it is with an improvement"]
        for part in ("needs.decide.outputs.wake != ''",
                     "github.ref == 'refs/heads/main'",
                     'restart.py now --loop "${LOOP}"'):
            self.assertIn(part, other)
        self.assertIn("      wake: ${{ steps.plan.outputs.wake }}\n", text)
        for part in ("restart.py now",
                     "steps.record.outputs.chain == 'true'"):
            self.assertIn(part, turn)
        # The run log has the run by then: the next one reads it.
        names = list(steps)
        self.assertLess(names.index("Append to the run log"),
                        names.index(turn.split("\n")[0]))
        self.assertIn("resume.yml", " ".join(coordinator.PROTECTED))

    def test_a_design_that_only_the_owner_releases_is_told_once(self):
        text = (WORKFLOWS / "automation.yml").read_text()
        self.assertIn("      waits_for_owner: "
                      "${{ steps.plan.outputs.waits_for_owner }}\n", text)
        step = text.split(
            "      - name: Tell the owner that a design waits for them\n")[
                1].split("\n      - name: ")[0]
        script = textwrap.dedent(step.split("        run: |\n")[1])
        with tempfile.TemporaryDirectory() as folder:
            calls, gh = Path(folder, "calls"), Path(folder, "gh")
            gh.write_text("#!/bin/bash\n"
                          'if [[ "$2" == list ]]; then echo "${TOLD}"; else '
                          'printf "%s\\n" "$@" > "${CALLS}"; fi\n')
            gh.chmod(0o755)
            title = "A design waits for you: a: its phase 2 was closed"
            for told, opens in (("Another issue", True), (title + "!", True),
                                (f"Another issue\n{title}", False)):
                calls.write_text("")
                subprocess.run(["bash", "-e", "-c", script], check=True, env={
                    "PATH": f"{folder}:{os.environ['PATH']}",
                    "CALLS": str(calls), "TOLD": told,
                    "GITHUB_REPOSITORY": "o/r",
                    "GITHUB_REPOSITORY_OWNER": "o",
                    "WAITS": "a: its phase 2 was closed"})
                self.assertEqual(title in calls.read_text().split("\n"),
                                 opens, told)

    def test_a_resumed_turn_is_told_apart_from_the_owners_request(self):
        for name in owed.WORKFLOWS.values():
            text = (WORKFLOWS / name).read_text()
            self.assertIn("      kind: ${{ inputs.resume && 'resume' || "
                          "github.event_name == 'workflow_dispatch' && "
                          "'scheduled' || 'auto' }}\n", text, name)

    def test_the_owners_requests_are_found_by_their_runs_names(self):
        # owed.requests finds a request that could not start by the name
        # that GitHub gave its run.
        for loop, name in owed.WORKFLOWS.items():
            text = (WORKFLOWS / name).read_text()
            title = " ".join(text.split("\nrun-name: >-\n")[1].split(
                "\n\n")[0].split())
            prefix, choices = title.split("${{ ")
            self.assertTrue(choices.endswith(" || 'started by hand' }}"),
                            name)
            self.assertIn(" || inputs.resume && 'goes on' || ", choices)
            found = owed.TITLE.fullmatch(prefix + "started by hand")
            self.assertTrue(found and not found["design"], name)
            self.assertIsNone(owed.TITLE.fullmatch(prefix + "goes on"))
            if loop == owed.RESEARCH:
                self.assertIn("inputs.design && format('design {0}', "
                              "inputs.design)", choices)
                self.assertEqual(owed.TITLE.fullmatch(
                    prefix + "design pub/sub")["design"], "pub/sub")


if __name__ == "__main__":
    unittest.main()

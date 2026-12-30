#!/usr/bin/env python3
"""Tests of ci_failures.py, and of next_step.py's decisions with it, on
GitHub responses recorded from this repository's runs: in
testdata/ci-runs.json, the first attempts of five ci runs that passed when
rerun, main's latest runs, a run of main cancelled when a job ran out of
time, a benchmark run whose verdict failed, and the runs, files, and
benchmark comment routine_fire_test.py's gate cases read; and pull request
#123's (testdata/pr123.json). Cases change them where they need to. No
test reaches the network.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import copy
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import ci_failures  # noqa: E402
import next_step  # noqa: E402
from gh_rest import RestError  # noqa: E402

REPOSITORY = "Amadeus-cyf/erukv"
BASE = f"repos/{REPOSITORY}"
ROOT = os.path.abspath(os.path.join(DIRECTORY, "../../.."))
NOW = datetime.datetime(2026, 12, 3, 13, 30, tzinfo=datetime.timezone.utc)
CI = ci_failures.CI_WORKFLOW
BENCHMARK = ci_failures.BENCHMARK_WORKFLOW
OPEN_PULLS = f"{BASE}/pulls?state=open"
MAIN_RUNS = (f"{BASE}/actions/workflows/ci.yml/runs"
             "?branch=main&per_page=30")
RECENT_RUNS = (f"{BASE}/actions/workflows/ci.yml/runs"
               "?status=success&created=%3E%3D2026-11-26")
RECENT_PULLS = (f"{BASE}/pulls?state=all&sort=created&direction=desc"
                "&per_page=50")
# main at fb6bf27: both NetBSD jobs failed to install their tools, and no
# runner took macOS' sanitizer job.
NETBSD_RUN = 46912265524
MAIN_RUN = NETBSD_RUN + 1  # red_main's: NETBSD_RUN's first attempt, failed
MAIN_HEAD = "fb6bf27e8aa1e54a756e5ab999c528772da7eef8"
# Branch mimalloc-page-meta at b795c10, and lookup-inline: an OpenBSD job's
# integration tests failed.
OPENBSD_RUN = 47099341441
FLAKE_HEAD = "b795c10c9f413603c6ed87381aea1116a1917e02"
# A run of main: the owner cancelled OpenBSD's job, OWNER_CANCEL_JOB.
OWNER_CANCEL_RUN = 46904443945
OWNER_CANCEL_JOB = 143542728990
# main at 39b977c, attempt 1: OpenBSD's unit tests ran out of time, and the
# run ended cancelled.
TIMEOUT_RUN = 47101118072
TIMEOUT_JOB = 144234915765
TIMEOUT_HEAD = "39b977c9991f1a5e58c31ca3e602c1c4476d46de"
# #144 (branch automation-upstream-checks at c4c1369), labeled: ci passed,
# and benchmark.yml skipped its run, off auto/. It changes only .claude/.
LABELED_HEAD = "c4c1369e275edcc2390ae3446bcce93b81628c27"
LABELED_CI = 47101880368
SKIPPED_BENCHMARK = 47101880652
# #143 (mimalloc-page-meta at FLAKE_HEAD): main's dispatched benchmark run,
# named "benchmark", which the comment on #143 names; and #143's ci run.
DISPATCHED_RUN = 47099396049
UNACQUIRED_RUN = 46860951351  # no runner took macOS' release job
VERDICT_RUN = 47099400803  # a dispatched benchmark: the verdict failed
PR123_HEAD = "5505e7a95b77bf3657d794910ce6a542378b62e9"
IMPLEMENT = {"action": "implement", "pr": None,
             "reason": "no auto/ pull request is open"}


RERUN_SCRIPT = os.path.join(ROOT, "scripts", "rerun_unacquired_jobs.sh")
# GitHub's annotation on a job it gave up finding a runner for.
UNACQUIRED = ("The job was not acquired by Runner of type hosted even after "
              "multiple attempts")
# Its annotation on one whose runner it lost, and the job's steps (run
# 51790668131, attempts 1 and 2).
LOST = ("The hosted runner lost communication with the server. Anything in "
        "your workflow that terminates the runner process, starves it for "
        "CPU/Memory, or blocks its network access can cause this error.")
LOST_STEPS = [
    {"name": "Set up job", "status": "completed", "conclusion": "success"},
    {"name": "Configure debug build", "status": "completed",
     "conclusion": "success"},
    {"name": "Build debug target", "status": "in_progress",
     "conclusion": None},
    {"name": "Run unit test suites", "status": "pending",
     "conclusion": None}]
# A gh for RerunUnacquiredJobsTest: "gh api PATH [--paginate] --jq FILTER"
# prints the response recorded for PATH in $GH_RESPONSES through jq, as gh's
# --jq does, and "gh api -X POST PATH" is noted in $GH_POSTS.
FAKE_GH = """
import json, os, subprocess, sys
arguments = sys.argv[2:]
if "-X" in arguments:
    with open(os.environ["GH_POSTS"], "a") as posts:
        posts.write(arguments[arguments.index("-X") + 2] + "\\n")
    sys.exit(0)
with open(os.environ["GH_RESPONSES"]) as file:
    responses = json.load(file)
if arguments[0] not in responses:
    sys.exit("gh: Not Found (HTTP 404)")
sys.exit(subprocess.run(
    ["jq", "-r", arguments[arguments.index("--jq") + 1]],
    input=json.dumps(responses[arguments[0]]), text=True).returncode)
"""


def testdata(name):
    with open(os.path.join(DIRECTORY, "testdata", name)) as file:
        return json.load(file)


def at(minutes_ago, now=NOW):
    return (now - datetime.timedelta(minutes=minutes_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def failing_at(jobs, step):
    """Jobs with the step each failed at renamed."""
    jobs = copy.deepcopy(jobs)
    for job in jobs:
        for each in job.get("steps") or []:
            if each.get("conclusion") == "failure":
                each["name"] = step
    return jobs


def named(jobs, *names):
    return [copy.deepcopy(job) for job in jobs if job["name"] in names]


class FakeRest:
    """Serves recorded responses by path; get_all ignores pagination, and a
    RestError among the responses is raised."""

    def __init__(self, responses):
        self.responses = responses

    def get(self, path):
        if path not in self.responses:
            raise RestError(f"no fixture for {path}")
        value = self.responses[path]
        if isinstance(value, RestError):
            raise value
        return copy.deepcopy(value)

    def get_all(self, path, key=None):
        data = self.get(path)
        return data[key] if key else data

    def download(self, path):
        raise RestError(f"no download for {path}")


class CiCase(unittest.TestCase):
    """The recorded runs, and helpers that add pull requests and runs. It
    has no tests of its own; routine_fire_test.py builds on it too."""

    def setUp(self):
        self.responses = testdata("ci-runs.json")
        self.responses[OPEN_PULLS] = []
        self.responses[RECENT_PULLS] = []
        for head in (MAIN_HEAD, FLAKE_HEAD):
            self.responses[f"{BASE}/commits/{head}/comments"] = []
        self.next_id = 50000000000

    def recorded(self, run_id):
        return self.responses[f"{BASE}/actions/runs/{run_id}"]

    def jobs(self, run_id, attempt=1):
        return self.responses[
            f"{BASE}/actions/runs/{run_id}/attempts/{attempt}/jobs"]["jobs"]

    def set_jobs(self, run, jobs):
        self.responses[f"{BASE}/actions/runs/{run['id']}/attempts/"
                       f"{run['run_attempt']}/jobs"] = {"jobs": jobs}

    def no_flakes(self):
        self.responses[RECENT_RUNS] = {"workflow_runs": []}

    def red_main(self, minutes_ago=30, attempt=1, jobs=None):
        """main's head fails as NETBSD_RUN's first attempt did, in a run of
        its own (MAIN_RUN), so the flakes NETBSD_RUN shows stay."""
        run = copy.deepcopy(self.recorded(NETBSD_RUN))
        run.update(id=MAIN_RUN, status="completed", conclusion="failure",
                   run_attempt=attempt, updated_at=at(minutes_ago))
        self.responses[f"{BASE}/actions/runs/{run['id']}"] = run
        self.set_jobs(run, self.jobs(NETBSD_RUN) if jobs is None else jobs)
        self.responses[MAIN_RUNS] = {"workflow_runs": [run]}
        self.responses[f"{BASE}/git/ref/heads/main"] = {
            "object": {"sha": MAIN_HEAD}}
        return run

    def pull(self, number, branch, head=None, draft=False,
             repository=REPOSITORY):
        head = head or f"{number:040x}"
        pull = {"number": number, "title": f"Change {number}",
                "draft": draft, "head": {"ref": branch, "sha": head,
                                         "repo": {"full_name": repository}}}
        self.responses[OPEN_PULLS].append(pull)
        self.responses.setdefault(f"{BASE}/actions/runs?head_sha={head}",
                                  {"workflow_runs": []})
        self.responses.setdefault(f"{BASE}/issues/{number}/comments", [])
        self.responses.setdefault(f"{BASE}/pulls/{number}/files", [
            {"filename": "server/db/db.cpp", "status": "modified"}])
        ref = urllib.parse.quote(branch, safe="/")
        self.responses[f"{BASE}/git/ref/heads/{ref}"] = {
            "object": {"sha": head}}
        return pull

    def run_on(self, pull, jobs=(), path=CI, conclusion="failure",
               status="completed", attempt=1, created=60, updated=30,
               event="pull_request"):
        """A run on the pull request's head, created and last updated the
        given minutes before NOW."""
        self.next_id += 1
        head = pull["head"]
        run = {"id": self.next_id, "name": ci_failures.WORKFLOWS[path],
               "path": path, "event": event, "status": status,
               "conclusion": conclusion if status == "completed" else None,
               "run_attempt": attempt, "head_branch": head["ref"],
               "head_sha": head["sha"],
               "head_repository": {"full_name": head["repo"]["full_name"]},
               "html_url": f"https://github.com/{REPOSITORY}/actions/runs/"
               f"{self.next_id}", "created_at": at(created),
               "updated_at": at(updated)}
        self.responses[f"{BASE}/actions/runs?head_sha={head['sha']}"][
            "workflow_runs"].append(run)
        self.responses[f"{BASE}/actions/runs/{run['id']}"] = run
        self.set_jobs(run, list(jobs))
        return run

    def comment_fix(self, path, minutes_ago):
        self.responses[path].append(
            {"body": f"{ci_failures.CI_FIX_POST} looked at it",
             "created_at": at(minutes_ago)})

    def test_only_the_agents_say_that_a_failure_is_answered(self):
        def post(login, association, body=ci_failures.CI_FIX_POST + " x"):
            return {"body": body, "created_at": login,
                    "user": login and {"login": login},
                    "author_association": association}
        self.assertEqual(ci_failures.fix_posts([
            post("claude[bot]", "NONE"), post("Amadeus-cyf", "OWNER"),
            post("somebody", "NONE"), post("former", "CONTRIBUTOR"),
            post("other[bot]", "MEMBER"), post(None, "NONE"),
            post("claude[bot]", "NONE", "> " + ci_failures.CI_FIX_POST)]),
            ["Amadeus-cyf", "claude[bot]"])

    def gather(self, now=NOW, flakes=True):
        return ci_failures.gather(FakeRest(self.responses), REPOSITORY,
                                  self.responses[OPEN_PULLS], now=now,
                                  flakes=flakes)

    def decide(self, step=IMPLEMENT, now=NOW):
        return ci_failures.decide(self.gather(now), step, now)


class ClassifyTest(CiCase):
    def test_recorded_jobs(self):
        failed = ci_failures.failures(self.jobs(NETBSD_RUN))
        self.assertEqual(
            [(f["job"], f["kind"], f["step"], f["deterministic"])
             for f in failed],
            [("Sanitizers / macos-latest", "runner", None, False),
             ("Build & Test / NetBSD 11.1", "step",
              "Install CMake and the compiler", False),
             ("Release / NetBSD 11.1", "step",
              "Install CMake and the compiler", False)])
        self.assertTrue(ci_failures.rerun_may_fix(failed))
        unacquired = ci_failures.failures(self.jobs(UNACQUIRED_RUN))
        self.assertEqual([f["kind"] for f in unacquired], ["runner"])
        self.assertFalse(ci_failures.rerun_may_fix(unacquired))
        lost = {"id": 1, "name": "Build & Test / macos-26-intel",
                "conclusion": "failure", "steps": LOST_STEPS}
        [failure] = ci_failures.failures([lost])
        self.assertEqual((failure["kind"], failure["step"]), ("runner", None))
        for steps in (
                # A test failed, and what came after it was skipped or cut.
                [*LOST_STEPS[:2], dict(LOST_STEPS[2], conclusion="failure"),
                 LOST_STEPS[3]],
                # Every step ran: something else failed the job.
                LOST_STEPS[:2]):
            [failure] = ci_failures.failures([dict(lost, steps=steps)])
            self.assertEqual(failure["kind"], "step")
        self.assertEqual(ci_failures.failures(
            [dict(lost, conclusion="cancelled")]), [])
        # A job cancelled with its run did not fail; one that ran out of
        # time did, at the step that was running.
        cancelled = self.jobs(OWNER_CANCEL_RUN)
        self.assertEqual(ci_failures.failures(cancelled), [])
        [late] = ci_failures.failures(cancelled,
                                      timed_out={OWNER_CANCEL_JOB})
        self.assertEqual((late["kind"], late["step"], late["timed_out"]),
                         ("step", "Run unit test suites", True))
        self.assertTrue(ci_failures.rerun_may_fix([late]))
        built = failing_at(self.jobs(OPENBSD_RUN), "Build release targets")
        self.assertFalse(ci_failures.rerun_may_fix(
            ci_failures.failures(built)))

    def test_a_timeout_is_told_from_a_cancel_by_its_annotation(self):
        scan = ci_failures.Scan(FakeRest(self.responses), REPOSITORY)
        run = self.recorded(TIMEOUT_RUN)
        self.assertEqual(scan.timeouts(self.jobs(TIMEOUT_RUN)),
                         {TIMEOUT_JOB})
        self.assertTrue(scan.red(run))
        [failure] = scan.failed_jobs(run)
        self.assertEqual((failure["job"], failure["step"],
                          failure["timed_out"]),
                         ("Build & Test / OpenBSD 8.0",
                          "Run unit test suites", True))
        # The owner's cancel says nothing. Without its annotations, a job
        # counts as cancelled (the error is listed); without its run's
        # jobs, the run is not known.
        owner = {**self.recorded(OWNER_CANCEL_RUN), "run_attempt": 1,
                 "conclusion": "cancelled"}
        self.assertFalse(scan.red(owner))
        self.assertEqual(scan.errors, [])
        del self.responses[f"{BASE}/check-runs/{TIMEOUT_JOB}/annotations"]
        scan = ci_failures.Scan(FakeRest(self.responses), REPOSITORY)
        self.assertFalse(scan.red(run))
        self.assertEqual(len(scan.errors), 1)
        self.responses[f"{BASE}/actions/runs/{TIMEOUT_RUN}/attempts/1/jobs"
                       ] = RestError("HTTP 502")
        scan = ci_failures.Scan(FakeRest(self.responses), REPOSITORY)
        self.assertIsNone(scan.red(run))
        self.assertEqual(len(scan.errors), 1)

    def test_benchmark_verdict_or_error(self):
        run = self.recorded(VERDICT_RUN)
        failed = ci_failures.run_failures(run, self.jobs(VERDICT_RUN))
        self.assertEqual([(f["job"], f["kind"]) for f in failed],
                         [("Report", "verdict")])
        self.assertEqual(ci_failures.step_failures(failed), [])
        # In a ci run, a job of that name is a job like any other.
        self.assertEqual(ci_failures.failures(self.jobs(VERDICT_RUN))[0][
            "kind"], "step")
        # A measurement that failed is the workflow's error, whatever the
        # verdict then says.
        jobs = self.jobs(VERDICT_RUN)
        measure = next(j for j in jobs if j["name"].startswith("Measure"))
        measure.update(conclusion="failure", steps=[
            {"name": "Build base and head", "conclusion": "failure"}])
        failed = ci_failures.run_failures(run, jobs)
        self.assertEqual([(f["job"], f["kind"], f["deterministic"])
                          for f in ci_failures.step_failures(failed)],
                         [("Measure (Linux x86_64, cpu)", "step", True)])
        startup = {**run, "conclusion": "startup_failure"}
        [failure] = ci_failures.run_failures(startup, [])
        self.assertEqual((failure["step"], failure["deterministic"]),
                         ("startup", True))

    def test_the_verdict_check_is_not_a_job(self):
        # GitHub lists the check the Report job posts among the jobs of the
        # run whose check suite it lands in, with no steps: red with a
        # verdict against the change, as here, and neutral when the verdict
        # is incomplete (run 50803078054's attempts). Without steps it
        # looked like a job no runner took.
        run = self.recorded(VERDICT_RUN)
        check = {"id": 157264565144, "name": ci_failures.VERDICT_CHECK,
                 "conclusion": "failure", "steps": []}
        failed = ci_failures.run_failures(run, [*self.jobs(VERDICT_RUN),
                                                check])
        self.assertEqual([(f["job"], f["kind"]) for f in failed],
                         [("Report", "verdict")])
        # It may land in a ci run's check suite on that commit too.
        self.assertEqual(ci_failures.failures([check]), [])
        self.assertIsNone(ci_failures.classify(
            {**check, "conclusion": "neutral"}, benchmark=True))

    def test_the_verdict_step_has_its_old_and_new_names(self):
        # The recorded run is from before the rename.
        jobs = self.jobs(VERDICT_RUN)
        report = next(j for j in jobs if j["name"] == "Report")
        old = next(s["name"] for s in report["steps"]
                   if s["conclusion"] == "failure")
        self.assertNotEqual(old, ci_failures.VERDICT_STEP)
        self.assertEqual(ci_failures.VERDICT_STEPS,
                         {old, ci_failures.VERDICT_STEP})
        for step in report["steps"]:
            if step["name"] == old:
                step["name"] = ci_failures.VERDICT_STEP
        failed = ci_failures.run_failures(self.recorded(VERDICT_RUN), jobs)
        self.assertEqual([(f["job"], f["kind"], f["step"]) for f in failed],
                         [("Report", "verdict", ci_failures.VERDICT_STEP)])
        self.assertEqual(ci_failures.step_failures(failed), [])
        # Another step of the Report job is a failure like any other.
        for step in report["steps"]:
            if step["name"] == ci_failures.VERDICT_STEP:
                step["name"] = "Post the verdict check"
        [failure] = ci_failures.run_failures(self.recorded(VERDICT_RUN), jobs)
        self.assertEqual((failure["kind"], failure["deterministic"]),
                         ("step", False))

    def test_deterministic_steps_are_the_workflows(self):
        names = set()
        for workflow in ("ci.yml", "benchmark.yml"):
            path = os.path.join(ROOT, ".github", "workflows", workflow)
            with open(path) as file:
                for line in file:
                    found = re.match(r"\s*- name: (.+?)\s*$", line)
                    if found:
                        names |= {found[1].replace("${{ matrix.preset }}",
                                                   preset)
                                  for preset in ("debug", "release")}
        self.assertEqual(ci_failures.DETERMINISTIC_STEPS - names, set())
        self.assertIn(ci_failures.VERDICT_STEP, names)
        # The old name is only for runs from before the rename.
        self.assertEqual(ci_failures.VERDICT_STEPS & names,
                         {ci_failures.VERDICT_STEP})
        with open(os.path.join(ROOT, ".github", "workflows",
                               "benchmark.yml")) as file:
            self.assertIn(f'name: "{ci_failures.VERDICT_CHECK}"', file.read())


@unittest.skipUnless(shutil.which("jq"), "jq stands in for gh's --jq")
class RerunUnacquiredJobsTest(unittest.TestCase):
    """scripts/rerun_unacquired_jobs.sh, which rerun.yml runs on a failed ci
    or benchmark run, with FAKE_GH as its gh."""

    RUN = f"{BASE}/actions/runs/7"
    BRANCH = f"{BASE}/git/ref/heads/feature"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        gh = os.path.join(self.directory, "gh")
        with open(gh, "w") as file:
            file.write(f"#!{sys.executable}{FAKE_GH}")
        os.chmod(gh, 0o755)
        self.responses = {
            self.RUN: {"run_attempt": 1, "conclusion": "failure",
                       "head_branch": "feature", "head_sha": "a" * 40,
                       "head_repository": {"full_name": REPOSITORY}},
            self.BRANCH: {"object": {"sha": "a" * 40}}}

    def jobs(self, *jobs, attempt=1):
        """Sets the attempt's jobs, each a name, a conclusion, its check
        run's annotation (None for none), and its steps, if any."""
        listed = []
        for number, (name, conclusion, note, *steps) in enumerate(jobs, 1):
            listed.append({"id": number, "name": name,
                           "conclusion": conclusion,
                           "steps": steps[0] if steps else []})
            self.responses[f"{BASE}/check-runs/{number}/annotations"] = (
                [{"message": note}] if note else [])
        self.responses[f"{self.RUN}/attempts/{attempt}/jobs"] = {
            "jobs": listed}

    def rerun(self, dry_run=True):
        """The script's last line, and the paths it posted to."""
        responses = os.path.join(self.directory, "responses.json")
        with open(responses, "w") as file:
            json.dump(self.responses, file)
        posts = os.path.join(self.directory, "posts")
        with open(posts, "w"):
            pass
        environment = {
            "PATH": self.directory + os.pathsep + os.environ["PATH"],
            "GITHUB_REPOSITORY": REPOSITORY, "GH_RESPONSES": responses,
            "GH_POSTS": posts, "RERUN_DELAY": "0"}
        if dry_run:
            environment["DRY_RUN"] = "1"
        done = subprocess.run([RERUN_SCRIPT, "7"], capture_output=True,
                              text=True, check=True, env=environment)
        with open(posts) as file:
            return done.stdout.splitlines()[-1], file.read().split()

    def test_a_job_no_runner_took_is_rerun(self):
        self.jobs(("Build & Test / ubuntu-26.04", "success", None),
                  ("Fuzz Smoke / Ubuntu", "skipped", None),
                  ("Sanitizers / macos-latest", "cancelled", UNACQUIRED))
        self.assertEqual(self.rerun(), (
            "Would rerun 1 job(s) of run 7, attempt 1", []))
        self.assertEqual(self.rerun(dry_run=False), (
            "Rerunning 1 job(s) of run 7",
            [f"{self.RUN}/rerun-failed-jobs"]))

    def test_a_job_whose_runner_was_lost_is_rerun(self):
        name = "Build & Test / macos-26-intel"
        lost = (name, "failure", LOST, LOST_STEPS)
        self.jobs(("Build & Test / ubuntu-26.04", "success", None), lost,
                  ("Sanitizers / macos-latest", "cancelled", UNACQUIRED))
        self.assertEqual(self.rerun(dry_run=False), (
            "Rerunning 2 job(s) of run 7",
            [f"{self.RUN}/rerun-failed-jobs"]))
        self.jobs(lost, ("Build & Test / OpenBSD 8.0", "failure",
                         "Process completed with exit code 8."))
        self.assertEqual(self.rerun(dry_run=False)[1], [])

    def test_the_script_and_the_classifier_agree_on_a_lost_runner(self):
        # Where they differ, a job waits for a rerun that does not come.
        name = "Build & Test / macos-26-intel"
        failed = [*LOST_STEPS[:2], dict(LOST_STEPS[2], conclusion="failure"),
                  LOST_STEPS[3]]
        for job, reruns in (
                ((name, "failure", LOST, LOST_STEPS), True),
                # GitHub has other words for it.
                ((name, "failure", "The hosted runner encountered an error "
                  "while running your job.", LOST_STEPS), True),
                ((name, "failure", LOST, failed), False),
                ((name, "failure", LOST, LOST_STEPS[:2]), False),
                # The owner cancelled the run.
                ((name, "cancelled", None, LOST_STEPS), False),
                (("Report", "failure", LOST, LOST_STEPS), False)):
            self.jobs(job)
            self.assertEqual(bool(self.rerun(dry_run=False)[1]), reruns, job)
            found = ci_failures.classify(
                {"id": 1, "name": job[0], "conclusion": job[1],
                 "steps": job[3]}, benchmark=job[0] == "Report") or {}
            self.assertEqual(found.get("kind") == "runner", reruns, job)

    def test_the_script_and_the_gate_agree_on_a_repeat(self):
        # Where they differ, a pull request's gate waits for a repeat that
        # does not come, or a full run cancels the one that does.
        untaken = ("Measure (macOS arm64, cpu)", "cancelled", UNACQUIRED)
        late = ("Measure (macOS arm64, memory)", "cancelled",
                f"The job {ci_failures.TIMEOUT_NOTE} of 1h15m0s",
                [{"name": "Measure", "conclusion": "cancelled"}])
        run = self.responses[self.RUN]
        run.update(id=7, path=ci_failures.BENCHMARK_WORKFLOW,
                   status="completed", updated_at=at(2))
        here, moved = ({"object": {"sha": sha * 40}} for sha in "ab")
        for jobs, branch, fields, reruns in (
                ([untaken], here, {}, True),
                ([untaken], moved, {}, False),
                ([untaken], None, {}, False),
                ([untaken], here, {"run_attempt": 3}, True),
                ([untaken], here, {"run_attempt": 4}, False),
                ([untaken], here, {"conclusion": "cancelled"}, False),
                ([untaken, late], here, {"run_attempt": 2}, False),
                ([], here, {}, False)):
            run.update({"run_attempt": 1, "conclusion": "failure", **fields})
            self.responses[self.BRANCH] = branch
            if not branch:
                del self.responses[self.BRANCH]
            self.jobs(*jobs, ("Report", "failure", None, [
                {"name": ci_failures.VERDICT_STEP, "conclusion": "failure"}]),
                attempt=run["run_attempt"])
            case = (jobs, branch, fields)
            self.assertEqual(bool(self.rerun(dry_run=False)[1]), reruns, case)
            self.assertEqual(bool(ci_failures.repeat_coming(
                FakeRest(self.responses), REPOSITORY, run, NOW)), reruns,
                case)

    def test_the_benchmarks_report_and_its_verdict_check_do_not_count(self):
        # Run 50803078054's first two attempts: no runner took one Measure
        # job, the Report job judged the rest, and GitHub listed the neutral
        # "Benchmark verdict" check it posted among the run's jobs. That
        # check has no annotation, so it stopped the rerun both times.
        self.jobs(("Measure (macOS arm64, memory)", "success", None),
                  ("Measure (macOS arm64, cpu)", "cancelled", UNACQUIRED),
                  ("Report", "success", None),
                  (ci_failures.VERDICT_CHECK, "neutral", None))
        self.assertEqual(self.rerun()[0],
                         "Would rerun 1 job(s) of run 7, attempt 1")
        # A verdict against the change fails the Report job and its check.
        self.jobs(("Measure (macOS arm64, cpu)", "cancelled", UNACQUIRED),
                  ("Report", "failure", None),
                  (ci_failures.VERDICT_CHECK, "failure", None))
        self.assertEqual(self.rerun()[0],
                         "Would rerun 1 job(s) of run 7, attempt 1")
        # With every job run, the verdict is the benchmark's answer.
        self.jobs(("Report", "failure", None),
                  (ci_failures.VERDICT_CHECK, "failure", None))
        self.assertEqual(self.rerun(dry_run=False),
                         ("Every job ran; not rerunning", []))
        with open(RERUN_SCRIPT) as file:
            self.assertIn(f'.name != "{ci_failures.VERDICT_CHECK}"',
                          file.read())

    def test_a_job_that_failed_by_itself_stops_the_rerun(self):
        self.jobs(("Sanitizers / macos-latest", "cancelled", UNACQUIRED),
                  ("Build & Test / OpenBSD 8.0", "failure",
                   "Process completed with exit code 8."))
        self.assertEqual(self.rerun(dry_run=False), (
            "Build & Test / OpenBSD 8.0 failed by itself; not rerunning",
            []))

    def test_what_is_never_rerun(self):
        unacquired = ("Sanitizers / macos-latest", "cancelled", UNACQUIRED)
        self.jobs(unacquired)
        run = self.responses[self.RUN]
        # A newer push: a rerun of the old head would cancel its run.
        self.responses[self.BRANCH]["object"]["sha"] = "b" * 40
        self.assertEqual(self.rerun(dry_run=False), (
            "The branch has moved on; not rerunning", []))
        del self.responses[self.BRANCH]
        self.assertEqual(self.rerun(dry_run=False), (
            "The branch has moved on; not rerunning", []))
        run["head_repository"]["full_name"] = "someone/erukv"
        self.assertEqual(self.rerun()[0], "Run 7 is a fork's")
        run.update(conclusion="cancelled")
        self.assertEqual(self.rerun()[0], "Run 7 did not fail")
        # The fourth attempt is the last.
        run.update(conclusion="failure", run_attempt=ci_failures.MAX_ATTEMPTS,
                   head_repository={"full_name": REPOSITORY})
        self.jobs(unacquired, attempt=ci_failures.MAX_ATTEMPTS)
        self.assertEqual(self.rerun()[0], "Run 7 has had 4 attempts")
        run.update(run_attempt=ci_failures.MAX_ATTEMPTS - 1)
        self.jobs(unacquired, attempt=ci_failures.MAX_ATTEMPTS - 1)
        self.assertEqual(self.rerun()[0],
                         "Would rerun 1 job(s) of run 7, attempt 3")


class MainTest(CiCase):
    def test_recorded_main_is_running(self):
        ci = self.gather()
        self.assertTrue(ci["main"]["pending"])
        self.assertFalse(ci["main"]["red"])
        self.assertEqual((ci["main_failed"], ci["main_read"]), ([], True))

    def test_red_main_is_fixed_first(self):
        self.red_main(minutes_ago=30)
        decision = self.decide()
        self.assertEqual((decision["action"], decision["pr"]),
                         ("fix-ci", None))
        failure = decision["failure"]
        self.assertEqual((failure["target"], failure["run"],
                          failure["attempt"], failure["fix_branch"]),
                         ("main", MAIN_RUN, 1, "auto/fix-ci-fb6bf27"))
        self.assertEqual(len(failure["failed"]), 3)
        # Both NetBSD jobs failed at that step before, and passed when
        # rerun.
        self.assertEqual(failure["cause"], "flaky")
        self.assertEqual(decision["step"]["action"], "implement")
        self.no_flakes()
        self.assertEqual(self.decide()["failure"]["cause"], "main")

    def test_a_rerun_comes_first(self):
        self.red_main(minutes_ago=10)
        decision = self.decide()
        self.assertEqual(decision["action"], "none")
        self.assertIn("rerun.yml reruns it once", decision["reason"])
        self.assertIn("no new pull request starts", decision["reason"])
        self.assertEqual(decision["ci_waiting"][0]["target"], "main")
        # A pull request's step stands.
        review = {"action": "review", "pr": 123, "reason": "round 1"}
        decision = self.decide(review)
        self.assertEqual((decision["action"], decision["pr"]),
                         ("review", 123))
        self.assertEqual(len(decision["ci_waiting"]), 1)

    def test_a_failure_a_rerun_repeats_is_fixed_at_once(self):
        self.red_main(minutes_ago=5, jobs=failing_at(
            self.jobs(NETBSD_RUN), "Build release targets"))
        decision = self.decide()
        self.assertEqual(decision["action"], "fix-ci")
        self.assertEqual(decision["failure"]["cause"], "main")

    def test_jobs_no_runner_took(self):
        unacquired = named(self.jobs(NETBSD_RUN), "Sanitizers / macos-latest")
        self.red_main(minutes_ago=10, jobs=unacquired)
        decision = self.decide()
        self.assertEqual(decision["action"], "none")
        self.assertIn("rerun_unacquired_jobs.sh", decision["reason"])
        self.red_main(minutes_ago=30, jobs=unacquired)
        decision = self.decide()
        self.assertEqual(decision["action"], "fix-ci")
        self.assertEqual(decision["failure"]["cause"], "runner")
        # rerun_unacquired_jobs.sh stops at attempt 4.
        self.red_main(minutes_ago=10, attempt=4, jobs=unacquired)
        self.assertEqual(self.decide()["action"], "fix-ci")

    def test_main_running_again_after_failing(self):
        red = self.red_main(minutes_ago=30)
        red["created_at"] = at(90)
        newer = {**red, "id": MAIN_RUN + 1, "head_sha": "e" * 40,
                 "status": "in_progress", "conclusion": None,
                 "created_at": at(10)}
        self.responses[MAIN_RUNS] = {"workflow_runs": [newer, red]}
        ci = self.gather()
        self.assertTrue(ci["main"]["pending"])
        self.assertEqual(ci["main_failed"], ["Build & Test / NetBSD 11.1",
                                             "Release / NetBSD 11.1"])
        decision = self.decide()
        self.assertEqual(decision["action"], "none")
        self.assertIn("runs again after failing", decision["reason"])
        # A pull request that fails only what main fails waits for it.
        pull = self.pull(140, "lookup-inline")
        self.run_on(pull, named(self.jobs(NETBSD_RUN),
                                "Build & Test / NetBSD 11.1"))
        decision = self.decide({"action": "none", "pr": None})
        self.assertEqual(decision["action"], "none")
        self.assertIn("main's fix covers it",
                      decision["ci_waiting"][0]["why"])

    def test_an_open_fix_waits(self):
        self.red_main()
        fix = self.pull(150, "auto/fix-ci-fb6bf27")
        self.run_on(fix, conclusion="success")
        decision = self.decide()
        self.assertEqual(decision["action"], "none")
        self.assertIn("#150 fixes it", decision["reason"])
        step = {"action": "review", "pr": 150, "reason": "round 1"}
        self.assertEqual(self.decide(step)["action"], "review")

    def test_a_rejected_fix_is_left_to_the_owner(self):
        self.red_main()
        rejected = {"number": 151, "state": "closed", "merged_at": None,
                    "created_at": at(300),
                    "head": {"ref": "auto/fix-ci-fb6bf27"}}
        self.responses[RECENT_PULLS] = [rejected]
        decision = self.decide()
        self.assertEqual(decision["action"], "none")
        self.assertIn("#151, its fix, was closed", decision["reason"])
        rejected["merged_at"] = at(200)
        self.assertEqual(self.decide()["action"], "fix-ci")

    def test_an_answered_run_waits(self):
        self.red_main(minutes_ago=30)
        comments = f"{BASE}/commits/{MAIN_HEAD}/comments"
        self.comment_fix(comments, minutes_ago=60)
        self.assertEqual(self.decide()["action"], "fix-ci")
        self.comment_fix(comments, minutes_ago=20)
        decision = self.decide()
        self.assertEqual(decision["action"], "none")
        self.assertIn("answered this run", decision["reason"])

    def test_a_timeout_on_main_is_a_failure(self):
        run = self.recorded(TIMEOUT_RUN)
        self.responses[MAIN_RUNS] = {"workflow_runs": [run]}
        self.responses[f"{BASE}/commits/{TIMEOUT_HEAD}/comments"] = []
        finished = ci_failures.parse_time(run["updated_at"])
        later = finished + datetime.timedelta(minutes=30)
        decision = self.decide(now=later)
        self.assertEqual((decision["action"], decision["failure"]["target"],
                          decision["failure"]["run"]),
                         ("fix-ci", "main", TIMEOUT_RUN))
        [failure] = decision["failure"]["failed"]
        self.assertEqual((failure["step"], failure["timed_out"]),
                         ("Run unit test suites", True))
        # rerun.yml reruns it first: a faster runner may finish in time.
        decision = self.decide(now=finished + datetime.timedelta(minutes=5))
        self.assertIn("rerun.yml reruns it once", decision["reason"])
        # The owner's cancel says nothing: main's run is the one before.
        self.responses[f"{BASE}/check-runs/{TIMEOUT_JOB}/annotations"] = (
            self.responses[f"{BASE}/check-runs/{OWNER_CANCEL_JOB}/"
                           "annotations"])
        older = {**run, "id": TIMEOUT_RUN - 1, "conclusion": "success",
                 "created_at": "2026-12-03T10:00:00Z"}
        self.responses[MAIN_RUNS] = {"workflow_runs": [run, older]}
        ci = self.gather(now=later)
        self.assertEqual((ci["main"]["run"], ci["main"]["red"]),
                         (TIMEOUT_RUN - 1, False))

    def test_an_unread_main_is_left_to_next_step(self):
        run = self.red_main()
        del self.responses[f"{BASE}/actions/runs/{run['id']}/attempts/1/jobs"]
        ci = self.gather()
        self.assertIsNone(ci["main"])
        self.assertFalse(ci["main_read"])
        decision = ci_failures.decide(ci, IMPLEMENT, NOW)
        self.assertEqual(decision["action"], "fix-flake")
        self.assertIn("could not read 1 thing", decision["reason"])
        self.assertIn(f"run {MAIN_RUN}'s jobs", decision["ci_errors"][0])


class PullRequestTest(CiCase):
    def setUp(self):
        super().setUp()
        self.no_flakes()

    def test_covered_by_main(self):
        self.red_main()
        pull = self.pull(140, "lookup-inline")
        self.run_on(pull, named(self.jobs(NETBSD_RUN),
                                "Build & Test / NetBSD 11.1"))
        decision = self.decide()
        self.assertEqual(decision["failure"]["target"], "main")
        self.assertEqual(decision["failure"]["covers"], [140])
        fix = self.pull(150, "auto/fix-ci-fb6bf27")
        self.run_on(fix, conclusion="success")
        decision = self.decide({"action": "none", "pr": 150})
        self.assertEqual(decision["action"], "none")
        self.assertEqual([(w["target"], w["pr"]) for w in
                          decision["ci_waiting"]],
                         [("main", None), ("pull-request", 140)])

    def test_main_fix_comes_first(self):
        self.red_main()
        other = self.pull(139, "auto/2026-12-03-lookup")
        self.run_on(other, self.jobs(OPENBSD_RUN))
        fix = self.pull(150, "auto/fix-ci-fb6bf27")
        # Main's own failure on its fix is the fix's to solve.
        self.run_on(fix, named(self.jobs(NETBSD_RUN),
                               "Build & Test / NetBSD 11.1"))
        ci = self.gather()
        self.assertEqual([t["pr"] for t in ci["pulls"]], [150, 139])
        self.assertEqual(ci["fix_prs"], [150])
        decision = ci_failures.decide(ci, IMPLEMENT, NOW)
        self.assertEqual((decision["action"], decision["pr"]),
                         ("fix-ci", 150))
        self.assertEqual(decision["failure"]["target"], "auto")
        self.assertIn("#150 fixes it", decision["ci_waiting"][0]["why"])

    def test_the_next_failing_one_shows_behind_the_first(self):
        # What a second agent, or a run past a capped pull request, takes.
        for number, branch in ((139, "auto/lookup"), (150, "auto/other")):
            self.run_on(self.pull(number, branch), self.jobs(OPENBSD_RUN))
        state = {"prs": [], "ci": self.gather(), "auto": [], "upstream": [],
                 "unchecked": [], "main_ci": None, "loop": "review"}
        self.assertEqual([(step["action"], step["pr"]) for step in
                          next_step.alternatives(state, NOW, 4)],
                         [("fix-ci", 139), ("fix-ci", 150), ("none", None)])

    def test_other_pull_requests(self):
        pull = self.pull(141, "feature", draft=True)
        run = self.run_on(pull, self.jobs(OPENBSD_RUN), created=45)
        decision = self.decide({"action": "none", "pr": None})
        self.assertEqual(decision["action"], "none")
        self.assertIn("a draft", decision["ci_waiting"][0]["why"])
        pull["draft"] = False
        decision = self.decide()
        self.assertEqual((decision["action"], decision["pr"]),
                         ("fix-ci", 141))
        failure = decision["failure"]
        self.assertEqual((failure["target"], failure["cause"],
                          failure["head_quiet_minutes"],
                          failure["ci_fixes_today"]),
                         ("pull-request", "pull-request", 45, 0))
        # Its author may still be pushing.
        run["created_at"] = at(10)
        decision = self.decide()
        self.assertEqual(decision["action"], "implement")
        self.assertIn("under 30 minutes", decision["ci_waiting"][0]["why"])
        run["created_at"] = at(45)
        comments = f"{BASE}/issues/141/comments"
        self.comment_fix(comments, minutes_ago=300)
        self.assertEqual(self.decide()["action"], "fix-ci")
        self.comment_fix(comments, minutes_ago=200)
        decision = self.decide()
        self.assertEqual(decision["action"], "implement")
        self.assertIn("left to the owner", decision["ci_waiting"][0]["why"])

    def test_a_merge_comes_before_a_pull_requests_fix(self):
        # A push to a pull request that conflicts runs no CI: its merge
        # comes before any pull request's fix-ci, and lists its own.
        pull = self.pull(139, "auto/2026-12-03-lookup")
        self.run_on(pull, self.jobs(OPENBSD_RUN))
        other = self.pull(141, "feature")
        self.run_on(other, self.jobs(OPENBSD_RUN), created=45)
        merge = {"action": "fix", "pr": 139, "merge": {"branch": "main"},
                 "reason": "the branch conflicts with main: merge "
                 "origin/main", "ci": {"state": "failure"}}
        decision = self.decide(merge)
        self.assertEqual((decision["action"], decision["pr"]), ("fix", 139))
        [also] = decision["also"]
        self.assertTrue(also.startswith("ci fails on #139"), also)
        self.assertEqual(decision["reason"], merge["reason"] + "; also: " +
                         also)
        self.assertEqual(decision["failure"]["pr"], 139)
        self.assertEqual(
            [(w["pr"], w["why"]) for w in decision["ci_waiting"]],
            [(139, "#139's merge comes first, and lists this failure"),
             (141, "#139's merge comes first")])
        # A rerun on its way does not hold the merge, and the answers it
        # owes come first.
        run = self.responses[f"{BASE}/actions/runs?head_sha="
                             f"{pull['head']['sha']}"]["workflow_runs"][0]
        run["updated_at"] = at(5)
        owed = {**merge, "reason": merge["reason"] + "; also: review round 1 "
                "is not answered", "also": ["review round 1 is not answered"]}
        decision = self.decide(owed)
        self.assertEqual((decision["action"], decision["reason"]),
                         ("fix", owed["reason"]))
        self.assertNotIn("failure", decision)
        # Main's fix still comes first: a merge would bring its failure in.
        self.red_main()
        self.assertEqual(self.decide(merge)["action"], "fix-ci")
        # A merge left to the owner holds its pull request's fix only.
        self.responses[MAIN_RUNS] = {"workflow_runs": []}
        run["updated_at"] = at(30)
        decision = self.decide({"action": "none", "pr": None,
                                "merges_left": [139]})
        self.assertEqual((decision["action"], decision["pr"]),
                         ("fix-ci", 141))
        self.assertEqual(decision["ci_waiting"][0]["why"],
                         "it needs a merge, which is left to the owner")

    def test_a_forks_pull_request_is_never_a_target(self):
        pull = self.pull(142, "feature", repository="someone/erukv")
        self.run_on(pull, self.jobs(OPENBSD_RUN))
        ci = self.gather()
        self.assertEqual(ci["pulls"], [])

    def test_an_auto_pull_requests_benchmark(self):
        pull = self.pull(139, "auto/2026-12-03-lookup")
        self.run_on(pull, conclusion="success")
        jobs = self.jobs(VERDICT_RUN)
        self.run_on(pull, jobs, path=BENCHMARK)
        # The verdict is next_step.py's.
        self.assertEqual(self.gather()["pulls"], [])
        # So it is with the verdict's check listed among the run's jobs: it
        # is no job a runner did not take.
        jobs.append({"id": 157264565144, "name": ci_failures.VERDICT_CHECK,
                     "conclusion": "failure", "steps": []})
        self.run_on(pull, jobs, path=BENCHMARK)
        self.assertEqual(self.gather()["pulls"], [])
        measure = next(j for j in jobs if j["name"].startswith("Measure"))
        measure.update(conclusion="failure", steps=[
            {"name": "Build base and head", "conclusion": "failure"}])
        self.run_on(pull, jobs, path=BENCHMARK)
        decision = self.decide()
        self.assertEqual((decision["action"], decision["pr"]),
                         ("fix-ci", 139))
        self.assertEqual(decision["failure"]["workflow"], "benchmark")
        self.assertEqual(decision["failure"]["target"], "auto")
        # Another pull request's benchmark is left to its author.
        other = self.pull(141, "feature")
        self.run_on(other, conclusion="success")
        self.run_on(other, jobs, path=BENCHMARK)
        self.assertEqual([t["pr"] for t in self.gather()["pulls"]], [139])

    def test_a_running_ci_waits(self):
        pull = self.pull(139, "auto/2026-12-03-lookup")
        self.run_on(pull, self.jobs(OPENBSD_RUN), created=120, updated=90)
        self.run_on(pull, status="in_progress", created=5, updated=1)
        decision = self.decide({"action": "none", "pr": 139})
        self.assertEqual(decision["action"], "none")
        self.assertIn("still going", decision["ci_waiting"][0]["why"])

    def test_a_coming_rerun_holds_the_fix(self):
        pull = self.pull(139, "auto/2026-12-03-lookup")
        self.run_on(pull, self.jobs(OPENBSD_RUN), updated=5)
        fix = {"action": "fix", "pr": 139, "reason": "CI fails",
               "ci": {"state": "failure"}}
        decision = self.decide(fix)
        self.assertEqual(decision["action"], "none")
        self.assertIn("#139: rerun.yml reruns it once", decision["reason"])
        # A fix for something else stands.
        stale = {**fix, "ci": {"state": "pending"}}
        self.assertEqual(self.decide(stale)["action"], "fix")

    def scan_pull(self, pull):
        scan = ci_failures.Scan(FakeRest(self.responses), REPOSITORY)
        target = ci_failures.scan_pull(scan, pull)
        self.assertEqual(scan.errors, [])
        return target

    def test_a_timeout_on_a_pull_request_is_a_failure(self):
        # Main's run 47101118072's jobs on an auto/ pull request: OpenBSD's
        # unit tests ran out of time, and the run ended "cancelled".
        pull = self.pull(139, "auto/2026-12-03-lookup")
        run = self.run_on(pull, self.jobs(TIMEOUT_RUN), conclusion="cancelled")
        target = self.scan_pull(pull)
        self.assertEqual((target["target"], target["run"], target["attempt"]),
                         ("auto", run["id"], 1))
        [failure] = target["failed"]
        self.assertEqual((failure["job"], failure["id"], failure["kind"],
                          failure["step"], failure["timed_out"]),
                         ("Build & Test / OpenBSD 8.0", TIMEOUT_JOB, "step",
                          "Run unit test suites", True))
        # rerun.yml reruns it first: a faster runner may finish in time.
        run["updated_at"] = at(5)
        decision = self.decide({"action": "none", "pr": 139})
        self.assertEqual(decision["action"], "none")
        self.assertIn("rerun.yml reruns it once",
                      decision["ci_waiting"][0]["why"])
        # Its rerun ran out of time too: fixed.
        run["run_attempt"] = 2
        self.set_jobs(run, self.jobs(TIMEOUT_RUN))
        decision = self.decide()
        self.assertEqual((decision["action"], decision["pr"],
                          decision["failure"]["attempt"]), ("fix-ci", 139, 2))
        self.assertTrue(decision["failure"]["failed"][0]["timed_out"])

    def test_an_owner_cancel_on_a_pull_request_says_nothing(self):
        # Run 46904443945's jobs on an auto/ pull request: the owner
        # cancelled OpenBSD's job while it ran its unit tests.
        pull = self.pull(139, "auto/2026-12-03-lookup")
        self.run_on(pull, self.jobs(OWNER_CANCEL_RUN), conclusion="cancelled")
        self.assertIsNone(self.scan_pull(pull))
        self.assertEqual(self.gather()["pulls"], [])
        # Its job ran out of time instead: a failure.
        notes = f"{BASE}/check-runs/{OWNER_CANCEL_JOB}/annotations"
        self.responses[notes] = self.responses[
            f"{BASE}/check-runs/{TIMEOUT_JOB}/annotations"]
        [failure] = self.scan_pull(pull)["failed"]
        self.assertEqual((failure["id"], failure["timed_out"]),
                         (OWNER_CANCEL_JOB, True))

    def test_a_scan_error_never_stops_the_step(self):
        pull = self.pull(139, "auto/2026-12-03-lookup")
        runs = f"{BASE}/actions/runs?head_sha={pull['head']['sha']}"
        self.responses[runs] = RestError("HTTP 502")
        del self.responses[RECENT_RUNS]
        decision = self.decide()
        self.assertEqual(decision["action"], "implement")
        self.assertEqual(len(decision["ci_errors"]), 2)
        self.assertIn("could not read 2 thing(s)", decision["reason"])
        self.assertIs(ci_failures.decide(None, IMPLEMENT, NOW), IMPLEMENT)


class FlakeTest(CiCase):
    def test_recorded_flakes(self):
        ci = self.gather()
        # The owner's cancel and the jobs no runner took are not flakes; one
        # run's two NetBSD jobs are one flake.
        self.assertEqual(
            [(f["platform"], f["step"], f["count"], f["on_main"],
              f["branches"], f["jobs"]) for f in ci["flakes"]],
            [("OpenBSD 8.0", "Run integration test suites", 2, False,
              ["lookup-inline", "mimalloc-page-meta"],
              ["Build & Test / OpenBSD 8.0", "Release / OpenBSD 8.0"]),
             ("NetBSD 11.1", "Install CMake and the compiler", 1, True,
              ["main"], ["Build & Test / NetBSD 11.1",
                         "Release / NetBSD 11.1"])])
        decision = ci_failures.decide(ci, IMPLEMENT, NOW)
        self.assertEqual((decision["action"], decision["fix_branch"]),
                         ("fix-flake", "auto/fix-flake-b795c10"))
        self.assertEqual(decision["flake"]["head"], FLAKE_HEAD)
        self.assertEqual(decision["flake"]["latest"], "2026-12-03T11:53:22Z")
        none = {"action": "none", "pr": 123, "reason": "CI is running"}
        self.assertEqual(ci_failures.decide(ci, none, NOW)["action"],
                         "fix-flake")
        review = {"action": "review", "pr": 123, "reason": "round 1"}
        self.assertEqual(ci_failures.decide(ci, review, NOW), review)

    def test_a_timeout_that_passed_on_a_rerun_is_a_flake(self):
        run = {**self.recorded(TIMEOUT_RUN), "conclusion": "success",
               "run_attempt": 2}
        self.responses[RECENT_RUNS]["workflow_runs"].append(run)
        # The owner's cancel of the same job and step is not one.
        [flake] = [f for f in self.gather()["flakes"]
                   if f["step"] == "Run unit test suites"]
        self.assertEqual((flake["platform"], flake["count"], flake["on_main"],
                          flake["jobs"]),
                         ("OpenBSD 8.0", 1, True,
                          ["Build & Test / OpenBSD 8.0"]))
        self.assertEqual(flake["seen"][0]["run"], TIMEOUT_RUN)

    def test_a_newer_fix_flake_pull_request_answers_it(self):
        fix = {"number": 152, "state": "closed", "merged_at": at(60),
               "head": {"ref": "auto/fix-flake-0123abc"}}
        self.responses[RECENT_PULLS] = [{**fix, "created_at":
                                         "2026-12-03T00:00:00Z"}]
        self.assertEqual(self.decide()["fix_branch"],
                         "auto/fix-flake-b795c10")
        self.responses[RECENT_PULLS] = [{**fix, "created_at":
                                         "2026-12-03T12:00:00Z"}]
        self.assertEqual(self.decide()["action"], "implement")

    def test_an_answered_flake_is_skipped(self):
        comments = f"{BASE}/commits/{FLAKE_HEAD}/comments"
        self.comment_fix(comments, minutes_ago=60)
        decision = self.decide()
        self.assertEqual(decision["fix_branch"], "auto/fix-flake-fb6bf27")
        self.assertEqual(decision["flake"]["platform"], "NetBSD 11.1")

    def test_one_fix_flake_pull_request_at_a_time(self):
        self.pull(152, "auto/fix-flake-b795c10")
        decision = self.decide()
        self.assertEqual(decision["action"], "implement")

    def test_flakes_expire(self):
        later = NOW + datetime.timedelta(days=8)
        self.responses[f"{BASE}/actions/workflows/ci.yml/runs"
                       "?status=success&created=%3E%3D2026-12-04"] = (
            self.responses[RECENT_RUNS])
        self.responses[MAIN_RUNS]["workflow_runs"][0].update(
            status="completed", conclusion="success")
        decision = self.decide(now=later)
        self.assertEqual(decision["action"], "implement")


class NextStepTest(CiCase):
    """next_step.py with the CI scan, on pull request #123's responses."""

    def setUp(self):
        super().setUp()
        self.responses.update(testdata("pr123.json"))
        pull = self.responses[f"{BASE}/pulls/123"]
        pull.update(mergeable_state="clean", mergeable=True)
        self.responses[OPEN_PULLS] = [pull]
        self.responses[f"{BASE}/issues/123/events"] = []
        self.responses[f"{BASE}/pulls/123/commits"] = [
            {"sha": PR123_HEAD, "parents": [{"sha": "0" * 40}]}]
        for run in self.runs(PR123_HEAD):
            run["head_branch"] = pull["head"]["ref"]

    def runs(self, head):
        return self.responses[f"{BASE}/actions/runs?head_sha={head}"][
            "workflow_runs"]

    def clone(self, number, ref, head):
        """Pull request #123's responses as another pull request's."""
        text = json.dumps({key: value for key, value in self.responses.items()
                           if "/123" in key or PR123_HEAD in key})
        text = text.replace(PR123_HEAD, head).replace(
            "/pulls/123", f"/pulls/{number}").replace(
            "/issues/123", f"/issues/{number}")
        copied = json.loads(text)
        pull = copied[f"{BASE}/pulls/{number}"]
        pull.update(number=number)
        pull["head"]["ref"] = ref
        self.responses.update(copied)
        for run in self.runs(head):
            run.update(id=run["id"] + number, head_branch=ref)
        self.responses[OPEN_PULLS].append(pull)
        return pull

    def next_step(self):
        with mock.patch.object(ci_failures, "utc_now", return_value=NOW):
            state = next_step.gather(FakeRest(self.responses), REPOSITORY)
        return next_step.decide(state, NOW)

    def test_the_step_stands_before_a_flake(self):
        decision = self.next_step()
        self.assertEqual((decision["action"], decision["pr"]), ("fix", 123))
        self.assertNotIn("ci_errors", decision)
        self.responses[OPEN_PULLS] = []
        decision = self.next_step()
        self.assertEqual(decision["action"], "fix-flake")
        self.assertEqual(decision["step"]["action"], "implement")

    def test_red_main_comes_first(self):
        self.red_main()
        decision = self.next_step()
        self.assertEqual((decision["action"], decision["pr"]),
                         ("fix-ci", None))
        self.assertEqual(decision["step"]["pr"], 123)
        self.responses[OPEN_PULLS] = []
        self.red_main(minutes_ago=5)
        decision = self.next_step()
        self.assertEqual(decision["action"], "none")
        self.assertEqual(decision["step"]["action"], "implement")

    def test_a_fix_pull_request_is_not_the_one_auto_pull_request(self):
        head = "c" * 40
        self.clone(150, "auto/fix-ci-fb6bf27", head)
        decision = self.next_step()
        self.assertEqual((decision["action"], decision["pr"]), ("fix", 150))
        self.assertNotIn("others", decision)
        # With nothing to do on the fix, the other auto/ pull request is
        # handled.
        ci = next(r for r in self.runs(head) if r["path"] == CI)
        ci.update(status="in_progress", conclusion=None,
                  run_started_at=at(60))
        self.responses[f"{BASE}/git/commits/{head}"]["committer"][
            "date"] = at(60)
        # The recorded owner's reply, as the review agent's.
        reply = self.responses[f"{BASE}/pulls/150/comments"][-1]
        reply["body"] = "🔍 **Review agent** · " + reply["body"]
        decision = self.next_step()
        self.assertEqual((decision["action"], decision["pr"]), ("fix", 123))
        self.assertNotIn("others", decision)
        self.assertIn("still going", decision["ci_waiting"][0]["why"])
        # Two of the others are still too many.
        self.clone(160, "auto/2026-12-03-other", "d" * 40)
        decision = self.next_step()
        self.assertEqual(decision["others"], [160])

    def test_a_labeled_pull_request_from_this_repository_is_driven(self):
        pull = self.clone(170, "lookup-cache", "e" * 40)
        # Unlabeled, the owner's pull request is not the automation's.
        decision = self.next_step()
        self.assertEqual((decision["action"], decision["pr"]), ("fix", 123))
        pull["labels"] = [{"name": ci_failures.OPT_IN_LABEL}]
        decision = self.next_step()
        self.assertEqual(
            {key: decision[key] for key in ("action", "pr", "branch",
                                            "opted_in", "max_rounds")},
            {"action": "fix", "pr": 170, "branch": "lookup-cache",
             "opted_in": True, "max_rounds": 3})
        # It is not an auto/ pull request: #123 is still the only one.
        self.assertNotIn("others", decision)
        # A fork's, labeled or not, never is.
        pull["head"]["repo"] = {"full_name": "someone/erukv"}
        self.assertEqual(self.next_step()["pr"], 123)

    def test_a_merge_comes_before_the_other_pull_requests_steps(self):
        pull = self.clone(170, "lookup-cache", "e" * 40)
        pull["labels"] = [{"name": ci_failures.OPT_IN_LABEL}]
        self.assertEqual(self.next_step()["pr"], 170)
        # #123 comes after #170, but its merge comes before #170's fix.
        self.responses[f"{BASE}/pulls/123"].update(mergeable_state="dirty",
                                                   mergeable=False)
        decision = self.next_step()
        self.assertEqual((decision["action"], decision["pr"],
                          decision["merge"]), ("fix", 123, {"branch": "main"}))
        self.assertNotIn("merges_waiting", decision)
        # With both to merge, the order holds, and the other one waits.
        pull.update(mergeable_state="dirty", mergeable=False)
        decision = self.next_step()
        self.assertEqual((decision["action"], decision["pr"],
                          decision["merges_waiting"]), ("fix", 170, [123]))

    def test_with_no_auto_pull_request_a_waiting_one_lets_work_start(self):
        self.no_flakes()
        head = "e" * 40
        pull = self.clone(170, "lookup-cache", head)
        pull["labels"] = [{"name": ci_failures.OPT_IN_LABEL}]
        self.responses[OPEN_PULLS] = [pull]
        next(r for r in self.runs(head) if r["path"] == CI).update(
            status="in_progress", conclusion=None, run_started_at=at(60))
        self.responses[f"{BASE}/git/commits/{head}"]["committer"][
            "date"] = at(60)
        reply = self.responses[f"{BASE}/pulls/170/comments"][-1]
        reply["body"] = "🔍 **Review agent** · " + reply["body"]
        self.responses[MAIN_RUNS] = {"workflow_runs": []}
        decision = self.next_step()
        self.assertEqual((decision["action"], decision["pr"]),
                         ("implement", None))
        self.assertEqual(decision["prs_waiting"],
                         [{"pr": 170, "reason": "CI is pending on the head"}])

    def test_a_failing_scan_never_stops_the_step(self):
        with mock.patch.object(ci_failures, "gather",
                               side_effect=TypeError("boom")):
            decision = self.next_step()
        self.assertEqual((decision["action"], decision["pr"]), ("fix", 123))
        self.assertEqual(decision["ci_errors"], ["TypeError: boom"])


if __name__ == "__main__":
    unittest.main()

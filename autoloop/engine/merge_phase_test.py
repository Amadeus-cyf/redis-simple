#!/usr/bin/env python3
"""Tests of merge_phase.py: what the automation may merge without the owner,
and main's CI after it."""

import base64
import contextlib
import datetime
import io
import os
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import designs
import merge_phase
from designs_test import document

NOW = datetime.datetime(2027, 1, 2, 6, tzinfo=datetime.timezone.utc)
HOME = merge_phase.REPOSITORY
BASE = f"repos/{HOME}"
HEAD, MAIN = "a" * 40, "c" * 40
BRANCH = "auto/phase-pub-sub-2-42"
WAITS = merge_phase.review_step.WAITS_FOR_MERGE
WORKFLOWS = Path(designs.ROOT, ".github/workflows")


def pull(branch=BRANCH, number=301, repository=HOME):
    return {"number": number, "head": {
        "ref": branch, "sha": HEAD, "repo": {"full_name": repository}}}


def check(conclusion, name="Quality / Ubuntu", number=1):
    return {"id": number, "name": name, "conclusion": conclusion}


def job(conclusion, name, step=None):
    """The job of check 9. One that no runner took has no steps."""
    return {**check(conclusion, name, 9), "steps": [
        {"name": step, "conclusion": conclusion}] if step else []}


def reviewed():
    """pr_state() of a phase whose LGTM is on its head and that owes
    nothing."""
    return {"number": 301, "draft": False, "head": HEAD,
            "head_time": at(1), "mergeable_state": "clean", "base": "main",
            "conflict": False, "base_merged": None, "retargeted": None,
            "merge_left": None, "proving": False, "judge_changed": False,
            "design": False, "changed": 400, "targets": "", "flags": None,
            "ci": {"state": "success"}, "benchmark": {"status": "pass"},
            "commits": [], "open_threads": 0, "left": 0,
            "lgtm_comment": True, "posts": [(at(2), "review")],
            "reviews": [{"kind": "lgtm", "head": HEAD[:7], "time": at(2)}]}


def at(hour):
    return f"2027-01-02T0{hour}:00:00Z"


class Rest:
    def __init__(self, **answers):
        self.pulls = answers.get("pulls", [pull()])
        self.files = answers.get("files", ["server/a.cpp",
                                           "docs/designs/pub-sub.md"])
        self.checks = answers.get("checks", [
            check("success"), check("skipped", "Improve proofs")])
        self.runs = answers.get("runs", [])
        self.pushed = answers.get("pushed", "2027-01-02T05:30:00Z")
        # The design on main and at the phase's head.
        self.texts = {"main": document("built", "planned", "planned"),
                      HEAD: document("built", "built", "planned"),
                      **answers.get("texts", {})}
        # What repeat() reads of main's run.
        self.jobs = answers.get("jobs", [])
        self.notes = answers.get("notes", [])
        self.statuses = answers.get("statuses", [])
        # What replaced() reads of an older benchmark run.
        self.runs_on_head = answers.get("runs_on_head", [])
        self.old_jobs = answers.get("old_jobs", [])
        self.old_notes = answers.get("old_notes", [])

    def get_all(self, path, key=None):
        if path == f"{BASE}/pulls?state=open&base=main":
            return self.pulls
        if path == f"{BASE}/pulls/301/files":
            return [file if isinstance(file, dict) else {"filename": file}
                    for file in self.files]
        if path in (f"{BASE}/actions/runs/5/attempts/{attempt}/jobs"
                    for attempt in (1, 2)):
            return self.jobs
        if path == f"{BASE}/check-runs/7/annotations":
            return self.notes
        if (path, key) == (f"{BASE}/actions/runs?head_sha={HEAD}",
                           "workflow_runs"):
            return self.runs_on_head
        if (path, key) == (f"{BASE}/actions/runs/40/jobs", "jobs"):
            return self.old_jobs
        if path == f"{BASE}/check-runs/9/annotations":
            return self.old_notes
        assert (path, key) == (f"{BASE}/commits/{HEAD}/check-runs",
                               "check_runs"), path
        return self.checks

    def get(self, path):
        if path == f"{BASE}/commits/main":
            return {"sha": MAIN, "commit": {"committer": {
                "date": self.pushed}}}
        if path == f"{BASE}/git/ref/heads/main":
            return {"object": {"sha": MAIN}}
        if path == f"{BASE}/commits/{HEAD}/status":
            return {"statuses": self.statuses}
        name = f"{BASE}/contents/docs/designs/pub-sub.md?ref="
        if path.startswith(name):
            # GitHub wraps the encoded file in lines, as encodebytes does.
            return {"content": base64.encodebytes(self.texts[
                path[len(name):]].encode()).decode()}
        assert path.startswith(f"{BASE}/actions/workflows/ci.yml/runs?"
                               f"head_sha={MAIN}"), path
        return {"workflow_runs": self.runs}


def dispatched(**changes):
    """A failed run of main's CI that merge_phase.py started."""
    return {"id": 5, "event": "workflow_dispatch", "conclusion": "failure",
            "status": "completed", "head_branch": "main", "head_sha": MAIN,
            "path": merge_phase.ci_failures.CI_WORKFLOW, "run_attempt": 1,
            "head_repository": {"full_name": HOME}, **changes}


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.state = reviewed()
        self.approved = {"pub-sub": designs.parse(document(
            "built", "planned", "planned"))}
        for module, name, answer in (
                (merge_phase.review_step, "pr_state",
                 lambda *_: self.state),
                (merge_phase.designs, "load", lambda: self.approved)):
            change = unittest.mock.patch.object(module, name,
                                                side_effect=answer)
            change.start()
            self.addCleanup(change.stop)

    def why(self, branch=BRANCH, **answers):
        with contextlib.redirect_stdout(io.StringIO()):
            return merge_phase.left_to_the_owner(
                Rest(**answers), pull(branch), self.approved, NOW)

    def test_a_phase_that_only_waits_for_its_merge(self):
        self.assertIsNone(self.why())

    def test_what_stays_the_owners(self):
        no_phase = "it is no phase of an approved design"
        for branch in ("feature", "auto/2027-01-02-implement-7",
                       "auto/design-2027-01-02-7", "auto/phase-other-1-7",
                       "auto/phase-pub-sub-9-7"):
            self.assertEqual(self.why(branch), no_phase)
        self.assertEqual(self.why(files=["docs/designs/pub-sub.md"]),
                         "a correction of the design is the owner's to "
                         "approve")
        self.approved["pub-sub"]["problems"] = ["odd"]
        self.assertEqual(self.why(), no_phase)

    def test_what_is_not_done_yet(self):
        for change, said in (({"draft": True}, "it is a draft"),
                             ({"head": "b" * 40}, "it has a new commit"),
                             ({"mergeable_state": "behind"},
                              "GitHub calls it behind")):
            before = dict(self.state)
            self.state.update(change)
            self.assertEqual(self.why(), said)
            self.state = before
        for conclusion in ("failure", "cancelled", None):
            self.assertEqual(self.why(checks=[
                check("success"), check(conclusion, "Fuzz")]),
                "not passed: Fuzz")
        self.assertEqual(self.why(checks=[]), "not passed: no check ran")
        # Any other word of the review loop.
        self.state["ci"] = {"state": "pending", "started": at(5)}
        self.assertEqual(self.why(), "CI is pending on the head")

    def replace(self, **run):
        """A run that said "regression", as #298's first, and what GitHub
        answers about it once a later full run passed."""
        self.state.update(mergeable_state="unstable",
                          benchmark={"status": "pass", "run": 50})
        return {"runs_on_head": [{
            "id": 40, "status": "completed",
            "path": merge_phase.review_step.BENCHMARK_WORKFLOW, **run}],
                "old_jobs": [job("failure", "Report",
                                 merge_phase.ci_failures.VERDICT_STEP)]}

    def test_a_replaced_benchmarks_report_holds_nothing(self):
        old = self.replace()
        red = "not passed: Report"
        for answers, said in (
                ({}, None),
                ({"statuses": [{"context": "x", "state": "success"}]}, None),
                ({"statuses": [{"context": "x", "state": "failure"},
                               {"context": "y", "state": "pending"}]},
                 "not passed: x, y"),
                # The verdict that counts is its own, or an older run's.
                (self.replace(id=50), red), (self.replace(id=60), red),
                # Another workflow's job, or another app's check, may have
                # that name.
                (self.replace(path=".github/workflows/ci.yml"), red),
                ({"checks": [check("failure", "Report", 8)]}, red),
                # It is being run again.
                (self.replace(status="in_progress"), red),
                ({"checks": [check("failure", "Report", 9),
                             check("failure", "Fuzz")]},
                 "not passed: Fuzz")):
            self.assertEqual(self.why(**{
                "checks": [check("success"), check("failure", "Report", 9)],
                **old, **answers}), said, answers)
        old["checks"] = [check("success"), check("failure", "Report", 9)]
        # A Linux-only pass is no full one, and lets no phase go on.
        for status in ("pass-partial", "none", "not-needed"):
            with unittest.mock.patch.object(
                    merge_phase.review_step, "decide_pr",
                    return_value=("none", WAITS, {})):
                self.state["benchmark"] = {"status": status, "run": 50}
                self.assertEqual(self.why(**old), red)
        # Unstable for no reason that is seen here.
        self.state["benchmark"] = {"status": "pass", "run": 50}
        self.assertEqual(self.why(), "GitHub calls it unstable")
        self.state["mergeable_state"] = "dirty"
        self.assertIsNotNone(self.why(**old))

    def test_which_jobs_of_a_replaced_benchmark_hold_a_phase(self):
        name = "Measure (macOS arm64, memory)"
        held = f"not passed: {name}"
        late = [{"message": "The job has exceeded the maximum execution time "
                 "of 1h30m0s"}]
        for old, notes, said in (
                # No runner took it, or its run was cancelled.
                (job("failure", name), [], None),
                (job("cancelled", name), [], None),
                (job("cancelled", name, "Measure"), [], None),
                # The server may have crashed or hung.
                (job("failure", name, "Measure"), [], held),
                (job("cancelled", name, "Measure"), late, held),
                # The Report runs no server.
                (job("cancelled", "Report"), [], None),
                (job("failure", "Report", "Judge the runs"), [], None),
                # No job, and a later run's may be listed with this one's.
                (job("failure", "Benchmark verdict"), [],
                 "not passed: Benchmark verdict")):
            self.assertEqual(self.why(**{
                **self.replace(), "old_jobs": [old], "old_notes": notes,
                "checks": [check("success"), check(
                    old["conclusion"], old["name"], 9)]}), said, old)

    def test_the_log_names_the_replaced_run(self):
        calls, said = self.run_it(**self.replace(), checks=[
            check("success"), check("failure", "Report", 9)])
        self.assertIn(f"{BASE}/pulls/301/merge", calls[0])
        self.assertIn("#301: benchmark run 40's red checks do not count: run "
                      "50 passed later on the same commit\n", said)
        self.assertNotIn("do not count", self.run_it()[1])

    def test_a_phase_that_changes_what_judges_it(self):
        phase = ["server/a.cpp", "docs/designs/pub-sub.md", "CLAUDE.md"]
        for names, said in (
                ([".github/workflows/ci.yml"], ".github/workflows/ci.yml"),
                (["scripts/only_docs_changed.sh"],
                 "scripts/only_docs_changed.sh"),
                (["CMakePresets.json", ".clang-tidy"],
                 ".clang-tidy, CMakePresets.json"),
                (["autoloop/x.py", "scripts/measure/x.py"],
                 "autoloop/, scripts/measure/"),
                # What every agent loads, hooks and servers among it.
                ([".claude/settings.json"], ".claude/settings.json"),
                ([".claude/skills/pre-pr-check/SKILL.md"],
                 ".claude/skills/pre-pr-check/SKILL.md"),
                (["server/.claude/skills/x/SKILL.md", ".agents/skills"],
                 ".agents/skills, server/.claude/skills/x/SKILL.md"),
                # A link in the folder's place.
                (["server/.claude"], "server/.claude"),
                ([".mcp.json", ".claude.json"], ".claude.json, .mcp.json"),
                # Moved out of the folder it is judged from.
                ([{"filename": "server/x.py",
                   "previous_filename": "autoloop/engine/designs.py"}],
                 "autoloop/"),
                ([{"filename": "server/x.yml",
                   "previous_filename": ".github/workflows/ci.yml"}],
                 ".github/workflows/ci.yml")):
            self.assertEqual(self.why(files=phase + names),
                             f"it changes {said}")
        # What a command needs: its tests and its cases against Redis.
        self.assertIsNone(self.why(files=phase + [
            "CMakeLists.txt", "integration/commands/a.cpp",
            "docs/x.claude/a.md", "server/a.mcp.json",
            "scripts/compare_with_redis.py",
            "scripts/compare_side_effects.py", "scripts/README.md"]))
        for name in merge_phase.project.CI_GATE + merge_phase.project.CI_CASES:
            self.assertTrue(Path(designs.ROOT, name).exists(), name)

    def test_mains_code_checks_what_the_owner_approved(self):
        # CI's own step is in a file the phase could have changed.
        built = document("built", "built", "planned")
        path = "docs/designs/pub-sub.md"
        for text, said in (
                (built.replace("Phase 3: Part 3", "Phase 3: Less"),
                 f"{path}: it changes phase 3's `Title`"),
                (built.replace("## Performance\n\nText.",
                               "## Performance\n\nHalf as fast."),
                 f"{path}: it changes `## Performance`, which holds the "
                 "targets"),
                (document("built", "planned", "planned"),
                 f"{path}: phase 2's `Status` is not `built`")):
            self.assertEqual(self.why(texts={HEAD: text}), said)
        self.assertEqual(self.why(files=["server/a.cpp", path,
                                         "docs/designs/other.md"]),
                         "docs/designs/other.md: another design's document")
        # Main's design is read as it is now: the owner corrected it.
        self.assertIn("phase 3's `Title`", self.why(texts={
            "main": document("built", "planned", "planned").replace(
                "Phase 3: Part 3", "Phase 3: More")}))

    def test_the_owners_comment_holds_a_phase(self):
        lgtm = (at(3), "review")
        self.state["reviews"][-1]["time"] = at(3)
        spoke = "the owner commented, and no LGTM came after the answer"
        waits = "the owner commented after the last answer"
        for posts, said in (
                ([lgtm], None),
                # "Hold this", unanswered, and then answered without a commit.
                ([lgtm, (at(4), "owner")], waits),
                ([lgtm, (at(4), "owner"), (at(5), "implementation")], spoke),
                # It came while the review ran, which did not see it.
                ([(at(2), "owner"), lgtm], waits),
                ([(at(2), "owner"), lgtm, (at(4), "implementation")], spoke),
                # The review saw the comment and its answer.
                ([(at(1), "owner"), (at(2), "implementation"), lgtm], None),
                # So does one of a later commit: the old one's is history.
                ([(at(0), "review"), (at(1), "owner"),
                  (at(2), "implementation"), lgtm,
                  (at(4), "implementation")], None)):
            self.state["posts"] = posts
            self.assertEqual(self.why(), said, posts)

    def test_a_point_left_for_the_owner_holds_a_phase(self):
        self.state["left"] = 1
        self.assertEqual(self.why(),
                         "the reviewer left a point for the owner")

        def reply(number, root, text, hour=2, login="claude[bot]"):
            return {"id": number, "in_reply_to_id": root, "body": text,
                    "user": {"login": login}, "created_at": at(hour),
                    "author_association": "NONE"}
        tag, left = "🔍 **Review agent** · ", "left for the owner"
        count = merge_phase.review_step.left_for_owner
        point = reply(1, None, f"{tag}**should-fix**\n\nSlow.", 1)
        for replies, wanted in (
                ([], 0), ([reply(2, 1, tag + left)], 1),
                ([reply(2, 1, tag + left),
                  reply(3, 1, f"{tag}verified in abc1234", 3)], 0),
                # The fix agent's word, and a stranger's, leave nothing.
                ([reply(2, 1, f"🛠️ **Implementation agent** · {left}")], 0),
                ([reply(2, 1, tag + left, login="x")], 0)):
            self.assertEqual(count([], [point, *replies]), wanted, replies)

        def review(status, hour):
            return {"id": hour, "user": {"login": "claude[bot]"},
                    "submitted_at": at(hour), "body":
                    f"{tag}round 2 of 5 · head abc1234\n\n"
                    f"**Round 1, checked**\n\n- 1.3: {status}\n"}
        self.assertEqual(count([review(left, 2)], []), 1)
        self.assertEqual(count([review("still open: why", 1),
                                review("verified in abc1234", 3),
                                review(left, 2)], []), 0)

    def run_it(self, off="", **answers):
        calls = []
        rest = Rest(**answers)
        with unittest.mock.patch.object(merge_phase, "Rest",
                                        return_value=rest), \
                unittest.mock.patch.object(
                    merge_phase.subprocess, "run",
                    side_effect=lambda call, check: calls.append(call)), \
                unittest.mock.patch.dict(os.environ, {
                    "AUTO_MERGE_PHASES": off}), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(merge_phase.main(NOW), 0)
        return calls, said.getvalue()

    def test_a_merge_that_github_refuses_does_not_hold_mains_ci(self):
        calls = []

        def run(call, check):
            calls.append(call)
            if "PUT" in call:
                raise subprocess.CalledProcessError(1, call)
        with unittest.mock.patch.object(merge_phase, "Rest",
                                        return_value=Rest()), \
                unittest.mock.patch.object(merge_phase.subprocess, "run",
                                           side_effect=run), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(merge_phase.main(NOW), 0)
        # Main's newest commit had no run, whatever became of the merge.
        self.assertEqual(calls[1:], [["gh", "workflow", "run", "ci.yml",
                                      "--ref", "main"]])
        self.assertIn("::warning::GitHub did not merge #301", said.getvalue())
        self.assertNotIn("Merged a phase", said.getvalue())

    def test_it_merges_the_commit_it_read_and_starts_mains_ci(self):
        # The push of this token starts nothing. Main's last commit has its
        # run, and the merge makes a new one.
        done = {"id": 5, "event": "push", "conclusion": "success"}
        calls, said = self.run_it(runs=[done], pulls=[
            pull("feature", 300), pull()])
        self.assertEqual(calls, [
            ["gh", "api", "-X", "PUT", f"{BASE}/pulls/301/merge", "-f",
             "merge_method=squash", "-f", f"sha={HEAD}", "--silent"],
            ["gh", "workflow", "run", "ci.yml", "--ref", "main"]])
        self.assertIn("#301 at aaaaaaa", said)

    def test_what_keeps_it_from_merging(self):
        done = {"id": 5, "event": "push", "conclusion": "success"}
        for answers in ({"off": "off"}, {"pulls": []},
                        {"pulls": [pull(repository="x/y")]},
                        {"checks": [check("failure")]}):
            self.assertEqual(self.run_it(runs=[done], **answers)[0], [])
        # One that GitHub cannot say all of waits for the next run.
        merge_phase.review_step.pr_state.side_effect = (
            merge_phase.RestError("502"))
        calls, said = self.run_it(runs=[done])
        self.assertEqual(calls, [])
        self.assertIn("#301: error: reading it: 502", said)

    def test_mains_newest_commit_always_gets_its_ci(self):
        def run(**changes):
            return dispatched(**{"created_at": "2027", **changes})
        start = ["gh", "workflow", "run", "ci.yml", "--ref", "main"]
        for answers, wanted in (
                # The run that was to start it was lost.
                ({}, [start]),
                # GitHub is about to start a push's own.
                ({"pushed": "2027-01-02T05:57:00Z"}, []),
                # A fork's branch may be called main.
                ({"runs": [run(event="pull_request")]}, [start]),
                ({"runs": [run(conclusion=None)]}, []),
                ({"runs": [run(conclusion="success")]}, []),
                # Only a push's failed run gets to rerun.yml by itself.
                ({"runs": [run(event="push")]}, []),
                ({"runs": [run(id=4), run(created_at="2028")]},
                 [[merge_phase.RERUN, "5"]]),
                ({"runs": [run(created_at="2028", conclusion=None),
                           run(id=4)]}, [])):
            self.assertEqual(self.run_it(pulls=[], **answers)[0], wanted,
                             answers)
        self.assertTrue(os.access(merge_phase.RERUN, os.X_OK))

    def test_mains_ci_gets_the_rerun_that_a_push_s_gets(self):
        script = [merge_phase.RERUN, "5"]
        again = ["gh", "api", "-X", "POST",
                 f"{BASE}/actions/runs/5/rerun-failed-jobs", "--silent"]
        late = [{"message": "The job has exceeded the maximum execution time "
                 "of 1h30m0s"}]

        def job(conclusion, step):
            return {"id": 7, "name": "Debug / Ubuntu", "conclusion":
                    conclusion, "steps": [{"name": step, "conclusion":
                                           conclusion}]}
        flaky = [job("failure", "Run unit tests")]
        sure = [job("failure", sorted(
            merge_phase.ci_failures.DETERMINISTIC_STEPS)[0])]
        slow = [job("cancelled", "Run unit tests")]
        for run, answers, wanted in (
                ({}, {"jobs": flaky}, [script, again]),
                ({}, {"jobs": sure}, [script]),
                # It ran twice: now it is the fix agent's.
                ({"run_attempt": 2}, {"jobs": flaky}, [script]),
                ({"conclusion": "timed_out"}, {"jobs": flaky}, [again]),
                # A job out of time ends its run so, and so does the owner.
                ({"conclusion": "cancelled"}, {"jobs": slow, "notes": late},
                 [again]),
                ({"conclusion": "cancelled"}, {"jobs": slow}, [])):
            self.assertEqual(self.run_it(pulls=[], runs=[
                dispatched(**run)], **answers)[0], wanted, (run, answers))

    def test_record_runs_it_without_an_agent(self):
        text = (WORKFLOWS / "automation.yml").read_text()
        name = ("- name: Merge a phase that the owner approved with its "
                "design\n")
        record = text.split("\n  record:\n")[1]
        step = record.split(name)[1].split("\n      - ")[0]
        for part in ("inputs.loop == 'review'", "inputs.mode == 'live'",
                     "github.ref == 'refs/heads/main'",
                     "continue-on-error: true",
                     "AUTO_MERGE_PHASES: ${{ vars.AUTO_MERGE_PHASES }}",
                     "GH_TOKEN: ${{ github.token }}"):
            self.assertIn(part, step)
        self.assertLess(record.index("- name: Append to the run log"),
                        record.index(name))
        # The self-improvement may not widen it.
        self.assertIn("autoloop/engine/merge_phase.py",
                      merge_phase.coordinator.improve_step.FORBIDDEN)


if __name__ == "__main__":
    unittest.main()

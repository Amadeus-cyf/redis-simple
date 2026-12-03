#!/usr/bin/env python3
"""Tests of next_step.py's decisions, on GitHub responses recorded from
pull request #123 (testdata/pr123.json) and the verdict artifacts of two
benchmark runs, changed where a case needs it. No test reaches the network.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import copy
import datetime
import io
import json
import os
import sys
import unittest
import zipfile

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import next_step  # noqa: E402
from gh_rest import RestError  # noqa: E402

REPOSITORY = "Amadeus-cyf/redis-simple"
BASE = f"repos/{REPOSITORY}"
HEAD = "5505e7a95b77bf3657d794910ce6a542378b62e9"
BENCHMARK_RUN = 46666557301
VERDICT_ARTIFACT = 99
NOW = datetime.datetime(2026, 12, 2, tzinfo=datetime.timezone.utc)


def testdata(name):
    with open(os.path.join(DIRECTORY, "testdata", name), "rb") as file:
        return file.read()


def verdict_zip(**files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name.replace("_", "."), data)
    return buffer.getvalue()


class FakeRest:
    """Serves recorded responses by path; get_all ignores pagination."""

    def __init__(self, responses, downloads=None):
        self.responses = responses
        self.downloads = downloads or {}

    def get(self, path):
        if path not in self.responses:
            raise RestError(f"no fixture for {path}")
        return copy.deepcopy(self.responses[path])

    def get_all(self, path, key=None):
        data = self.get(path)
        return data[key] if key else data

    def download(self, path):
        if path not in self.downloads:
            raise RestError(f"no download for {path}")
        return self.downloads[path]


class NextStepTest(unittest.TestCase):
    def setUp(self):
        self.responses = json.loads(testdata("pr123.json"))
        pull = self.responses[f"{BASE}/pulls/123"]
        pull["mergeable_state"] = "clean"
        self.responses[f"{BASE}/pulls?state=open"] = [pull]
        self.responses[f"{BASE}/actions/runs/{BENCHMARK_RUN}/artifacts"] = {
            "artifacts": [{"id": VERDICT_ARTIFACT, "name": "verdict",
                           "expired": False}]}
        self.verdict = json.loads(testdata("verdict-pass-partial.json"))
        self.verdict["status"] = "pass"
        # The recorded pull request ends with an untagged reply, which
        # counts as the owner's (test_recorded_pull_request); the other
        # cases start from it tagged as the review agent's.
        self.untagged = self.responses[f"{BASE}/pulls/123/comments"][-1]
        self.untagged["body"] = "🔍 **Review agent** · " + (
            self.untagged["body"])

    def pull(self):
        return self.responses[f"{BASE}/pulls/123"]

    def files(self):
        return self.responses[f"{BASE}/pulls/123/files"]

    def reviews(self):
        return self.responses[f"{BASE}/pulls/123/reviews"]

    def ci_run(self):
        runs = self.responses[f"{BASE}/actions/runs?head_sha={HEAD}"]
        return next(r for r in runs["workflow_runs"] if r["name"] == "ci")

    def benchmark_run(self):
        runs = self.responses[f"{BASE}/actions/runs?head_sha={HEAD}"]
        return next(r for r in runs["workflow_runs"]
                    if r["name"] == "benchmark")

    def build_code(self):
        self.files().append({"filename": "server/db/db.cpp"})

    def review(self, line, commit=HEAD, time="2026-12-01T20:00:00Z"):
        self.reviews().append({"user": {"login": "Amadeus-cyf"},
                               "body": line + "\n\nSummary.",
                               "commit_id": commit, "submitted_at": time})

    def comment(self, body, time="2026-12-01T21:00:00Z"):
        self.responses[f"{BASE}/issues/123/comments"].append(
            {"user": {"login": "Amadeus-cyf"}, "body": body,
             "created_at": time})

    def decide(self, upstream=None, verdict_md=None):
        files = ({"verdict_md": verdict_md} if verdict_md else
                 {"verdict_json": json.dumps(self.verdict)})
        rest = FakeRest(self.responses, {
            f"{BASE}/actions/artifacts/{VERDICT_ARTIFACT}/zip":
                verdict_zip(**files)})
        state = next_step.gather(rest, REPOSITORY, upstream)
        return next_step.decide(state, NOW)

    def test_recorded_pull_request(self):
        # As recorded, an untagged reply came after the implementation
        # agent's last post: the owner's, so the implementation agent
        # answers it first.
        self.untagged["body"] = self.untagged["body"].removeprefix(
            "🔍 **Review agent** · ")
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn("owner", decision["reason"])
        # Docs only: no benchmark; the review agent's round 2 (on 46ca30a)
        # was answered by later commits, and a pull request without built
        # code gets one round, so only the final check is left.
        self.comment("🛠️ **Implementation agent** · answered",
                     time="2026-12-01T22:00:00Z")
        decision = self.decide()
        self.assertEqual(decision["action"], "final-check")
        self.assertEqual(decision["round"], "final")
        self.assertEqual(decision["max_rounds"], 1)
        self.assertEqual(decision["rounds_used"], 2)
        self.assertEqual(decision["benchmark"], {"status": "not-needed"})
        self.assertEqual(decision["ci"]["state"], "success")
        self.assertTrue(decision["docs_only"])
        self.assertTrue(decision["approvable"])

    def test_legacy_reviews_on_one_head_count_once(self):
        events = next_step.review_events(self.reviews())
        self.assertEqual([(e["kind"], e["round"], e["head"]) for e in events],
                         [("round", 1, "545095a"), ("round", 2, "46ca30a")])

    def test_built_code_reads_the_verdict_artifact(self):
        self.build_code()
        decision = self.decide()
        self.assertEqual(decision["benchmark"]["status"], "pass")
        self.assertEqual(decision["benchmark"]["source"], "artifact")
        self.assertEqual(decision["action"], "final-check")
        self.assertEqual(decision["round"], 3)

    def opt_in(self):
        """#123 as the owner's pull request, labeled to opt it in."""
        self.pull()["head"]["ref"] = "docs-match-tree"
        self.pull()["labels"] = [{"name": "auto-loop"}]
        # With no auto/ pull request open, main's CI is read too.
        self.responses[f"{BASE}/actions/workflows/ci.yml/runs?branch=main"
                       "&event=push&per_page=10"] = {"workflow_runs": []}

    def test_rounds_grow_with_the_size(self):
        # Two rounds are used, so a third is left at every size.
        self.build_code()
        for changed, rounds in ((300, 3), (301, 4), (1000, 4), (1001, 5)):
            self.pull().update(additions=changed - 20, deletions=20)
            decision = self.decide()
            self.assertEqual((decision["changed"], decision["max_rounds"],
                              decision["round"]), (changed, rounds, 3))
        # Without built code, only an opted-in pull request gets them.
        self.files().pop()
        self.assertEqual(self.decide()["max_rounds"], 1)
        self.opt_in()
        self.assertEqual(self.decide()["max_rounds"], 5)

    def test_round_1_fixes_the_count(self):
        # Fixes grew the pull request past 1,000 lines after round 1 said 3.
        self.build_code()
        self.pull().update(additions=1100, deletions=20)
        self.reviews().clear()
        self.review("🔍 **Review agent** · round 1 of 3 · head 5505e7a",
                    time="2026-12-01T19:00:00Z")
        self.review("🔍 **Review agent** · round 2 of 3 · head 5505e7a")
        self.comment("🛠️ **Implementation agent** · fixed in 5505e7a")
        decision = self.decide()
        self.assertEqual((decision["max_rounds"], decision["round"]),
                         (3, 3))
        # A tag past MAX_ROUNDS counts as MAX_ROUNDS.
        self.reviews()[0]["body"] = self.reviews()[0]["body"].replace(
            "of 3", "of 9")
        self.assertEqual(self.decide()["max_rounds"], 5)

    def test_verdict_other_than_pass_needs_a_fix(self):
        self.build_code()
        for status in ("pass-partial", "no-gain", "regression", "incomplete",
                       "error"):
            self.verdict["status"] = status
            decision = self.decide()
            self.assertEqual(decision["action"], "fix", status)
            self.assertIn(status, decision["reason"])

    def test_narrowed_run_has_no_verdict(self):
        self.build_code()
        decision = self.decide(verdict_md=testdata("verdict-none.md"))
        self.assertEqual(decision["benchmark"]["status"], "none")
        self.assertEqual(decision["action"], "fix")

    def test_verdict_for_an_older_head_is_missing(self):
        self.build_code()
        self.pull()["head"]["sha"] = "1" * 40
        for key in (f"actions/runs?head_sha={HEAD}",
                    f"commits/{HEAD}/check-runs", f"git/commits/{HEAD}"):
            self.responses[f"{BASE}/{key.replace(HEAD, '1' * 40)}"] = (
                self.responses[f"{BASE}/{key}"])
        self.benchmark_run()["path"] = ".github/workflows/other.yml"
        decision = self.decide()
        self.assertEqual(decision["benchmark"]["status"], "missing")
        self.assertEqual(decision["action"], "fix")

    def test_running_benchmark_waits(self):
        self.build_code()
        run = self.benchmark_run()
        run.update(status="in_progress", conclusion=None,
                   created_at="2026-12-01T22:00:00Z")
        decision = self.decide()
        self.assertEqual(decision["benchmark"]["status"], "pending")
        self.assertEqual(decision["action"], "none")
        run["created_at"] = "2026-11-30T00:00:00Z"
        self.assertEqual(self.decide()["action"], "fix")

    def test_judge_changed_is_never_approvable(self):
        self.files().append({"filename": "scripts/measure/noise_bands.json"})
        decision = self.decide()
        self.assertTrue(decision["judge_changed"])
        self.assertFalse(decision["approvable"])
        self.files().pop()
        self.files().append({"filename": "scripts/old.sh",
                             "previous_filename":
                                 ".github/workflows/benchmark.yml"})
        self.assertFalse(self.decide()["approvable"])

    def test_failing_ci_needs_a_fix(self):
        run = self.ci_run()
        run["conclusion"] = "failure"
        checks = self.responses[f"{BASE}/commits/{HEAD}/check-runs"]
        checks["check_runs"][0]["conclusion"] = "failure"
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertEqual(decision["ci"]["failed"],
                         [checks["check_runs"][0]["name"]])

    def test_pending_ci_waits_until_stale(self):
        self.ci_run().update(status="in_progress", conclusion=None)
        self.assertEqual(self.decide()["action"], "none")
        self.responses[f"{BASE}/git/commits/{HEAD}"]["committer"]["date"] = (
            "2026-11-20T00:00:00Z")
        self.assertEqual(self.decide()["action"], "fix")

    def test_conflict_needs_a_merge(self):
        self.pull()["mergeable_state"] = "dirty"
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn("conflicts", decision["reason"])

    def test_owner_comment_needs_an_answer(self):
        self.comment("Please also cover FLUSHALL.")
        self.assertEqual(self.decide()["action"], "fix")
        self.comment("🛠️ **Implementation agent** · done in abc1234",
                     time="2026-12-01T22:00:00Z")
        self.assertEqual(self.decide()["action"], "final-check")

    def test_first_review(self):
        self.reviews().clear()
        decision = self.decide()
        self.assertEqual(decision["action"], "review")
        self.assertEqual(decision["round"], 1)

    def test_round_waits_for_its_answer_then_is_checked(self):
        self.build_code()
        self.reviews().clear()
        self.review("🔍 **Review agent** · round 1 of 3 · head 5505e7a")
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn("round 1", decision["reason"])
        # Answered without commits: the reply is enough for the recheck.
        self.comment("🛠️ **Implementation agent** · declined: see thread")
        decision = self.decide()
        self.assertEqual(decision["action"], "final-check")
        self.assertEqual(decision["round"], 2)

    def test_after_the_last_round_only_the_final_check(self):
        self.build_code()
        self.reviews().clear()
        self.review("🔍 **Review agent** · round 3 of 3 · head 46ca30a")
        decision = self.decide()
        self.assertEqual((decision["action"], decision["round"]),
                         ("final-check", "final"))

    def test_final_check_left_for_the_owner(self):
        self.review("🔍 **Review agent** · final check · head 5505e7a · not "
                    "ready after 3 rounds")
        self.assertEqual(self.decide()["action"], "none")

    def test_lgtm_waits_for_the_owner(self):
        self.review("🔍 **Review agent** · LGTM · head 5505e7a")
        decision = self.decide()
        self.assertEqual(decision["action"], "final-check")
        self.comment(f"🔍 **Review agent: LGTM** — ready to merge\n\n{HEAD}")
        decision = self.decide()
        self.assertEqual(decision["action"], "none")
        self.assertIn("merge", decision["reason"])
        # An auto/ pull request still a draft is not finished; the
        # automation leaves an opted-in pull request's draft to the owner,
        # and with no auto/ pull request open, work starts.
        self.pull()["draft"] = True
        self.assertEqual(self.decide()["action"], "final-check")
        self.opt_in()
        decision = self.decide()
        self.assertEqual((decision["action"], decision["prs_waiting"]), (
            "implement", [{"pr": 123, "reason": "LGTM on the head: waits "
                           "for the owner to merge"}]))

    def test_commit_after_lgtm_needs_a_final_check(self):
        self.review("🔍 **Review agent** · LGTM · head 46ca30a")
        decision = self.decide()
        self.assertEqual((decision["action"], decision["round"]),
                         ("final-check", "final"))

    def test_only_one_auto_pull_request(self):
        other = copy.deepcopy(self.pull())
        other["number"] = 140
        self.responses[f"{BASE}/pulls?state=open"].append(other)
        decision = self.decide()
        self.assertEqual(decision["pr"], 123)
        self.assertEqual(decision["others"], [140])

    def test_without_a_pull_request(self):
        self.responses[f"{BASE}/pulls?state=open"] = []
        main_runs = f"{BASE}/actions/workflows/ci.yml/runs" \
            "?branch=main&event=push&per_page=10"
        newer = {"status": "completed", "conclusion": "cancelled",
                 "created_at": "2026-12-01T23:00:00Z", "head_sha": "b" * 40}
        older = {"status": "completed", "conclusion": "success",
                 "created_at": "2026-12-01T22:00:00Z", "head_sha": "a" * 40}
        self.responses[main_runs] = {"workflow_runs": [newer, older]}
        upstream = {"behind": [
            {"name": "mimalloc", "current": "1c84276", "latest": "v3.7.2",
             "keywords": ["mimalloc"]},
            {"name": "llvm", "current": "23.1.7", "latest": "23.1.8",
             "keywords": ["llvm"]}]}
        decision = self.decide()
        self.assertEqual(decision["action"], "implement")
        decision = self.decide(upstream)
        self.assertEqual(decision["action"], "upgrade")
        self.assertEqual(decision["upgrade"]["name"], "mimalloc")
        # An open pull request of any branch that moves it covers it.
        self.responses[f"{BASE}/pulls?state=open"] = [
            {"number": 136, "title": "Build: take mimalloc 3.7.2",
             "head": {"ref": "mimalloc-3.7.2"}}]
        decision = self.decide(upstream)
        self.assertEqual(decision["upgrade"]["name"], "llvm")
        older["conclusion"] = "failure"
        decision = self.decide(upstream)
        self.assertEqual(decision["action"], "implement")
        self.assertIn("main", decision["reason"])

    def test_poster(self):
        self.assertEqual(next_step.poster("x", "github-actions[bot]"), "bot")
        self.assertEqual(next_step.poster("🔍 **Review agent** · ok", "a"),
                         "review")
        self.assertEqual(next_step.poster("[implementation agent] Hi", "a"),
                         "implementation")
        self.assertEqual(next_step.poster("Looks good", "a"), "owner")
        self.assertIsNone(next_step.poster("", "a"))


if __name__ == "__main__":
    unittest.main()

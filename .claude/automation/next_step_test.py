#!/usr/bin/env python3
"""Tests of next_step.py's decisions, on GitHub responses recorded from
pull request #123 (testdata/pr123.json) and the verdict artifacts of two
benchmark runs, changed where a case needs it. No test reaches the network.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import contextlib
import copy
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zipfile

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import next_step  # noqa: E402
from gh_rest import RestError  # noqa: E402

REPOSITORY = "Amadeus-cyf/redis-simple"
BASE = f"repos/{REPOSITORY}"
HEAD = "5505e7a95b77bf3657d794910ce6a542378b62e9"
# The commits the recorded reviews are on, before HEAD.
ROUND_1 = "545095aba8b33fe214a9b6f00d300beb380dc0e3"
ROUND_2 = "46ca30a9c21d1f24dd095cde2ac4ed1ef27dde56"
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
    """Serves recorded responses by path; get_all ignores pagination. A path
    in `changing` serves its list's responses in turn, then the last one; a
    response that is a RestError is raised."""

    def __init__(self, responses, downloads=None, changing=None):
        self.responses = responses
        self.downloads = downloads or {}
        self.changing = changing or {}

    def get(self, path):
        if path in self.changing:
            answers = self.changing[path]
            return copy.deepcopy(answers.pop(0) if len(answers) > 1
                                 else answers[0])
        if path not in self.responses:
            raise RestError(f"no fixture for {path}")
        if isinstance(self.responses[path], RestError):
            raise self.responses[path]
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
        pull.update(mergeable_state="clean", mergeable=True)
        self.responses[f"{BASE}/pulls?state=open"] = [pull]
        self.responses[f"{BASE}/pulls?state=closed"] = []
        self.responses[f"{BASE}/issues/123/events"] = []
        # The branch's commits that main lacks, oldest first.
        self.responses[f"{BASE}/pulls/123/commits"] = [
            {"sha": ROUND_1, "parents": [{"sha": "0" * 40}]},
            {"sha": ROUND_2, "parents": [{"sha": ROUND_1}]},
            {"sha": HEAD, "parents": [{"sha": ROUND_2}]}]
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

    # By path, as next_step.py finds them: with benchmark.yml's run-name, a
    # run's name is its title, not the workflow's.
    def ci_run(self):
        runs = self.responses[f"{BASE}/actions/runs?head_sha={HEAD}"]
        return next(r for r in runs["workflow_runs"]
                    if r["path"] == next_step.CI_WORKFLOW)

    def benchmark_run(self):
        runs = self.responses[f"{BASE}/actions/runs?head_sha={HEAD}"]
        return next(r for r in runs["workflow_runs"]
                    if r["path"] == next_step.BENCHMARK_WORKFLOW)

    def dispatched(self):
        return self.responses[
            f"{BASE}/actions/workflows/benchmark.yml/runs"
            "?event=workflow_dispatch&per_page=20"]["workflow_runs"]

    def benchmark_comment(self):
        return next(c for c in self.responses[f"{BASE}/issues/123/comments"]
                    if c["user"]["login"] == "github-actions[bot]")

    def without_pull_request(self):
        self.responses[f"{BASE}/pulls?state=open"] = []
        self.responses[f"{BASE}/actions/workflows/ci.yml/runs"
                       "?branch=main&event=push&per_page=10"] = {
            "workflow_runs": [
                {"status": "completed", "conclusion": "success",
                 "created_at": "2026-12-01T22:00:00Z", "head_sha": "a" * 40}]}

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

    def rest(self, verdict_md=None, changing=None):
        files = ({"verdict_md": verdict_md} if verdict_md else
                 {"verdict_json": json.dumps(self.verdict)})
        return FakeRest(self.responses, {
            f"{BASE}/actions/artifacts/{VERDICT_ARTIFACT}/zip":
                verdict_zip(**files)}, changing)

    def decide(self, upstream=None, verdict_md=None, changing=None,
               sleep=None):
        state = next_step.gather(self.rest(verdict_md, changing), REPOSITORY,
                                 upstream, sleep=sleep or self.fail)
        return next_step.decide(state, NOW)

    def run_main(self, *arguments, rest=None):
        """main()'s exit status, the JSON it printed, and its stderr."""
        output, errors = io.StringIO(), io.StringIO()
        with unittest.mock.patch.object(
                next_step, "Rest", lambda: rest or self.rest()), \
                unittest.mock.patch.object(
                    sys, "argv", ["next_step.py", *arguments]), \
                contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(errors):
            status = next_step.main()
        return status, json.loads(output.getvalue()), errors.getvalue()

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
        # was answered by later commits, and every pull request gets rounds
        # by its size (three up to 300 lines), so round 3 is next.
        self.comment("🛠️ **Implementation agent** · answered",
                     time="2026-12-01T22:00:00Z")
        decision = self.decide()
        self.assertEqual(decision["action"], "final-check")
        self.assertEqual(decision["round"], 3)
        self.assertEqual(decision["max_rounds"], 3)
        self.assertEqual(decision["rounds_used"], 2)
        self.assertEqual((decision["reviews_used"], decision["max_reviews"],
                          decision["fixes_used"], decision["max_fixes"]),
                         (2, 4, 2, 3))
        self.assertFalse(decision["mark_ready"])
        self.assertEqual(decision["benchmark"], {"status": "not-needed"})
        self.assertEqual(decision["ci"]["state"], "success")
        self.assertTrue(decision["docs_only"])
        self.assertTrue(decision["approvable"])

    def test_automation_scripts_are_not_measured(self):
        self.files().append({"filename": ".claude/automation/next_step.py"})
        decision = self.decide()
        self.assertTrue(decision["docs_only"])
        self.assertEqual(decision["benchmark"], {"status": "not-needed"})
        self.assertEqual(decision["max_rounds"], 3)
        # A script CI runs is measured, though no compiler builds it.
        self.files().append({"filename": "scripts/format.sh"})
        decision = self.decide()
        self.assertFalse(decision["docs_only"])
        self.assertEqual(decision["benchmark"]["status"], "pass")
        self.assertEqual(decision["max_rounds"], 3)

    def test_a_rename_counts_its_old_path(self):
        # A script moved from scripts/ into .claude/ takes a path CI runs
        # away, so its old path makes the pull request code.
        self.files().append({"filename": ".claude/automation/check.sh"})
        self.assertTrue(self.decide()["docs_only"])
        self.files()[-1]["previous_filename"] = "scripts/check.sh"
        decision = self.decide()
        self.assertFalse(decision["docs_only"])
        self.assertEqual(decision["benchmark"]["status"], "pass")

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
        for changed, rounds in ((300, 3), (301, 5), (1000, 5), (1001, 7)):
            self.pull().update(additions=changed - 20, deletions=20)
            decision = self.decide()
            self.assertEqual((decision["changed"], decision["max_rounds"],
                              decision["round"]), (changed, rounds, 3))
        self.opt_in()
        self.assertEqual(self.decide()["max_rounds"], 7)

    def test_every_pull_request_gets_rounds_by_size(self):
        # No built code (docs only here) gets them as well, not one round.
        for changed, rounds in ((200, 3), (600, 5), (1200, 7)):
            self.pull().update(additions=changed, deletions=0)
            decision = self.decide()
            self.assertTrue(decision["docs_only"])
            self.assertEqual((decision["max_rounds"], decision["max_reviews"],
                              decision["max_fixes"]),
                             (rounds, rounds + 1, rounds))

    def tagged_rounds(self, rounds, of, head="46ca30a"):
        """Only rounds 1 to `rounds`, tagged "of `of`" on head, an hour
        apart from 2026-12-01T10:00, each answered by the implementation
        agent half an hour later."""
        self.reviews().clear()
        for k in range(1, rounds + 1):
            self.review(f"🔍 **Review agent** · round {k} of {of} · head "
                        f"{head}", time=f"2026-12-01T{9 + k:02d}:00:00Z")
            self.comment(f"🛠️ **Implementation agent** · fixed {k}",
                         time=f"2026-12-01T{9 + k:02d}:30:00Z")

    def test_round_1_never_shrinks_the_count(self):
        # Fixes shrank the pull request below 300 lines after round 1 said
        # 5: it keeps 5.
        self.pull().update(additions=180, deletions=20)
        self.tagged_rounds(2, 5)
        decision = self.decide()
        self.assertEqual((decision["max_rounds"], decision["action"],
                          decision["round"]), (5, "final-check", 3))
        # A tag past MAX_ROUNDS counts as MAX_ROUNDS.
        self.tagged_rounds(2, 9)
        self.assertEqual(self.decide()["max_rounds"], 7)

    def test_a_grown_count_never_shrinks(self):
        # Round 1 said 3, the pull request grew past 300 lines, so rounds 2
        # and 3 said 5; fixes then shrank it to 250 lines: the largest tag
        # holds.
        self.pull().update(additions=230, deletions=20)
        self.tagged_rounds(3, 5)
        self.reviews()[0]["body"] = self.reviews()[0]["body"].replace(
            "round 1 of 5", "round 1 of 3")
        decision = self.decide()
        self.assertEqual((decision["max_rounds"], decision["action"],
                          decision["round"]), (5, "final-check", 4))

    def test_an_old_tag_grows_with_the_size(self):
        # Round 1 said 3 (an older table, or fewer lines then); the pull
        # request now has 600 lines, so it gets 5.
        self.pull().update(additions=580, deletions=20)
        self.tagged_rounds(3, 3)
        decision = self.decide()
        self.assertEqual((decision["max_rounds"], decision["max_reviews"],
                          decision["max_fixes"], decision["action"],
                          decision["round"]), (5, 6, 5, "final-check", 4))

    def test_a_loop_left_at_an_old_cap_goes_on(self):
        # Round 3 of 3, answered, then a final check that left it to the
        # owner: with N = 3 it waits for them.
        self.tagged_rounds(3, 3)
        self.review("🔍 **Review agent** · final check · head 5505e7a · not "
                    "ready after 3 rounds", time="2026-12-01T15:00:00Z")
        decision = self.decide()
        self.assertEqual(decision["action"], "none")
        self.assertTrue(decision["reason"].startswith(
            "the final check left it to the owner"))
        # At 600 lines N is 5: the review agent posts round 4, and the
        # final check that round 4 replaces does not count.
        self.pull().update(additions=580, deletions=20)
        decision = self.decide()
        self.assertEqual((decision["action"], decision["round"],
                          decision["max_rounds"], decision["reviews_used"]),
                         ("final-check", 4, 5, 4))
        # The final check made it a draft: the implementation agent marks
        # it ready for round 4.
        self.pull()["draft"] = True
        decision = self.decide()
        self.assertEqual((decision["action"], decision["round"],
                          decision["mark_ready"]), ("ready", 4, True))
        self.pull()["draft"] = False
        self.review("🔍 **Review agent** · round 4 of 5 · head 5505e7a",
                    time="2026-12-01T16:00:00Z")
        self.assertEqual(self.decide()["reviews_used"], 4)

    def test_a_draft_is_never_reviewed(self):
        # The implementation agent opened it as a draft: once CI and the
        # benchmark pass, it marks it ready; the review agent waits.
        self.pull()["draft"] = True
        self.reviews().clear()
        decision = self.decide()
        self.assertEqual((decision["action"], decision["round"],
                          decision["mark_ready"]), ("ready", 1, True))
        self.assertIn("mark it ready", decision["reason"])
        # A round asked for fixes and changed it to draft: the fix marks it
        # ready, and so does a ready step once the fix is in.
        self.review("🔍 **Review agent** · round 1 of 3 · head 5505e7a",
                    time="2026-12-01T22:00:00Z")
        decision = self.decide()
        self.assertEqual((decision["action"], decision["mark_ready"]),
                         ("fix", True))
        self.comment("🛠️ **Implementation agent** · fixed 1",
                     time="2026-12-01T22:30:00Z")
        decision = self.decide()
        self.assertEqual((decision["action"], decision["round"]),
                         ("ready", 2))
        # A draft the owner made (an opted-in one before its first review,
        # or any after an LGTM) waits for them, and so does one a not-ready
        # final check left to them.
        for line in ("🔍 **Review agent** · LGTM · head 46ca30a",
                     "🔍 **Review agent** · final check · head 5505e7a · "
                     "not ready after 3 rounds"):
            self.tagged_rounds(3, 3)
            self.review(line, time="2026-12-01T15:00:00Z")
            decision = self.decide()
            self.assertEqual((decision["action"], decision["mark_ready"]),
                             ("none", False))
        self.reviews().clear()
        self.opt_in()
        decision = self.decide()
        self.assertEqual(decision["action"], "implement")
        self.assertIn("reviewed once they mark it ready",
                      decision["prs_waiting"][0]["reason"])
        # The owner's comment on it is answered, but it stays a draft.
        self.comment("Please rename it.", time="2026-12-01T23:00:00Z")
        decision = self.decide()
        self.assertEqual((decision["action"], decision["mark_ready"]),
                         ("fix", False))

    def test_the_caps_follow_the_rounds(self):
        for changed, x in ((200, 3), (600, 5), (1200, 7)):
            self.pull().update(additions=changed, deletions=0)
            # All x rounds answered: the final check is the last review.
            self.tagged_rounds(x, x)
            decision = self.decide()
            self.assertEqual((decision["action"], decision["round"],
                              decision["reviews_used"],
                              decision["fixes_used"]),
                             ("final-check", "final", x, x))
            # It asks for more fixes: past the x it gets, the owner's.
            self.review("🔍 **Review agent** · final check · head 5505e7a",
                        time="2026-12-01T23:00:00Z")
            decision = self.decide()
            self.assertEqual(decision["action"], "none")
            self.assertIn(f"than the {x} it gets", decision["reason"])
            self.comment("🛠️ **Implementation agent** · fixed",
                         time="2026-12-01T23:30:00Z")
            decision = self.decide()
            self.assertEqual((decision["action"], decision["fixes_used"]),
                             ("none", x))
            # An LGTM instead, then a commit: x + 1 reviews are used.
            self.tagged_rounds(x, x)
            self.review("🔍 **Review agent** · LGTM · head 46ca30a",
                        time="2026-12-01T23:00:00Z")
            decision = self.decide()
            self.assertEqual((decision["action"], decision["reviews_used"]),
                             ("none", x + 1))
            self.assertIn(f"the {x + 1} reviews it gets", decision["reason"])
            # An early LGTM leaves reviews for a later change.
            self.tagged_rounds(1, x)
            self.review("🔍 **Review agent** · LGTM · head 46ca30a",
                        time="2026-12-01T12:00:00Z")
            decision = self.decide()
            self.assertEqual((decision["action"], decision["round"],
                              decision["reviews_used"]),
                             ("final-check", "final", 2))

    def test_only_fixes_of_reviews_count(self):
        # Two answers to one round count once, and posts after an LGTM
        # (a merge, a CI fix, the owner's comment) count none.
        self.tagged_rounds(1, 3)
        self.comment("🛠️ **Implementation agent** · CI fixed",
                     time="2026-12-01T10:45:00Z")
        self.review("🔍 **Review agent** · LGTM · head 46ca30a",
                    time="2026-12-01T12:00:00Z")
        self.comment("🛠️ **Implementation agent** · merged main",
                     time="2026-12-01T12:30:00Z")
        decision = self.decide()
        self.assertEqual((decision["reviews_used"], decision["fixes_used"]),
                         (2, 1))

    def test_a_fix_counts_for_the_review_it_answers(self):
        # Round 1 asked for fixes and the owner pushed instead, so round 2
        # came on the new head with no answer between: the one answer after
        # round 2 is its fix, not round 1's too.
        self.reviews().clear()
        self.review("🔍 **Review agent** · round 1 of 3 · head 46ca30a",
                    time="2026-12-01T15:00:00Z")
        self.review("🔍 **Review agent** · round 2 of 3 · head 5505e7a",
                    time="2026-12-01T16:00:00Z")
        self.comment("🛠️ **Implementation agent** · fixed 2",
                     time="2026-12-01T16:30:00Z")
        decision = self.decide()
        self.assertEqual((decision["reviews_used"], decision["fixes_used"],
                          decision["action"], decision["round"]),
                         (2, 1, "final-check", 3))

    def test_a_draft_at_a_cap_stays_the_owners(self):
        # At either cap, a fix that is still made (a merge, here) leaves the
        # draft as it is: no review comes after it.
        self.pull().update(draft=True, mergeable_state="dirty",
                           mergeable=False)
        self.reviews().clear()
        answered = [("round 1 of 3 · head 46ca30a", "15"),
                    ("round 2 of 3 · head 46ca30a", "16")]
        # The fix cap alone: three fixes were made, one for a final check a
        # round followed (it does not count as a review), and round 3 asks
        # for a fourth.
        for tag, hour in answered + [("final check · head 46ca30a", "17")]:
            self.review(f"🔍 **Review agent** · {tag}",
                        time=f"2026-12-01T{hour}:00:00Z")
            self.comment("🛠️ **Implementation agent** · fixed",
                         time=f"2026-12-01T{hour}:30:00Z")
        self.review("🔍 **Review agent** · round 3 of 3 · head 5505e7a",
                    time="2026-12-01T18:00:00Z")
        decision = self.decide()
        self.assertEqual((decision["action"], decision["reviews_used"],
                          decision["fixes_used"], decision["mark_ready"]),
                         ("fix", 3, 3, False))
        self.assertIn("merge", decision)
        # The review cap alone: the owner pushed instead of answering round
        # 2, so the final check's must-fix is only the third fix, and gets
        # made, but the four reviews are used.
        self.reviews().clear()
        del self.responses[f"{BASE}/issues/123/comments"][-3:]
        self.review("🔍 **Review agent** · round 1 of 3 · head 545095a",
                    time="2026-12-01T15:00:00Z")
        self.comment("🛠️ **Implementation agent** · fixed",
                     time="2026-12-01T15:30:00Z")
        self.review("🔍 **Review agent** · round 2 of 3 · head 545095a",
                    time="2026-12-01T16:00:00Z")
        self.review("🔍 **Review agent** · round 3 of 3 · head 46ca30a",
                    time="2026-12-01T17:00:00Z")
        self.comment("🛠️ **Implementation agent** · fixed",
                     time="2026-12-01T17:30:00Z")
        self.review("🔍 **Review agent** · final check · head 5505e7a",
                    time="2026-12-01T18:00:00Z")
        decision = self.decide()
        self.assertEqual((decision["action"], decision["reviews_used"],
                          decision["fixes_used"], decision["mark_ready"]),
                         ("fix", 4, 2, False))
        self.assertIn("the final check left a must-fix", decision["reason"])

    def test_a_merge_only_recheck_is_not_counted(self):
        # Three rounds and an LGTM used the four reviews; the head only
        # merges the base since, so its re-check is still due.
        self.tagged_rounds(3, 3)
        self.review("🔍 **Review agent** · LGTM · head 46ca30a",
                    time="2026-12-01T15:00:00Z")
        commits = self.responses[f"{BASE}/pulls/123/commits"]
        commits[-1]["parents"].append({"sha": "1" * 40})
        decision = self.decide()
        self.assertEqual((decision["action"], decision["round"],
                          decision["reviews_used"]),
                         ("final-check", "final", 4))
        # Its LGTM does not count either, nor would the next re-check's.
        self.review("🔍 **Review agent** · LGTM · head 5505e7a",
                    time="2026-12-01T16:00:00Z")
        decision = self.decide()
        self.assertEqual((decision["action"], decision["reviews_used"]),
                         ("final-check", 4))
        # A commit of its own is a change to review: past the cap.
        commits[-1]["parents"].pop()
        self.reviews().pop()
        decision = self.decide()
        self.assertEqual((decision["action"], decision["reviews_used"]),
                         ("none", 4))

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
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn("cancel it and dispatch", decision["reason"])
        # A rerun keeps the run's created_at: it started when its latest
        # attempt did, so a run rerun two hours ago is not stuck.
        run["run_started_at"] = "2026-12-01T22:00:00Z"
        self.assertEqual(self.decide()["action"], "none")

    def test_run_dispatched_for_this_pull_request_is_waited_for(self):
        self.build_code()
        run = {"id": 5, "event": "workflow_dispatch", "status": "in_progress",
               "conclusion": None, "created_at": "2026-12-01T23:00:00Z",
               "head_branch": "main",
               "display_title": "Benchmark main against Redis"}
        self.dispatched().insert(0, run)
        # Another dispatch (the scan of main, another pull request, a run
        # from before runs were named) is not this pull request's.
        for title in ("Benchmark main against Redis", "benchmark",
                      "Benchmark pull request #1234", "Benchmark two commits"):
            run["display_title"] = title
            self.assertEqual(self.decide()["benchmark"]["status"], "pass",
                             title)
        # Nor is one for it from another ref, which judges with that ref's
        # scripts.
        run.update(display_title="Benchmark pull request #123",
                   head_branch="automation-defects")
        self.assertEqual(self.decide()["benchmark"]["status"], "pass")
        run["head_branch"] = "main"
        decision = self.decide()
        self.assertEqual(decision["benchmark"], {
            "status": "pending", "run": 5, "dispatched": True,
            "started": "2026-12-01T23:00:00Z"})
        self.assertEqual(decision["action"], "none")

    def test_workflow_names_a_dispatched_run_for_its_pull_request(self):
        with open(os.path.join(next_step.ROOT,
                               next_step.BENCHMARK_WORKFLOW)) as file:
            workflow = file.read()
        self.assertIn("inputs.pr && format('" +
                      next_step.DISPATCH_TITLE.format("{0}") +
                      "', inputs.pr)", workflow)

    def test_running_dispatch_comes_before_the_comment_it_replaces(self):
        # The head's comment says incomplete, and the full run the fix
        # dispatched is still going: a second dispatch would cancel it.
        self.build_code()
        self.verdict["status"] = "incomplete"
        self.assertEqual(self.decide()["action"], "fix")
        self.dispatched().insert(0, {
            "id": 5, "event": "workflow_dispatch", "status": "queued",
            "conclusion": None, "created_at": "2026-12-01T23:00:00Z",
            "head_branch": "main",
            "display_title": "Benchmark pull request #123"})
        decision = self.decide()
        self.assertEqual(decision["benchmark"]["status"], "pending")
        self.assertEqual(decision["action"], "none")

    def test_newest_verdict_artifact_is_read(self):
        # A rerun adds a second verdict artifact to the run and keeps the
        # first attempt's, which is listed first.
        self.build_code()
        self.responses[f"{BASE}/actions/runs/{BENCHMARK_RUN}/artifacts"] = {
            "artifacts": [
                {"id": 98, "name": "verdict", "expired": False,
                 "created_at": "2026-12-01T15:17:00Z"},
                {"id": VERDICT_ARTIFACT, "name": "verdict", "expired": False,
                 "created_at": "2026-12-01T17:29:00Z"}]}
        rest = self.rest()
        rest.downloads[f"{BASE}/actions/artifacts/98/zip"] = verdict_zip(
            verdict_json=json.dumps({"status": "incomplete"}))
        state = next_step.gather(rest, REPOSITORY, sleep=self.fail)
        self.assertEqual(state["prs"][0]["benchmark"]["status"], "pass")

    def test_judge_error_is_not_a_narrowed_run(self):
        self.build_code()
        decision = self.decide(
            verdict_md="**Verdict: error**: no row for Linux arm64\n")
        self.assertEqual(decision["benchmark"]["status"], "error")
        self.assertEqual(decision["action"], "fix")
        self.assertIn("no row for Linux arm64", decision["reason"])
        self.assertIn("find out why", decision["reason"])

    def test_incomplete_verdict_names_what_is_missing(self):
        self.build_code()
        self.verdict.update(status="incomplete", missing=[
            "Linux arm64 / memory", "macOS arm64 / instructions",
            "Linux x86_64: bytes-per-key", "Linux x86_64: memory"])
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertEqual(len(decision["benchmark"]["missing"]), 4)
        self.assertIn("missing: Linux arm64 / memory; macOS arm64 / "
                      "instructions; Linux x86_64: bytes-per-key, …",
                      decision["reason"])
        self.assertIn("dispatch a full run", decision["reason"])

    def test_pass_and_no_gain_hold_only_for_the_targets_they_judged(self):
        # Editing the body's Benchmark-Targets line starts no run, so the
        # head's "pass" may have judged other targets than the body names.
        self.build_code()
        self.verdict["targets"] = [{"target": "instructions/list-edits",
                                    "needed": -2.0, "met": True}]
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn("Benchmark-Targets", decision["reason"])
        self.assertIn("instructions/list-edits", decision["reason"])
        self.pull()["body"] += (
            "\r\nBenchmark-Targets:  instructions/list-edits ;\r\n")
        self.assertEqual(self.decide()["action"], "final-check")
        self.verdict["targets"] = []
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn("no target", decision["reason"])
        # "no-gain" says a target judged shows no gain: once the line names
        # another, the claim was never judged, and a new run judges it.
        self.verdict.update(status="no-gain", targets=[
            {"target": "instructions/collections", "needed": -2.0,
             "met": False}])
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn("not what the no-gain verdict judged "
                      "(instructions/collections): dispatch a full run",
                      decision["reason"])
        self.verdict["targets"][0]["target"] = "instructions/list-edits"
        self.assertIn("is no-gain: find out why", self.decide()["reason"])

    def test_comment_must_name_a_benchmark_run_of_the_pull_request(self):
        # Any workflow's job can post as github-actions[bot] and upload an
        # artifact named verdict, so the run the comment names is checked.
        self.build_code()
        comment = self.benchmark_comment()
        comment["body"] = comment["body"].replace(str(BENCHMARK_RUN), "777")
        self.responses[f"{BASE}/actions/runs/777/artifacts"] = (
            self.responses[f"{BASE}/actions/runs/{BENCHMARK_RUN}/artifacts"])
        run = {"id": 777, "path": ".github/workflows/other.yml",
               "event": "pull_request", "head_sha": HEAD,
               "head_branch": "main",
               "display_title": "Benchmark pull request #123"}
        self.responses[f"{BASE}/actions/runs/777"] = run
        decision = self.decide()
        self.assertEqual(decision["benchmark"]["status"], "missing")
        self.assertEqual(decision["action"], "fix")
        self.assertIn("run 777, which is not a benchmark run of this pull "
                      "request", decision["reason"])
        # A run dispatched from main for it, too old to be among the listed
        # ones.
        run.update(path=".github/workflows/benchmark.yml",
                   event="workflow_dispatch")
        self.assertEqual(self.decide()["benchmark"]["status"], "pass")
        run["display_title"] = "Benchmark pull request #12"
        self.assertEqual(self.decide()["benchmark"]["status"], "missing")
        # Named for it, but dispatched from another branch: that branch's
        # scripts measured and judged it.
        run.update(display_title="Benchmark pull request #123",
                   head_branch="automation-defects")
        self.assertEqual(self.decide()["benchmark"]["status"], "missing")
        # GitHub says the run does not exist.
        self.responses[f"{BASE}/actions/runs/777"] = RestError(
            f"gh api {BASE}/actions/runs/777: gh: Not Found (HTTP 404)")
        self.assertEqual(self.decide()["benchmark"]["status"], "missing")
        # Any other failure decides nothing, rather than dispatch a full run.
        self.responses[f"{BASE}/actions/runs/777"] = RestError(
            f"gh api {BASE}/actions/runs/777: gh: Server Error (HTTP 502)")
        status, decision, _ = self.run_main()
        self.assertEqual(status, 1)
        self.assertEqual(decision["action"], "none")
        self.assertIn("error: gh api", decision["reason"])
        self.assertIn("HTTP 502", decision["reason"])

    def test_dispatch_on_the_head_is_not_the_pull_request_run(self):
        # A dispatch from the pull request's own branch runs on its head's
        # commit, with that branch's scripts: it is not the head's
        # pull_request run, and not a dispatch from main.
        self.build_code()
        run = self.benchmark_run()
        run.update(event="workflow_dispatch", head_branch="auto/x",
                   display_title="Benchmark pull request #123")
        self.responses[f"{BASE}/actions/runs/{BENCHMARK_RUN}"] = run
        self.assertEqual(self.decide()["benchmark"]["status"], "missing")
        run.update(status="in_progress", conclusion=None,
                   created_at="2026-12-01T22:00:00Z")
        self.assertNotEqual(self.decide()["benchmark"]["status"], "pending")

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
        run = self.ci_run()
        run.update(status="in_progress", conclusion=None,
                   created_at="2026-12-01T22:00:00Z")
        commit = self.responses[f"{BASE}/git/commits/{HEAD}"]["committer"]
        # The run's start counts, not the commit's date: a commit made days
        # before it was pushed has a run that only just started.
        commit["date"] = "2026-11-20T00:00:00Z"
        self.assertEqual(self.decide()["action"], "none")
        run["created_at"] = "2026-11-30T00:00:00Z"
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn("cancel it and rerun it", decision["reason"])
        # A rerun keeps created_at and starts again.
        run["run_started_at"] = "2026-12-01T22:00:00Z"
        self.assertEqual(self.decide()["action"], "none")

    def test_missing_ci_needs_a_new_commit_once_stale(self):
        runs = self.responses[f"{BASE}/actions/runs?head_sha={HEAD}"]
        runs["workflow_runs"].remove(self.ci_run())
        decision = self.decide()
        self.assertEqual(decision["action"], "none")
        self.assertIn("missing", decision["reason"])
        self.responses[f"{BASE}/git/commits/{HEAD}"]["committer"]["date"] = (
            "2026-11-20T00:00:00Z")
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        # Nothing exists to rerun, and ci.yml cannot be dispatched.
        self.assertIn("empty commit", decision["reason"])
        self.assertNotIn("rerun", decision["reason"])

    def test_missing_ci_on_a_stacked_pull_request_waits_for_its_base(self):
        # ci.yml runs on pull requests into main only, so no commit starts
        # CI on one into another branch: an empty commit would only move
        # the head, and the same fix would come back 12 hours later.
        runs = self.responses[f"{BASE}/actions/runs?head_sha={HEAD}"]
        runs["workflow_runs"].remove(self.ci_run())
        self.pull()["base"] = {"ref": "ci-autofix"}
        self.responses[
            f"{BASE}/pulls?state=closed&head=Amadeus-cyf:ci-autofix"] = []
        self.responses[f"{BASE}/git/commits/{HEAD}"]["committer"]["date"] = (
            "2026-11-20T00:00:00Z")
        decision = self.decide()
        self.assertEqual((decision["action"], self.step_reason(decision)), (
            "none", "no CI runs on a pull request into ci-autofix (ci.yml "
            "runs only on pull requests into main): it waits for its base "
            "branch's pull request to merge"))
        # Moved to main, it gets the empty commit again.
        self.pull()["base"] = {"ref": "main"}
        self.assertIn("empty commit", self.decide()["reason"])

    def test_reasons_name_no_section_that_does_not_exist(self):
        self.build_code()
        self.verdict["status"] = "no-gain"
        self.assertNotIn("When the gain is missing", self.decide()["reason"])

    def test_conflict_needs_a_merge(self):
        self.pull()["mergeable_state"] = "dirty"
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn("conflicts", decision["reason"])
        self.assertEqual(decision["mergeable_state"], "dirty")
        # Whatever the state says (a draft's may say "draft"), GitHub's
        # "cannot be merged" is a conflict.
        self.pull().update(mergeable_state="draft", mergeable=False)
        self.assertIn("conflicts", self.decide()["reason"])
        self.pull().update(mergeable_state="draft", mergeable=True)
        self.assertNotIn("conflicts", self.decide()["reason"])

    def test_unknown_mergeable_state_is_asked_again(self):
        # GitHub works it out only when asked: the first answer after main
        # moves is "unknown".
        unknown, dirty = copy.deepcopy(self.pull()), copy.deepcopy(self.pull())
        unknown.update(mergeable_state="unknown", mergeable=None)
        dirty.update(mergeable_state="dirty", mergeable=False)
        waits = []
        decision = self.decide(
            changing={f"{BASE}/pulls/123": [unknown, unknown, dirty]},
            sleep=waits.append)
        self.assertEqual(decision["action"], "fix")
        self.assertIn("conflicts", decision["reason"])
        self.assertEqual(len(waits), 2)
        # A null mergeable is no answer either, whatever the state says.
        waits.clear()
        draft = {**unknown, "mergeable_state": "draft"}
        decision = self.decide(
            changing={f"{BASE}/pulls/123": [draft, dirty]},
            sleep=waits.append)
        self.assertEqual(len(waits), 1)
        self.assertIn("conflicts", decision["reason"])
        # Still unknown: the step is decided without it, and says so.
        waits.clear()
        decision = self.decide(changing={f"{BASE}/pulls/123": [unknown]},
                               sleep=waits.append)
        self.assertEqual(len(waits), next_step.MERGEABLE_TRIES - 1)
        self.assertEqual(decision["action"], "final-check")
        self.assertEqual(decision["mergeable_state"], "unknown")
        self.assertIn("has not said yet", decision["reason"])

    @staticmethod
    def step_reason(decision):
        """The step's reason, without what the CI scan adds."""
        return decision["reason"].split("; the CI scan")[0]

    def test_a_merge_answers_the_posts_in_the_same_run(self):
        # CI cannot run on a conflicted pull request, so the merge comes
        # first, with what the posts are owed, as if there were no conflict.
        self.build_code()
        self.reviews().clear()
        self.review("🔍 **Review agent** · round 1 of 3 · head 5505e7a")
        self.comment("Please also cover FLUSHALL.")
        self.pull().update(mergeable_state="dirty", mergeable=False)
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertEqual(self.step_reason(decision), (
            "the branch conflicts with main: merge origin/main; also: the "
            "owner commented after the last answer, and review round 1 is "
            "not answered"))
        self.assertEqual(decision["also"], [
            "the owner commented after the last answer",
            "review round 1 is not answered"])
        # The answered ones drop out, and with none the reason is the merge.
        self.comment("🛠️ **Implementation agent** · done in abc1234",
                     time="2026-12-01T22:00:00Z")
        decision = self.decide()
        self.assertEqual(self.step_reason(decision),
                         "the branch conflicts with main: merge origin/main")
        self.assertNotIn("also", decision)
        # A final check that left fixes is owed too; one that left the pull
        # request to the owner is not.
        self.review("🔍 **Review agent** · final check · head 5505e7a",
                    time="2026-12-01T23:00:00Z")
        self.assertEqual(self.decide()["also"],
                         ["the final check left a must-fix"])
        self.reviews()[-1]["body"] = ("🔍 **Review agent** · final check · "
                                      "head 5505e7a · not ready after 3 "
                                      "rounds")
        self.assertNotIn("also", self.decide())
        # Without the conflict, the steps are as before.
        self.pull().update(mergeable_state="clean", mergeable=True)
        self.assertEqual(self.decide()["action"], "none")

    def test_a_stacked_pull_request(self):
        closed = (f"{BASE}/pulls?state=closed&head=Amadeus-cyf:ci-autofix")
        self.pull()["base"] = {"ref": "ci-autofix"}
        self.responses[closed] = [{"number": 150, "merged_at": None,
                                   "head": {"ref": "ci-autofix",
                                            "sha": "a" * 40},
                                   "base": {"ref": "main"}}]
        self.pull().update(mergeable_state="dirty", mergeable=False)
        decision = self.decide()
        self.assertEqual((decision["action"], decision["base"]), (
            "fix", "ci-autofix"))
        self.assertEqual(self.step_reason(decision), (
            "the branch conflicts with its base ci-autofix: merge "
            "origin/ci-autofix"))
        self.assertEqual(decision["merge"], {"branch": "ci-autofix"})
        # Its base branch's pull request merged, and the branch was kept:
        # the step moves the pull request to that pull request's base,
        # conflict or not, before it merges anything. The branch need not
        # have that pull request's last commits.
        self.responses[closed].append({"number": 152,
                                       "merged_at": "2026-12-04T00:00:00Z",
                                       "head": {"ref": "ci-autofix",
                                                "sha": "b" * 40},
                                       "base": {"ref": "ci-macos"}})
        refs = f"{BASE}/git/matching-refs/heads/ci-autofix"
        self.responses[refs] = [
            {"ref": "refs/heads/ci-autofix-old", "object": {"sha": "e" * 40}},
            {"ref": "refs/heads/ci-autofix", "object": {"sha": "b" * 40}}]
        decision = self.decide()
        self.assertEqual((decision["action"], self.step_reason(decision)), (
            "fix", "the base branch's PR #152 merged into ci-macos: retarget "
            "to ci-macos, then merge origin/ci-macos"))
        self.assertEqual(decision["merge"],
                         {"branch": "ci-macos", "retarget": True})
        self.pull().update(mergeable_state="clean", mergeable=True)
        self.assertIn("PR #152", self.decide()["reason"])
        # A pull request from a branch of the same name that merged
        # earlier is not its base: the one the branch points at is.
        self.responses[closed].insert(0, {
            "number": 140, "merged_at": "2026-12-03T00:00:00Z",
            "head": {"ref": "ci-autofix", "sha": "c" * 40},
            "base": {"ref": "main"}})
        self.assertIn("PR #152", self.decide()["reason"])
        # The branch used again since (its new commits moved it), or gone:
        # no pull request of its merged, and the steps are as before.
        self.responses[refs][1]["object"]["sha"] = "f" * 40
        self.assertEqual(self.decide()["action"], "final-check")
        self.responses[refs].pop()
        self.assertEqual(self.decide()["action"], "final-check")
        # Asked while GitHub works it out, it names the base.
        self.pull().update(mergeable_state="unknown", mergeable=None)
        decision = self.decide(sleep=lambda seconds: None)
        self.assertIn("has not said yet whether the branch conflicts with "
                      "its base ci-autofix", decision["reason"])

    def test_a_pull_request_github_moved(self):
        # Its base branch's pull request merged by squash and GitHub deleted
        # the branch, moving this pull request to main: until it merges
        # main, its diff still shows that pull request's commits. Moved
        # twice, the latest move is the one to merge (main as it was then).
        self.responses[f"{BASE}/issues/123/events"] = [
            {"event": "labeled", "created_at": "2026-12-01T18:00:00Z"},
            {"event": next_step.RETARGETED,
             "created_at": "2026-12-01T19:00:00Z"},
            {"event": next_step.RETARGETED,
             "created_at": "2026-12-01T17:00:00Z"}]
        self.responses[f"{BASE}/commits?sha=main&until=2026-12-01T19:00:00Z"
                       "&per_page=1"] = [{"sha": "d" * 40}]
        compare = f"{BASE}/compare/{'d' * 40}...{HEAD}?per_page=1"
        self.responses[compare] = {"status": "diverged"}
        decision = self.decide()
        self.assertEqual((decision["action"], self.step_reason(decision)), (
            "fix", "GitHub moved the pull request to main when its base "
            "branch's pull request merged, and the branch has not merged "
            "ddddddd since, so its diff still shows that pull request's "
            "commits: merge origin/main"))
        self.assertEqual(decision["merge"], {"branch": "main"})
        # Once it has, the steps are as before.
        self.responses[compare] = {"status": "ahead"}
        self.assertEqual(self.decide()["action"], "final-check")

    def test_a_merge_the_agent_could_not_make(self):
        # It said so after the head's commit: the merge is the owner's, and
        # nothing else happens on the pull request until it is made.
        self.pull().update(mergeable_state="dirty", mergeable=False)
        self.comment(next_step.MERGE_LEFT + " origin/main: both rewrote "
                     "dispatch()", time="2026-12-01T22:00:00Z")
        decision = self.decide()
        self.assertEqual((decision["action"], decision["merges_left"]),
                         ("none", [123]))
        self.assertIn("could not, so it is left to the owner",
                      decision["reason"])
        self.assertNotIn("merge", decision)
        # A push after it hands it back.
        commit = self.responses[f"{BASE}/git/commits/{HEAD}"]["committer"]
        pushed, commit["date"] = commit["date"], "2026-12-01T22:30:00Z"
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertNotIn("merges_left", decision)
        commit["date"] = pushed
        self.assertEqual(self.decide()["action"], "none")
        # So does the owner's comment.
        self.comment("Keep main's dispatch().", time="2026-12-01T23:00:00Z")
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertNotIn("merges_left", decision)
        self.assertIn("also: the owner commented", decision["reason"])

    def test_a_merge_left_to_the_owner_answers_nothing(self):
        # The agent's word that it cannot merge is not an answer: once the
        # owner hands the merge back, the review round it owed is still
        # owed, so the run that merges answers it too.
        self.reviews().clear()
        self.review("🔍 **Review agent** · round 1 of 3 · head 5505e7a")
        self.pull().update(mergeable_state="dirty", mergeable=False)
        owed = "review round 1 is not answered"
        self.assertEqual(self.decide()["also"], [owed])
        self.comment(next_step.MERGE_LEFT + " origin/main: both rewrote "
                     "dispatch()", time="2026-12-01T22:00:00Z")
        self.assertEqual(self.decide()["action"], "none")
        self.comment("Keep main's dispatch().", time="2026-12-01T23:00:00Z")
        decision = self.decide()
        self.assertEqual(decision["action"], "fix")
        self.assertIn(owed, decision["also"])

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
        # An LGTM leaves it ready: one the owner made a draft since waits
        # for them too, and with no auto/ pull request open, work starts.
        self.pull()["draft"] = True
        self.assertTrue(self.decide()["reason"].startswith(
            "LGTM on the head: waits for the owner to merge"))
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

    def test_upgrade_closed_without_merging_is_not_taken_again(self):
        # The implementation agent closes an upgrade whose regression it
        # cannot fix; without this the next run would open it again.
        self.without_pull_request()
        upstream = {"behind": [
            {"name": "mimalloc", "current": "1c84276", "latest": "v3.7.2",
             "keywords": ["mimalloc"]},
            {"name": "llvm", "current": "23.1.7", "latest": "23.1.8",
             "keywords": ["llvm"]}]}
        closed = {"number": 150, "title": "Build: take mimalloc 3.7.2",
                  "head": {"ref": "auto/2026-12-05-mimalloc"}, "body": None,
                  "merged_at": None}
        self.responses[f"{BASE}/pulls?state=closed"] = [closed]
        decision = self.decide(upstream)
        self.assertEqual(decision["action"], "upgrade")
        self.assertEqual(decision["upgrade"]["name"], "llvm")
        self.assertIn("mimalloc v3.7.2 (closed unmerged in #150)",
                      decision["reason"])
        self.assertEqual(decision["upstream"][0]["rejected_by"], [150])
        # Nothing else is behind: an idea, not that upgrade again.
        del upstream["behind"][1]
        decision = self.decide(upstream)
        self.assertEqual(decision["action"], "implement")
        self.assertIn("#150", decision["reason"])
        # The version may be named only in the body.
        closed.update(title="Build: move mimalloc to its latest release",
                      body="Moves `third_party/mimalloc` to v3.7.2.")
        self.assertEqual(self.decide(upstream)["action"], "implement")
        # Not that release, a merged pull request, or another dependency:
        # the upgrade is still to do.
        for change in ({"body": "Moves mimalloc to v3.7.1."},
                       {"body": "Moves mimalloc to v13.7.2 and 3.7.20."},
                       {"merged_at": "2026-12-01T00:00:00Z"},
                       {"title": "Build: take googletest 3.7.2",
                        "head": {"ref": "auto/2026-12-05-googletest"}}):
            before = copy.deepcopy(closed)
            closed.update(change)
            decision = self.decide(upstream)
            self.assertEqual(decision["action"], "upgrade", change)
            self.assertEqual(decision["upgrade"]["rejected_by"], [])
            closed.clear()
            closed.update(before)

    def test_failed_upstream_checks_are_listed(self):
        self.without_pull_request()
        upstream = {"behind": [], "items": [
            {"name": "redis", "behind": False, "error": None},
            {"name": "llvm", "behind": None, "error": "gh api: not enabled"},
            {"name": "mimalloc", "behind": None, "error": "git: timeout"}]}
        decision = self.decide(upstream)
        self.assertEqual(decision["action"], "implement")
        self.assertEqual(decision["unchecked"], [
            {"name": "llvm", "error": "gh api: not enabled"},
            {"name": "mimalloc", "error": "git: timeout"}])
        self.assertIn("2 upstream checks failed (llvm, mimalloc)",
                      decision["reason"])
        del upstream["items"][2]
        self.assertIn("1 upstream check failed (llvm)",
                      self.decide(upstream)["reason"])
        # With a pull request open they are listed too.
        self.responses[f"{BASE}/pulls?state=open"] = [self.pull()]
        self.assertEqual(len(self.decide(upstream)["unchecked"]), 1)

    def test_unreadable_upstream_file_does_not_stop_the_decision(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = os.path.join(directory, "missing.json")
            broken = os.path.join(directory, "broken.json")
            other = os.path.join(directory, "other.json")
            with open(broken, "w") as file:
                file.write('{"behind": [')
            with open(other, "w") as file:
                file.write("[]")
            for path in (missing, broken, other):
                status, decision, _ = self.run_main("--upstream", path)
                self.assertEqual(status, 0, path)
                self.assertEqual(decision["action"], "final-check", path)
                self.assertIn(path, decision["upstream_error"])
                self.assertIn("could not be read", decision["reason"])

    def test_failure_to_decide_prints_a_decision_that_starts_nothing(self):
        # GitHub refuses: no traceback, the reason is its message.
        status, decision, errors = self.run_main(rest=FakeRest({}))
        self.assertEqual(status, 1)
        self.assertEqual(decision["action"], "none")
        self.assertIsNone(decision["pr"])
        self.assertTrue(decision["reason"].startswith("error: no fixture"))
        self.assertEqual(errors, "")
        # A response of an unexpected shape: the traceback goes to stderr.
        del self.pull()["head"]["sha"]
        status, decision, errors = self.run_main()
        self.assertEqual(status, 1)
        self.assertEqual(decision["action"], "none")
        self.assertTrue(decision["reason"].startswith("error: KeyError"))
        self.assertIn("Traceback", errors)

    def test_names_release(self):
        names = next_step.names_release
        self.assertTrue(names("take mimalloc 3.7.2", "v3.7.2"))
        self.assertTrue(names("llvm-23.1.8.", "23.1.8"))
        self.assertTrue(names("to v7", "v7"))
        self.assertFalse(names("3.7.20", "v3.7.2"))
        self.assertFalse(names("13.7.2", "v3.7.2"))
        self.assertFalse(names("3.7.2.1", "v3.7.2"))
        self.assertFalse(names("from 6 to 7.0.1", "v7"))
        self.assertFalse(names("anything", ""))

    def test_poster(self):
        self.assertEqual(next_step.poster("x", "github-actions[bot]"), "bot")
        self.assertEqual(next_step.poster("🔍 **Review agent** · ok", "a"),
                         "review")
        self.assertEqual(next_step.poster("[implementation agent] Hi", "a"),
                         "implementation")
        self.assertEqual(next_step.poster("Looks good", "a"), "owner")
        self.assertIsNone(next_step.poster("", "a"))


class OnlyDocsTest(unittest.TestCase):
    """scripts/only_docs_changed.sh, by which ci.yml skips every job but
    Quality and benchmark.yml skips measuring, as next_step.py calls it.
    Its "docs" are the paths nothing is built from: Markdown, LICENSE, and
    .claude/."""

    SCRIPT = os.path.join(next_step.ROOT, "scripts", "only_docs_changed.sh")

    def docs(self, *names):
        return next_step.only_docs(list(names), next_step.ROOT)

    def run_script(self, text):
        return subprocess.run([self.SCRIPT], input=text, text=True,
                              capture_output=True, check=False).returncode

    def test_automation_and_markdown_are_docs(self):
        # What #144 and #149, which change only the automation, touch.
        self.assertTrue(self.docs(
            ".claude/automation/next_step.py",
            ".claude/automation/next_step_test.py",
            ".claude/automation/testdata/pr123.json",
            ".claude/agents/auto-review.md",
            ".claude/skills/pre-pr-check/SKILL.md",
            "CLAUDE.md", "docs/development.md", "scripts/README.md",
            "LICENSE"))

    def test_scripts_workflows_and_sources_are_code(self):
        for path in ("scripts/format.sh", "scripts/measure/judge_benchmark.py",
                     "scripts/only_docs_changed.sh",
                     ".github/workflows/ci.yml",
                     ".github/workflows/benchmark.yml",
                     "server/db/db.cpp", "integration/commands/key_test.cpp",
                     "CMakeLists.txt", "CMakePresets.json", ".clang-tidy",
                     "third_party/mimalloc", ".agents/skills",
                     # Only the .claude directory at the root is docs.
                     ".claude", ".claude-old/run.py", "fuzz/.claude/fuzz.cpp"):
            with self.subTest(path=path):
                self.assertFalse(self.docs(path))
                self.assertFalse(self.docs(
                    ".claude/automation/next_step.py", path, "README.md"))

    def test_no_paths_are_code(self):
        self.assertFalse(self.docs())
        for text in ("", "\n", "\n\n"):
            with self.subTest(text=text):
                self.assertEqual(self.run_script(text), 1)

    def test_last_line_without_a_newline_counts(self):
        self.assertEqual(self.run_script("README.md"), 0)
        self.assertEqual(self.run_script("README.md\nserver/db/db.cpp"), 1)

    def test_built_code_is_code_outside_claude(self):
        # Outside .claude/, BUILT_CODE, which decides review rounds, is a
        # subset of the code CI runs its whole matrix for.
        for path in ("server/db/db.cpp", "utils/check.h", "fuzz/parser.cc",
                     "third_party/vendored.c", "containers/dict.hpp",
                     "CMakeLists.txt", "fuzz/CMakeLists.txt",
                     "CMakePresets.json", "cmake/warnings.cmake",
                     "third_party/mimalloc"):
            with self.subTest(path=path):
                self.assertTrue(next_step.BUILT_CODE.search(path))
                self.assertFalse(self.docs(path))
        # Under it nothing is built, so a source file there is docs, though
        # BUILT_CODE still gives its pull request three review rounds.
        self.assertTrue(next_step.BUILT_CODE.search(".claude/tools/probe.cpp"))
        self.assertTrue(self.docs(".claude/tools/probe.cpp"))


if __name__ == "__main__":
    unittest.main()

"""Both review slots run without write privileges. Only a fresh plan may post."""

import json
import os
import re
import shutil
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import claude_review as claude
import coordinator
import review_publish as review
import review_publish_test as fixtures
import review_step


class ReadOnlyTest(unittest.TestCase):
    def setUp(self):
        case = fixtures.PublicationTest()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.plan = dict(fixtures.plan(), loop="review")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.write(self.plan)

    def write(self, plan, step=fixtures.STEP, suffix=""):
        (self.folder / f"plan{suffix}.json").write_text(json.dumps(plan))
        (self.folder / f"decision{suffix}.json").write_text(json.dumps(step))

    def test_only_the_assigned_live_slot_and_plan(self):
        slot, digest, _, _ = claude.assignment(self.folder)
        self.assertEqual(slot, "1")
        self.write(dict(self.plan, slot=2), suffix="-2")
        with self.assertRaises(ValueError):
            claude.assignment(self.folder)
        self.write(dict(self.plan, agent="auto-fix", action="fix"))
        second = claude.assignment(self.folder)
        self.assertEqual(second[0], "2")
        self.assertNotEqual(second[1], digest)
        self.write(dict(self.plan, slot=2), dict(fixtures.STEP, round=2), "-2")
        self.assertNotEqual(claude.assignment(self.folder)[1], second[1])

    def test_never_routes_other_roles_or_a_stale_decision(self):
        for change in (dict(mode="dry-run"),
                       dict(agent="auto-fix"), dict(agent=None)):
            self.write(dict(self.plan, **change))
            self.assertIsNone(claude.assignment(self.folder))
        for change in (dict(loop="research"), dict(provider="unknown"),
                       dict(head="0" * 40), dict(pr=99), dict(ref="feature"),
                       dict(action="fix")):
            self.write(dict(self.plan, **change))
            with self.assertRaises(ValueError):
                claude.assignment(self.folder)

    def test_preparation_materializes_only_data(self):
        into = self.folder / "input"
        with patch.object(coordinator, "next_decision", return_value=(fixtures.STEP, False)), \
                patch.object(claude.subprocess, "check_output", return_value=b"+example") as git:
            claude.prepare(self.case.rest, self.plan, fixtures.STEP, into)
            self.assertIn("--no-textconv", git.call_args.args[0])
            self.assertIn("--no-ext-diff", git.call_args.args[0])
            self.assertEqual((into / "changes.diff").read_bytes(), b"+example")
            self.assertEqual(review.digest((into / "context.json").read_text()),
                             os.environ["SNAPSHOT"])
            # --numstat marks a binary file "-"; the diff's text decides
            # nothing, so a change that mentions "Binary files" is reviewed.
            def git_output(diff, numstat):
                return lambda command: numstat if "--numstat" in command else diff
            for diff, numstat in ((b"", b""),
                                  (b"+example", b"-\t-\tlogo.png\n")):
                git.side_effect = git_output(diff, numstat)
                with self.assertRaises(ValueError):
                    claude.prepare(self.case.rest, self.plan, fixtures.STEP, into)
            mentions = b'+    if b"Binary files " in diff:'
            git.side_effect = git_output(mentions, b"1\t0\tclaude_review.py\n")
            shutil.rmtree(into)
            claude.prepare(self.case.rest, self.plan, fixtures.STEP, into)
            self.assertEqual((into / "changes.diff").read_bytes(), mentions)
        self.case.writer.send.assert_not_called()

    def test_evidence_for_what_a_read_only_reviewer_cannot_run(self):
        # A reviewed head, a fix after it, then a merge of a newer main.
        os.chdir(self.folder)
        self.addCleanup(os.chdir, HERE)
        env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                         GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
                         GIT_AUTHOR_EMAIL="t@example.invalid",
                         GIT_COMMITTER_NAME="t",
                         GIT_COMMITTER_EMAIL="t@example.invalid")
        env.start()
        self.addCleanup(env.stop)

        def git(*args):
            return claude.subprocess.check_output(["git", *args]).decode().strip()

        def commit(name, text):
            Path(name).write_text(text)
            git("add", name)
            git("commit", "-qm", name)
            return git("rev-parse", "HEAD")
        git("init", "-q", "-b", "main")
        main = commit("base.txt", "base\n")
        git("checkout", "-qb", "auto/x")
        reviewed = commit("feature.txt", "first\n")
        commit("feature.txt", "fixed\n")
        git("checkout", "-q", "main")
        newer = commit("other.txt", "main moved\n")
        git("checkout", "-q", "auto/x")
        git("merge", "-q", "--no-edit", newer)
        head = git("rev-parse", "HEAD")
        tag = f"🔍 **Review agent** · round 1 of 3 · head {reviewed[:7]}"
        context = json.dumps({"pulls/{}/reviews": [{"body": tag + "\nPoints."}]})
        rest = Mock()
        rest.get_all.return_value = [
            {"name": claude.COMPATIBILITY_CHECK, "status": "completed",
             "conclusion": "success", "html_url": "u"}]
        into = self.folder / "evidence"
        into.mkdir()
        # The plan's main is main's tip, which the merge brought in.
        claude.evidence(rest, dict(head=head, main=newer), context, into)
        self.assertIn(f"commits/{head}/check-runs", rest.get_all.call_args.args[0])
        checks = json.loads((into / "checks.json").read_text())
        self.assertEqual(checks[0]["conclusion"], "success")
        since = (into / "since-review.diff").read_text()
        self.assertIn("+fixed", since)
        self.assertNotIn("main moved", since)
        self.assertNotIn("+first", since)
        self.assertTrue((into / "merges.diff").exists())
        # A round of the design review agent, on a pull request that has code
        # by now, counts as well.
        design = f"🧭 **Design review agent** · round 1 of 3 · head {reviewed[:7]}"
        self.assertEqual(claude.last_reviewed(json.dumps(
            {"pulls/{}/reviews": [{"body": design + "\nPoints."}]})), reviewed)
        # Nothing reviewed yet, or the same head: the checks alone.
        again = self.folder / "again"
        again.mkdir()
        claude.evidence(rest, dict(head=head, main=newer), json.dumps({}), again)
        self.assertEqual(sorted(p.name for p in again.iterdir()), ["checks.json"])

    def post(self, step=fixtures.STEP, result=None):
        with patch.object(coordinator, "next_decision", return_value=(step, False)):
            return review.publish(self.case.rest, self.case.writer, self.plan,
                                  fixtures.STEP, result or self.case.clean)

    def test_missing_publisher_token_blocks_review(self):
        with patch.dict(os.environ, REVIEW_PUBLISH_TOKEN=""), self.assertRaises(ValueError):
            self.post()
        self.case.writer.send.assert_not_called()

    def test_rechecks_context_head_gates_and_report(self):
        with patch.dict(os.environ, REVIEW_PUBLISH_TOKEN="review"):
            for change in (dict(open_threads=1), dict(head="0"*40), dict(round=2),
                           dict(ci={"state": "failure"}), dict(action="fix")):
                with self.assertRaises(ValueError):
                    self.post(dict(fixtures.STEP, **change))
            for change in (dict(pr=42), dict(verdict="blocked"), dict(body="<!--x-->"),
                           dict(verdict="changes"), dict(body="- **must-fix** a:1 issue")):
                with self.assertRaises(ValueError):
                    self.post(result=dict(self.case.clean, **change))
            with patch.dict(self.case.pull, body="edited"), self.assertRaises(ValueError):
                self.post()
        self.case.writer.send.assert_not_called()

    def test_comment_only_and_no_approval_on_a_changed_judge(self):
        with patch.dict(os.environ, REVIEW_PUBLISH_TOKEN="review"):
            self.assertTrue(self.post()["done"])
            self.assertEqual(os.environ["GH_TOKEN"], "review")
        body = self.case.writer.send.call_args_list[0].args[2]
        self.assertEqual((body["event"], body["commit_id"]), ("COMMENT", fixtures.HEAD))
        self.assertIn("Claude review", body["body"])
        step = dict(fixtures.STEP, approvable=False, judge_changed=True)
        text, comment = review.render(step, self.case.pull, self.case.clean)
        self.assertIsNone(comment)
        self.assertTrue(review_step._FINAL.match(text.splitlines()[0]))
        self.assertIn("not ready", text)
        self.assertNotIn("LGTM", text)

    def test_a_judge_change_final_check_accounts_for_open_body_points(self):
        # Leaving a judge change to the owner is a clean verdict too, so it
        # says what became of each earlier body point, as an LGTM would.
        prior = dict(id=51, user=dict(login="claude[bot]"), author_association="NONE",
                     body="🔍 **Review agent** · round 1 of 3 · head 1234567\n"
                          "- **must-fix** f:1 Bad result.")
        self.case.rest.get_all.side_effect = (
            lambda path: [prior] if path.endswith("/reviews") else [])
        step = dict(fixtures.STEP, approvable=False, judge_changed=True)
        os.environ["SNAPSHOT"] = review.digest(review.snapshot(
            self.case.rest, self.case.pull, step))
        with patch.dict(os.environ, REVIEW_PUBLISH_TOKEN="review"), \
                patch.object(coordinator, "next_decision", return_value=(step, False)):
            with self.assertRaises(ValueError):
                review.publish(self.case.rest, self.case.writer, self.plan, step,
                               self.case.clean)
        self.case.writer.send.assert_not_called()

    def test_a_plan_that_moved_gets_no_reviewer_and_fails_nothing(self):
        # A push between next_step.py and the pull request read: Decide goes
        # on, and the next run plans again.
        self.write(dict(self.plan, head="0" * 40))
        outputs = self.route(READ_ONLY_REVIEWS="true")
        self.assertIn("review_mode=none\n", outputs)
        self.assertNotIn("review_slot", outputs)

    def route(self, **environment):
        out = self.folder / "out"
        out.unlink(missing_ok=True)
        with patch.dict(os.environ, GITHUB_OUTPUT=str(out), **environment), \
                patch("sys.argv", ["claude_review.py", "route", str(self.folder)]):
            claude.main()
        return out.read_text() if out.exists() else ""

    def test_a_phases_reviewer_is_told_of_its_design(self):
        os.chdir(self.folder)
        self.addCleanup(os.chdir, HERE)
        Path("review-input").mkdir()
        for branch, told in (("auto/phase-pub-sub-2-7", True),
                             ("auto/new", False)):
            Path("review-input/context.json").write_text(json.dumps(
                {"step": dict(fixtures.STEP, branch=branch)}))
            out = self.folder / "prompt"
            out.unlink(missing_ok=True)
            with patch.dict(os.environ, GITHUB_OUTPUT=str(out)), \
                    patch("sys.argv", ["claude_review.py", "prompt"]):
                claude.main()
            text = out.read_text()
            self.assertIn(claude.PROMPT, text)
            self.assertEqual(coordinator.PHASE_REVIEW in text, told)
            schema = json.loads(re.search(r"^schema=(.*)$", text, re.M)[1])
            self.assertEqual(schema["required"],
                             ["verdict", "body", "threads"])
            self.assertEqual(
                "owner" in schema["properties"]["verdict"]["enum"], told)

    def test_read_only_reviews_wait_for_the_owners_switch(self):
        # Until the owner sets READ_ONLY_REVIEWS (with REVIEW_PUBLISH_TOKEN),
        # the review agent runs as an agent job, so merging this breaks no
        # review.
        with patch.dict(os.environ):
            os.environ.pop("READ_ONLY_REVIEWS", None)
            outputs = self.route()
        self.assertEqual(outputs, "review_mode=agent\n")
        outputs = self.route(READ_ONLY_REVIEWS="true")
        self.assertIn("review_mode=read-only\n", outputs)
        self.assertIn("review_slot=1\n", outputs)
        workflow = (Path(coordinator.ROOT) /
                    ".github/workflows/automation.yml").read_text()
        self.assertIn("READ_ONLY_REVIEWS: $" + "{{ vars.READ_ONLY_REVIEWS }}", workflow)
        self.assertEqual(workflow.count(
            "== 'auto-review' && needs.decide.outputs.review_mode == 'agent'"), 2)

    def test_the_publisher_mentions_no_one(self):
        text = "Thanks @someone, see `@kept`, mail a@b.example, @@x"
        self.assertEqual(review.review_threads.quiet(text),
                         "Thanks `@someone`, see `@kept`, mail a@b.example, @@x")
        body = review.render(fixtures.STEP, self.case.pull,
                             dict(self.case.clean, body="Checked with @octocat."))[0]
        self.assertIn("`@octocat`", body)

    def test_preflight_errors_trigger_the_normal_retry_hold(self):
        attempts = []
        for _ in range(3):
            outcome = coordinator.classify(self.plan, "failure", False, self.plan["key"], ran=False)
            self.assertEqual(outcome, "failure")
            attempts.append(dict(self.plan, outcome=outcome))
        self.assertTrue(fixtures.plan(log=attempts)["needs_owner"])

    def test_cannot_ship_an_empty_finding_or_defer_a_blocker(self):
        for result in (dict(verdict="changes", body="- **must-fix**"),
                       dict(verdict="clean", body="**Round 1, checked**\n"
                            "- Must-fix 1: left for the owner")):
            with self.assertRaises(ValueError):
                review.render(fixtures.STEP, self.case.pull, result)

    def test_publisher_rejects_replays_and_untrusted_artifacts(self):
        env = dict(REVIEW_HASH=claude.assignment(self.folder)[1],
                   GITHUB_REPOSITORY=review.REPO, GITHUB_REF="refs/heads/main",
                   GITHUB_RUN_ATTEMPT="1", ANSWER=json.dumps(self.case.clean))
        with patch.object(review, "publish") as publish, \
                patch.object(sys, "argv", ["review", "publish", str(self.folder)]):
            for change in (dict(REVIEW_HASH="tampered"), dict(GITHUB_RUN_ATTEMPT="2"),
                           dict(GITHUB_REPOSITORY="fork"), dict(GITHUB_REF="refs/heads/dev")):
                with patch.dict(os.environ, {**env, **change}), self.assertRaises(ValueError):
                    claude.main()
            publish.assert_not_called()

    def test_workflow_boundaries_and_accounting(self):
        workflow = (Path(coordinator.ROOT) / ".github/workflows/automation.yml").read_text()
        model, post = workflow.split("\n  reviewer:\n")[1].split("\n  review_post:\n")
        post = post.split("\n  record:\n")[0]
        for job in (model, post):
            self.assertNotIn(": write", job)
            self.assertIn("persist-credentials: false", job)
            self.assertIn("github.run_attempt == 1", job)
        for token in ("PUBLISH_TOKEN", "id-token", "CLAUDE_BRANCH", "permission-mode auto"):
            self.assertNotIn(token, model)
        for rule in ("--tools \"Read,Grep,Glob\"", "--permission-mode dontAsk",
                     "--strict-mcp-config", "github_token: ${{ github.token }}",
                     "contents: read", "'transcript-2' || 'transcript'"):
            self.assertIn(rule, model)
        self.assertNotIn("claude-code-action", post)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", post)
        self.assertIn("needs.review_input.outputs.snapshot", post)
        self.assertIn("REVIEW_PUBLISH_TOKEN:", post)
        self.assertIn('["auto-research", "auto-design", '
                      '"auto-design-review", "auto-improve", "auto-fix", '
                      '"smoke"]', workflow)
        self.assertIn('["auto-fix", "auto-design", "auto-design-review", '
                      '"auto-improve"]\'), needs.decide.outputs.agent_2)',
                      workflow)
        record = workflow.split("\n  record:\n")[1]
        self.assertIn("agent_2, review_input, reviewer, review_post", record)
        self.assertEqual(record.count("needs.review_input.result != 'success'"), 2)
        for slot in ("1", "2"):
            self.assertEqual(record.count(f"review_slot == '{slot}'"), 5)

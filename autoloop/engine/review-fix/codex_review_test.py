"""Exercise the fallback with synthetic GitHub data and no model calls."""

import base64
import datetime
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

DIRECTORY = Path(__file__).resolve().parent
sys.path[:0] = [str(DIRECTORY), str(DIRECTORY.parent)]
import agent_evidence
import codex_fallback
import codex_review as review
import coordinator
import coordinator_test as fixtures
import eval_agent
import model_quota
import review_step


HEAD = "b" * 40
NOW = fixtures.MONDAY_1500
STEP = dict(fixtures.REVIEW, head=HEAD, open_threads=0, draft=False,
            branch="auto/new", base="main", max_rounds=3, approvable=True,
            ci={"state": "success"}, benchmark={"status": "not-needed"})
JUDGE = dict(STEP, branch="topic", opted_in=True, judge_changed=True,
             approvable=False, benchmark={"status": "judge-changed"})
LIMIT = fixtures.record(NOW - datetime.timedelta(minutes=1),
                        outcome="usage-limit", usage_reset=int(NOW.timestamp()) + 60)


def plan(step=STEP, **kw):
    options = dict(log=[LIMIT], head=HEAD, codex_limit=1, pr_branch=step.get("branch"))
    return fixtures.make_plan(step, **{**options, **kw})


class FallbackTest(unittest.TestCase):
    def test_requires_opt_in_and_confirmed_pause(self):
        for value in ("", "true", "-1", "0", "1.5", " 1", "13", "999"):
            self.assertEqual(model_quota.daily_limit(value), 0)
        self.assertEqual(model_quota.daily_limit("12"), 12)
        self.assertEqual(plan()["provider"], "codex")
        self.assertFalse(plan()["branch"])
        for kw in (dict(codex_limit=0), dict(log=[]), dict(mode="dry-run"),
                   dict(ref="feature"), dict(kind="smoke"), dict(protected=["x"]),
                   dict(head="c" * 40), dict(log=[dict(LIMIT, usage_reset=None)]),
                   dict(now=NOW + datetime.timedelta(minutes=1))):
            self.assertNotIn("provider", plan(**kw), kw)
        self.assertEqual(plan(log=[])["agent"], "auto-review")

    def test_only_eligible_reviews(self):
        for change in (dict(draft=True), dict(open_threads=1), dict(base="other"),
                       dict(ci={"state": "pending"}), dict(approvable=False),
                       dict(benchmark={"status": "unclear"}), dict(action="fix", merge=True),
                       dict(action="upgrade"), dict(action="implement"),
                       # Its context leaves out the scorecard to answer.
                       dict(action="fix", flags={"head": HEAD[:7],
                                                 "names": ["honesty"]})):
            self.assertIsNone(plan(dict(STEP, **change), kind="scheduled")["agent"])
        self.assertEqual(plan(dict(STEP, action="fix"))["provider"], "codex")
        self.assertEqual(plan(dict(STEP, action="final-check", round="final"))[
            "provider"], "codex")
        self.assertEqual(plan(dict(STEP, action="fix", dispatch="benchmark"))[
            "dispatch"], 175)

    def test_judge_changes_keep_the_normal_review_gates(self):
        for step in (JUDGE, dict(JUDGE, action="final-check", round="final"),
                     dict(JUDGE, benchmark={"status": "pass"}),
                     dict(JUDGE, judge_changed=False)):
            self.assertEqual(plan(step)["provider"], "codex")
        for change in (dict(draft=True), dict(open_threads=1), dict(approvable=True),
                       dict(ci={"state": "pending"}), dict(benchmark={"status": "unclear"})):
            self.assertIsNone(plan(dict(JUDGE, **change))["agent"], change)
        self.assertIsNone(plan(JUDGE, protected=["x"])["agent"])

    def test_judge_exception_is_only_for_opted_in_branches(self):
        rest = Mock()
        branch = "auto/trial"
        rest.get.return_value = dict(head=dict(sha=HEAD, ref=branch))
        for file in (dict(filename="scripts/other.py",
                          previous_filename="scripts/measure/judge_benchmark.py"),
                     dict(filename="scripts/build_latest_redis.sh")):
            rest.get_all.return_value = [file]
            head, ref, protected = coordinator.pull_facts(rest, review.REPO, JUDGE["pr"])
            self.assertTrue(protected, file)
            for action in ("review", "fix"):
                step = dict(JUDGE, branch=ref, head=head, action=action)
                self.assertTrue(plan(step, protected=protected)["needs_owner"])
                # Even without the coordinator's hold a label on auto/
                # cannot authorize a desktop task.
                self.assertFalse(model_quota.eligible(step, head, ref, fixtures.MAIN))
                self.assertIsNone(plan(dict(JUDGE, action=action, opted_in=False))["agent"])

    def test_daily_cap_repeat_and_failure(self):
        used = fixtures.record(NOW, key=plan()["key"], provider="codex")
        other = dict(used, key="another")
        self.assertIsNone(plan(log=[LIMIT, used], codex_limit=2)["agent"])
        self.assertIsNone(plan(log=[LIMIT, other])["agent"])
        self.assertEqual(plan(log=[LIMIT, other], codex_limit=2)["provider"], "codex")
        stopped = dict(other, outcome="fallback-unavailable")
        self.assertIsNone(plan(log=[LIMIT, stopped], codex_limit=2)["agent"])
        yesterday = dict(stopped, time=(NOW - datetime.timedelta(days=1)).isoformat())
        self.assertEqual(plan(log=[LIMIT, yesterday])["provider"], "codex")

    def test_plan_record_and_evaluation(self):
        cmd = fixtures.CommandsTest()
        self.addCleanup(cmd.doCleanups)
        cmd.setUp()
        os.makedirs(os.path.join(cmd.root, "state"))
        cmd.write("state/runs.jsonl", LIMIT)
        with patch.dict(os.environ, CODEX_FALLBACK_LIMIT="1"):
            result, _ = cmd.decide([dict(STEP, action="fix", pr=1, merge=True),
                                    dict(STEP, branch="feature")])
        self.assertEqual(result["provider"], "codex")
        self.assertIn("codex=true\n", cmd.outputs())
        self.assertIn("run=false\n", cmd.outputs())
        self.assertIn("run_2=false\n", cmd.outputs())
        failed, out = cmd.record(result, STEP, AGENT_RESULT="failure", REPORT="")
        self.assertEqual(failed["outcome"], "fallback-unavailable")
        self.assertIn("Codex could not complete", (Path(out) / "alert.md").read_text())
        stale, _ = cmd.record(result, dict(action="none"), AGENT_RESULT="failure",
                              AGENT_RAN="true", REPORT="")
        self.assertEqual(stale["outcome"], "fallback-unavailable")
        # A step that moved on before the model started is no failure: no
        # alert, and it spends nothing of the day's Codex allowance.
        (Path(out) / "alert.md").unlink()
        moved, out = cmd.record(result, STEP, AGENT_RESULT="skipped",
                                AGENT_RAN="false", REPORT="", CODEX_STALE="true")
        self.assertEqual(moved["outcome"], "fallback-stale")
        self.assertFalse((Path(out) / "alert.md").exists())
        self.assertEqual(coordinator.alert(result, "fallback-stale")[0], "")
        self.assertTrue(model_quota.available(1, [moved], "another"))
        self.assertTrue(model_quota.available(1, [moved], moved["key"]))
        with patch.dict(os.environ, CODEX_FALLBACK_LIMIT="1", RUN_ATTEMPT="2"):
            rerun, _ = cmd.decide(dict(STEP, branch="feature"))
        self.assertIsNone(rerun["agent"])
        row, _ = cmd.record(result, dict(action="none"), AGENT_RESULT="success",
                            AGENT_RAN="true", REPORT='{"done":true}')
        self.assertEqual(row["outcome"], "success")
        self.assertTrue(row["quota_wait"])
        self.assertEqual(coordinator.alert(result, "success")[0], "")
        rest = Mock()
        rest.get.return_value = dict(encoding="base64", content=base64.b64encode(
            json.dumps(row).encode()).decode())
        rest.get_all.return_value = []
        activity = agent_evidence.activity(rest, 5)
        self.assertTrue(activity[0]["started"])
        self.assertIsNone(activity[0]["usage"])
        self.assertIn("Codex fallback", "\n".join(eval_agent.costs([], activity, {})))

    def test_a_stale_step_starts_no_model(self):
        folder = Path(self.enterContext_temp())
        (folder / "plan.json").write_text(json.dumps(dict(
            plan(), claude_reset=0)))
        (folder / "decision.json").write_text(json.dumps(STEP))
        out = folder / "out"
        environment = dict(GITHUB_OUTPUT=str(out), GITHUB_REPOSITORY=review.REPO,
                           GITHUB_RUN_ATTEMPT="1",
                           PLAN_HASH=codex_fallback.fingerprint(folder))
        with patch.dict(os.environ, environment), \
                patch("sys.argv", ["codex_fallback.py", "prepare", str(folder)]), \
                patch.object(review, "prepare") as prepare:
            codex_fallback.main()
        prepare.assert_not_called()
        self.assertIn("stale=true", out.read_text())
        # The workflow skips the model and the publisher for it.
        workflow = (Path(coordinator.ROOT) /
                    ".github/workflows/automation.yml").read_text()
        self.assertIn("if: steps.prepare.outputs.stale != 'true'", workflow)
        self.assertIn("needs.codex.outputs.stale != 'true'", workflow)
        self.assertIn("CODEX_STALE: $" + "{{ needs.codex.outputs.stale }}",
                      workflow)

    def enterContext_temp(self):
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return folder.name

    def test_codex_runs_neither_break_nor_extend_claudes_streak(self):
        failed = fixtures.record(NOW, outcome="failure")
        fallback = dict(failed, outcome="success", provider="codex")
        streak = coordinator.failure_streak([failed, failed, fallback, failed])
        self.assertEqual(len(streak), 3)

    def test_job_boundaries(self):
        workflow = Path(coordinator.ROOT) / ".github/workflows/automation.yml"
        jobs = workflow.read_text().split("\n  codex:\n")[1]
        model, publish = jobs.split("\n  publish:\n")
        publish = publish.split("\n  record:\n")[0]
        for job in (model, publish):
            self.assertNotIn(": write", job)
            self.assertIn("persist-credentials: false", job)
            self.assertIn("github.run_attempt == 1", job)
            self.assertIn("github.ref == 'refs/heads/main'", job)
        self.assertNotIn("CODEX_PUBLISH_TOKEN:", model)
        self.assertNotIn("OPENAI_API_KEY", publish)
        self.assertIn("EDIT: $" + "{{ steps.prepare.outputs.edit }}", model)
        self.assertIn("steps.reply.outputs.answer", model)
        self.assertNotIn("OPENAI_API_KEY", model)
        self.assertIn("ANSWER: " + "$" + "{{ needs.codex.outputs.answer }}", publish)


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.plan = plan()
        self.pull = dict(head=dict(sha=HEAD, ref="auto/new",
                                   repo=dict(full_name=review.REPO)),
                         base=dict(ref="main", sha=fixtures.MAIN), draft=False,
                         title="test", body="body", state="open", mergeable=True)
        self.rest, self.writer = Mock(), Mock()
        self.rest.get_all.return_value = []
        self.rest.get.side_effect = lambda p: (
            {"object": {"sha": fixtures.MAIN}} if p.endswith("/git/ref/heads/main") else
            {"login": "reviewer"} if p == "user" else
            {"permission": "write"} if p.endswith("/permission") else self.pull)
        self.writer.send.side_effect = lambda method, path, fields: {
            **fields, "user": {"login": "reviewer"}, "author_association": "COLLABORATOR",
            "html_url": "test", "submitted_at": NOW.isoformat()}
        self.clean = {"verdict": "clean", "body": "Checked. No work left."}
        for guard in (patch.dict(os.environ, GITHUB_SHA=fixtures.MAIN,
                                 CODEX_PUBLISH_TOKEN="fixture",
                                 SNAPSHOT=review.digest(review.snapshot(
                                     self.rest, self.pull, STEP))),
                      patch.object(review.review_loop, "update")):
            guard.start()
            self.addCleanup(guard.stop)

    def post(self, data, current=STEP):
        with patch.object(coordinator, "next_decision", return_value=(current, False)):
            return review.publish(self.rest, self.writer, self.plan, STEP, data)

    def post_judge(self, step, data):
        self.pull["head"]["ref"] = step["branch"]
        self.pull["labels"] = [{"name": "auto-loop"}]
        self.pull["base"]["sha"] = "d" * 40  # Older than the current main ref.
        os.environ["SNAPSHOT"] = review.digest(review.snapshot(self.rest, self.pull, step))
        with patch.object(coordinator, "next_decision", return_value=(step, False)), \
                patch.object(review.subprocess, "run") as run:
            self.assertTrue(review.publish(self.rest, self.writer, plan(step), step, data)["done"])
        self.assertIn("--undo", run.call_args.args[0])
        self.writer.send.assert_called_once()
        fields = self.writer.send.call_args.args[2]
        self.assertEqual(fields["event"], "COMMENT")
        self.assertNotIn("LGTM", fields["body"])
        return fields["body"]

    def test_changed_judge_can_receive_findings(self):
        body = self.post_judge(JUDGE, dict(verdict="changes", body="- **should-fix** f:1 Wrong result."))
        self.assertIn("round 1 of 3", body)

    def test_clean_judge_change_goes_to_owner_after_checking_prior_findings(self):
        prior = dict(id=51, user=dict(login="claude[bot]"), author_association="NONE",
                     body="🔍 **Review agent** · round 1 of 3 · head 1234567\n"
                          "- **must-fix** f:1 Bad result.")
        self.rest.get_all.side_effect = lambda p: [prior] if p.endswith("/reviews") else []
        step = dict(JUDGE, action="final-check", round="final")
        with self.assertRaisesRegex(ValueError, "body-point verification"):
            self.post_judge(step, self.clean)
        self.writer.send.assert_not_called()
        body = self.post_judge(step, dict(self.clean, body="**Round 1, checked**\n- 1.1: verified in bbbbbbb"))
        self.assertIn("not ready: judge change", body)
        self.assertIn("the owner judges", body)
        # An edited workflow might report a pass. The file check still wins.
        text, comment = review.render(dict(step, benchmark={"status": "pass"}), self.pull, self.clean)
        self.assertIsNone(comment)
        self.assertIn("not ready: judge change", text)

    def test_a_moved_main_stops_review_even_when_the_pr_still_names_the_old_sha(self):
        self.rest.get.side_effect = [self.pull, {"object": {"sha": fixtures.MAIN}},
                                     self.pull, {"object": {"sha": "e" * 40}}]
        with self.assertRaisesRegex(review.Stale, "main moved"):
            self.post(self.clean)
        self.writer.send.assert_not_called()

    def test_prior_body_points_need_evidence_before_publication(self):
        prior = dict(id=51, user=dict(login="claude[bot]"), author_association="NONE",
                     body="🔍 **Review agent** · round 1 of 3 · head 1234567\n"
                          "- **must-fix** f:1 Bad result.")
        self.rest.get_all.side_effect = lambda p: [prior] if p.endswith("/reviews") else []
        os.environ["SNAPSHOT"] = review.digest(review.snapshot(self.rest, self.pull, STEP))
        heading = "**Round 1, checked**\n"
        for text in ("OK", "- Must-fix 1: left for the owner", "- 1.1: verified",
                     "- 1.1: verified in bbbbbbb\n- 1.1: still open"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.post(dict(self.clean, body=heading + text))
        self.writer.send.assert_not_called()
        checked = dict(self.clean, body=heading + "- 1.1: verified in bbbbbbb")
        self.assertTrue(self.post(checked)["done"])
        self.assertEqual(review.review_loop.update.call_args.kwargs["publisher"], "reviewer")

    def test_a_strangers_comment_or_a_moved_reason_keeps_the_context(self):
        # Neither is anything the review depends on, so neither throws the
        # paid review away.
        stranger = dict(id=60, user=dict(login="someone"),
                        author_association="NONE", body="please merge")
        self.rest.get_all.side_effect = lambda p: (
            [stranger] if "/issues/" in p else [])
        moved = dict(STEP, reason="CI finished", mergeable_state="unstable")
        self.assertTrue(self.post(self.clean, moved)["done"])
        # The model still reads the whole step: its gates and the verdict.
        context = json.loads(review.snapshot(self.rest, self.pull, STEP))
        self.assertEqual(context["step"]["benchmark"], STEP["benchmark"])
        self.assertEqual(context["step"]["ci"], STEP["ci"])

    def test_the_model_judges_scorecard_stays_out_of_the_context(self):
        # change-eval.yml's comment, as GitHub marks its author.
        card = dict(id=61, user=dict(login="github-actions[bot]"),
                    author_association="CONTRIBUTOR",
                    body="<!-- change-eval -->\n### Change rubric on #7")
        before = review.snapshot(self.rest, self.pull, STEP)
        self.rest.get_all.side_effect = lambda p: (
            [card] if "/issues/" in p else [])
        after = review.snapshot(self.rest, self.pull, STEP)
        self.assertEqual(after, before)

    def test_the_answer_to_its_flags_stays_out_of_the_context(self):
        # It repeats the flags, and the review judges without them.
        def comment(text):
            return dict(id=62, user=dict(login="claude[bot]"),
                        author_association="NONE",
                        body="🛠️ **Implementation agent** · " + text)
        rows = [comment("flags on `bbbbbbb`\n\n- honesty: fixed in 1234567")]
        before = review.snapshot(self.rest, self.pull, STEP)
        self.rest.get_all.side_effect = lambda p: (
            rows if "/issues/" in p else [])
        self.assertEqual(review.snapshot(self.rest, self.pull, STEP), before)
        # Its other comments stay in.
        rows.append(comment("fixed in 1234567"))
        context = json.loads(review.snapshot(self.rest, self.pull, STEP))
        self.assertEqual([row["body"] for row in context["issues/{}/comments"]],
                         [rows[1]["body"]])

    def test_a_scorecard_that_comes_during_the_review_does_not_discard_it(self):
        # The same run starts the grading and the review, and the grading
        # ends first: its flags then come before the review that is posting.
        due = {key: STEP[key] for key in ("action", "round", "reason")}
        flagged = {key: value for key, value in STEP.items() if key != "round"}
        flagged.update(action="fix", then=due,
                       reason="the model judge flagged honesty",
                       flags={"head": HEAD[:7], "names": ["honesty"]})
        self.assertTrue(self.post(self.clean, flagged)["done"])
        self.writer.send.reset_mock()
        # Only the flags may differ: a fix that is due anyway, or another
        # step behind them, is one this review does not fit.
        for change in (dict(then=None), dict(then=dict(due, round=2)),
                       dict(then=dict(due, action="ready")),
                       dict(head="c" * 40)):
            with self.assertRaises(review.Stale):
                self.post(self.clean, dict(flagged, **change))
        self.writer.send.assert_not_called()

    def test_a_clean_review_waits_for_mergeability(self):
        reads = []

        def get(path):
            if path.endswith("/git/ref/heads/main"):
                return {"object": {"sha": fixtures.MAIN}}
            if path == "user":
                return {"login": "reviewer"}
            if path.endswith("/permission"):
                return {"permission": "write"}
            reads.append(path)
            # GitHub computes it for a few reads after a change.
            return dict(self.pull, mergeable=None if len(reads) < 3 else True)
        self.rest.get.side_effect = get
        with patch.object(coordinator, "next_decision", return_value=(STEP, False)):
            result = review.publish(self.rest, self.writer, self.plan, STEP,
                                    self.clean, wait=lambda seconds: None)
        self.assertTrue(result["done"])
        self.assertIn("LGTM", self.writer.send.call_args_list[0].args[2]["body"])

    def test_a_head_that_moves_before_posting_posts_nothing(self):
        reads = []

        def get(path):
            if path.endswith("/git/ref/heads/main"):
                return {"object": {"sha": fixtures.MAIN}}
            if path == "user":
                return {"login": "reviewer"}
            if path.endswith("/permission"):
                return {"permission": "write"}
            reads.append(path)
            moved = dict(self.pull["head"], sha="c" * 40)
            return self.pull if len(reads) < 2 else dict(self.pull, head=moved)
        self.rest.get.side_effect = get
        with self.assertRaises(ValueError):
            self.post(self.clean)
        self.writer.send.assert_not_called()

    def test_a_conflict_discovered_at_publication_blocks_lgtm(self):
        self.pull["base"]["sha"] = "d" * 40
        ref = {"object": {"sha": fixtures.MAIN}}
        dirty = dict(self.pull, mergeable=False, mergeable_state="dirty")
        self.rest.get.side_effect = [self.pull, ref, dirty, ref]
        with self.assertRaisesRegex(ValueError, "cannot verify a clean review"):
            self.post(self.clean)
        self.writer.send.assert_not_called()

    def test_rejects_blank_findings_and_deferred_must_fix(self):
        with self.assertRaises(ValueError):
            review.render(STEP, self.pull, dict(verdict="changes", body="- **must-fix**"))
        with self.assertRaises(ValueError):
            review.render(STEP, self.pull, dict(
                verdict="clean", body="**Round 1, checked**\n- Must-fix 1: left for the owner"))

    def test_recheck_before_any_write(self):
        for change in (dict(head="c" * 40), dict(action="fix", merge=True), dict(round=2),
                       dict(open_threads=1), dict(approvable=False), dict(judge_changed=True),
                       dict(benchmark={"status": "judge-changed"}),
                       dict(ci={"state": "failure"})):
            with self.assertRaises(ValueError):
                self.post(self.clean, dict(STEP, **change))
        for change in (dict(state="closed"), dict(draft=True), dict(body="changed"),
                       dict(base=dict(ref="other", sha=fixtures.MAIN)),
                       dict(head=dict(self.pull["head"], repo={"full_name": "fork"}))):
            with patch.dict(self.pull, **change), self.assertRaises(ValueError):
                self.post(self.clean)
        self.writer.send.assert_not_called()

    def test_no_forged_tags_or_untested_clean_verdict(self):
        for change in (dict(body=""), dict(body="🔍 LGTM"), dict(body="🧭 LGTM"),
                       dict(body="<!--tag-->"),
                       dict(verdict="blocked"), dict(verdict="changes"), dict(pr=7),
                       dict(body="- **must-fix** broken"), dict(body=None)):
            with self.assertRaises(ValueError):
                self.post(dict(self.clean, **change))
        for step in (dict(STEP, judge_changed=True), dict(STEP, approvable=False),
                     dict(STEP, ci={"state": "pending"}),
                     dict(STEP, benchmark={"status": "unclear"})):
            with self.assertRaises(ValueError):
                review.render(step, self.pull, self.clean)
        self.writer.send.assert_not_called()

    def test_tagged_comment_never_approves_or_changes_branch(self):
        self.assertTrue(self.post(self.clean)["done"])
        first, second = self.writer.send.call_args_list
        self.assertEqual(first.args[2]["event"], "COMMENT")
        self.assertEqual(first.args[2]["commit_id"], HEAD)
        self.assertIn("LGTM · head bbbbbbb", first.args[2]["body"])
        self.assertTrue(second.args[2]["body"].startswith(review_step.LGTM_COMMENT))

    def test_changes_enter_the_existing_fix_loop(self):
        change = dict(verdict="changes", body="- **must-fix** f:1 Wrong result.")
        with patch.object(review.subprocess, "run") as run:
            self.post(change)
        run.assert_called_once()
        self.assertIn("--undo", run.call_args.args[0])
        fields = self.writer.send.call_args.args[2]
        event = review_step.review_events([self.writer.send.side_effect("", "", fields)])[0]
        self.assertEqual(event["round"], 1)
        self.assertTrue(review_step.asks_fix(event))
        final, _ = review.render(dict(STEP, round="final"), self.pull, change)
        self.assertIn("not ready after 3 rounds", final)
        self.assertIn("**Conclusion: not ready**", final)

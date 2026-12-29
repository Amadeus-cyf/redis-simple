"""Exercise review publication with synthetic GitHub data."""

import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

DIRECTORY = Path(__file__).resolve().parent
sys.path[:0] = [str(DIRECTORY), str(DIRECTORY.parent)]
import coordinator
import coordinator_test as fixtures
import review_publish as review
import review_step


HEAD = "b" * 40
NOW = fixtures.MONDAY_1500
STEP = dict(fixtures.REVIEW, head=HEAD, open_threads=0, draft=False,
            branch="auto/new", base="main", max_rounds=3, approvable=True,
            ci={"state": "success"}, benchmark={"status": "not-needed"})


def plan(log=()):
    return fixtures.make_plan(STEP, log=log, head=HEAD, pr_branch=STEP["branch"])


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
            {"login": "reviewer"} if p == "user" else
            {"permission": "write"} if p.endswith("/permission") else self.pull)
        self.writer.send.side_effect = lambda method, path, fields: {
            **fields, "user": {"login": "reviewer"}, "author_association": "COLLABORATOR",
            "html_url": "test", "submitted_at": NOW.isoformat()}
        self.clean = {"verdict": "clean", "body": "Checked. No work left."}
        for guard in (patch.dict(os.environ, GITHUB_SHA=fixtures.MAIN,
                                 REVIEW_PUBLISH_TOKEN="fixture",
                                 SNAPSHOT=review.digest(review.snapshot(
                                     self.rest, self.pull, STEP))),
                      patch.object(review.review_loop, "update")):
            guard.start()
            self.addCleanup(guard.stop)

    def post(self, data, current=STEP):
        with patch.object(coordinator, "next_decision", return_value=(current, False)):
            return review.publish(self.rest, self.writer, self.plan, STEP, data)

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

    def test_rejects_blank_findings_and_deferred_must_fix(self):
        with self.assertRaises(ValueError):
            review.render(STEP, self.pull, dict(verdict="changes", body="- **must-fix**"))
        with self.assertRaises(ValueError):
            review.render(STEP, self.pull, dict(
                verdict="clean", body="**Round 1, checked**\n- Must-fix 1: left for the owner"))

    def test_recheck_before_any_write(self):
        for change in (dict(head="c" * 40), dict(action="fix", merge=True), dict(round=2),
                       dict(open_threads=1), dict(approvable=False),
                       dict(ci={"state": "failure"})):
            with self.assertRaises(ValueError):
                self.post(self.clean, dict(STEP, **change))
        for change in (dict(state="closed"), dict(draft=True), dict(body="changed"),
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

    def test_a_phase_that_waits_for_the_owner_says_why(self):
        phase = dict(STEP, branch="auto/phase-pub-sub-2-7")
        said = dict(verdict="owner", body="**Round 1, checked**\n"
                    "- Must-fix 1: left for the owner\n\n"
                    "The owner asked to wait for the next release.")
        text, comment = review.render(phase, self.pull, said)
        self.assertIsNone(comment)
        self.assertIn("The owner asked to wait", text)
        self.assertNotIn("LGTM", text)
        event = review_step.review_events([self.writer.send.side_effect(
            "", "", {"body": text})])[0]
        # Neither a fix nor another round follows: it is the owner's.
        self.assertTrue(event["not_ready"])
        self.assertFalse(event["out_of_rounds"])
        self.assertFalse(review_step.asks_fix(event))
        # Another pull request waits for them anyway, and a point that can
        # be fixed is the fix agent's.
        for step, body in ((STEP, said["body"]),
                           (phase, "- **must-fix** f:1 Wrong result.")):
            with self.assertRaises(ValueError):
                review.render(step, self.pull, dict(said, body=body))
        # A thread left for them stays open, which no LGTM allows.
        context = json.dumps({
            "step": dict(phase, open_threads=1), "blocking_threads": [9],
            "pulls/{}/comments": [{"id": 9, "node_id": "n"}]})
        answer = dict(said, threads=[
            dict(id=9, status="open", evidence="contested twice")])
        self.assertEqual(review.review_threads.checked(context, answer),
                         (said, {}))
        with self.assertRaises(ValueError):
            review.review_threads.checked(context,
                                          dict(answer, verdict="clean"))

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

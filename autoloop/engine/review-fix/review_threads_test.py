"""The publisher can answer only verified, still-open reviewer roots."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import review_threads as api
import review_step


REPO = "test/name"
PLAN = dict(main="b" * 40, head="a" * 40, pr=42)
ROOT = 4971642657
CLAUDE = dict(user=dict(login="claude[bot]"), author_association="NONE")
COMMENT = dict(CLAUDE, id=ROOT, body="🔍 **Review agent** · **should-fix**",
               node_id="trusted")
CONTEXT = json.dumps({"blocking_threads": [ROOT], "step": dict(PLAN, open_threads=1),
                      "pulls/{}/comments": [COMMENT]})
CHECK = dict(id=ROOT, status="verified", evidence="The missing-key path sends RESP3 null")
CLEAN = dict(verdict="clean", body="Checked.", threads=[CHECK])


def response(**changes):
    thread = dict(id="thread", isResolved=False, comments=dict(nodes=[dict(id="trusted")]))
    page = dict(nodes=[thread], pageInfo=dict(hasNextPage=False))
    pr = dict(state="OPEN", isDraft=False, headRefOid=PLAN["head"],
              baseRefOid=PLAN["main"], reviewThreads=page)
    return dict(data=dict(repository=dict(pullRequest={**pr, **changes})))


class ThreadTest(unittest.TestCase):
    def test_only_trusted_blocking_roots(self):
        rows = [COMMENT, dict(COMMENT, id=2, user=dict(login="stranger")),
                dict(COMMENT, id=3, body="🔍 **Review agent** · **nit**"),
                dict(COMMENT, id=4, in_reply_to_id=ROOT, user=dict(login="stranger"),
                     body="🔍 **Review agent** · verified in abc1234")]
        self.assertEqual(review_step.open_thread_ids(rows), [ROOT])
        rows.append(dict(rows[-1], **CLAUDE))
        self.assertEqual(review_step.open_thread_ids(rows), [])

    def test_no_clean_verdict_with_incomplete_open_or_forged_replies(self):
        for answers in ([], [CHECK, CHECK], [dict(CHECK, id=7)], [dict(CHECK, status="open")],
                        [dict(CHECK, status="invalid")], [dict(CHECK, evidence=" ")],
                        [dict(CHECK, evidence="<!--marker-->")], [dict(CHECK, url="x")],
                        [dict(CHECK, evidence="🔍 x")], [dict(CHECK, evidence="🧭 x")]):
            with self.assertRaises(ValueError):
                api.checked(CONTEXT, dict(CLEAN, threads=answers))
        _, replies = api.checked(CONTEXT, dict(CLEAN, verdict="changes",
                                               threads=[dict(CHECK, status="open")]))
        self.assertEqual(replies, {})

    def test_map_server_ids_and_reply_only_to_reviewed_comment(self):
        answer, replies = api.checked(CONTEXT, CLEAN)
        self.assertNotIn("threads", answer)
        writer = Mock()
        success = dict(data=dict(resolveReviewThread=dict(thread=dict(id="thread", isResolved=True))))
        writer.send.side_effect = [response(), dict(CLAUDE, in_reply_to_id=ROOT,
                                                    body=replies["trusted"][1]), success]
        api.publish(writer, REPO, PLAN, replies)
        read, reply, close = writer.send.call_args_list
        self.assertEqual(read.args[2]["variables"]["pr"], 42)
        self.assertEqual(reply.args[1], f"repos/{REPO}/pulls/42/comments/{ROOT}/replies")
        self.assertTrue(reply.args[2]["body"].startswith("🔍 **Review agent** · verified in aaaaaaa"))
        self.assertEqual(close.args[2]["variables"], {"id": "thread"})

    def test_moved_or_missing_root_prevents_any_mutation(self):
        _, replies = api.checked(CONTEXT, CLEAN)
        for result in (response(headRefOid="x"), response(baseRefOid="x"),
                       response(isDraft=True), response(state="CLOSED"),
                       response(reviewThreads=dict(nodes=[], pageInfo=dict(hasNextPage=False))),
                       {"errors": ["denied"]}):
            writer = Mock()
            writer.send.return_value = result
            with self.assertRaises(ValueError):
                api.publish(writer, REPO, PLAN, replies)
            writer.send.assert_called_once()
            self.assertEqual(writer.send.call_args.args[2]["query"], api.THREADS)

    def test_clean_requires_evidence_for_trusted_body_only_points(self):
        review = dict(CLAUDE, id=51, body="🔍 **Review agent** · round 1 of 3 · head 1234567\n"
                                          "- **must-fix** f:1 Bad result.\n"
                                          "- **should-fix** f:2 Missing test.")
        inline = dict(COMMENT, pull_request_review_id=51)
        self.assertEqual(api.outstanding([review], [inline]), ["1.2"])
        self.assertEqual(api.outstanding([review], []), ["1.1", "1.2"])
        self.assertEqual(api.outstanding([dict(review, user=dict(login="stranger"))], []), [])
        heading = "**Round 1, checked**\n"
        for lines in ("OK", "- 1.2: verified", "- 1.2: left for the owner",
                      "- 1.2: verified in abc\n- 1.2: still open", "- 1.1: accepted: safe"):
            with self.assertRaises(ValueError):
                api.require_checks(heading + lines, ["1.2"])
        api.require_checks(heading + "- 1.2: verified in abc1234", ["1.2"])
        api.require_checks(heading + "- 1.2: accepted: not applicable", ["1.2"])
        with self.assertRaises(ValueError):
            api.require_checks(heading + "- Must-fix 1: left for the owner", [])

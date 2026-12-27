"""Desktop AutoLoop protocol with disposable Git repositories and no network."""

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "codex"))
import desktop as d

MAIN = "a" * 40
HEAD = "b" * 40


def run(workflow="auto-review-fix.yml", main=MAIN, **changes):
    row = dict(id=42, head_repository={"full_name": d.REPO}, head_sha=main,
               head_branch="main", run_attempt=1, status="in_progress",
               path=".github/workflows/" + workflow, event="workflow_dispatch")
    return {**row, **changes}


def task(**changes):
    row = dict(repo=d.REPO, main=MAIN, base=MAIN, pr=None, key="test", edit=False,
               loop="review", expires=int(time.time()) + 3600, run=42, limit=1)
    return {**row, **changes}


class DesktopTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.state = self.directory / "state"
        self.root = self.directory / "checkout"
        self.root.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        for context in (patch.object(d, "ROOT", self.root), patch.dict(os.environ, {
                "GITHUB_REPOSITORY_OWNER_ID": "5", "GITHUB_REPOSITORY": d.REPO,
                "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "42", "GITHUB_REF": "refs/heads/main",
                "RUNNER_TEMP": tmp.name, "PLAN_HASH": "f" * 64, "GITHUB_SHA": MAIN,
                "GITHUB_OUTPUT": str(self.directory / "outputs")}, clear=False)):
            context.start()
            self.addCleanup(context.stop)

    def test_source_must_be_live_on_current_main(self):
        for change in (dict(head_branch="test"), dict(status="completed"),
                       dict(path=".github/workflows/other.yml"), dict(head_sha=HEAD),
                       dict(event="pull_request"), dict(run_attempt=2), dict(id=2),
                       dict(head_repository=None), dict(head_repository={"full_name": "fork/project"})):
            with self.subTest(change=change), patch.object(d, "api") as api:
                self.assertFalse(d.active(run(**change), task()))
                api.assert_not_called()
        with patch.object(d, "api", return_value={"sha": HEAD}):
            self.assertFalse(d.active(run(), task()))
            self.assertFalse(d.active(run(), task(expires=1)))

    def test_moved_closed_and_opted_out_pr(self):
        t = task(pr=3, branch="topic", base=HEAD, draft=False)
        head = dict(sha=HEAD, ref="topic", repo={"full_name": d.REPO})
        pull = dict(state="open", draft=False, base=dict(sha=MAIN, ref="main"),
                    head=head, labels=[{"name": "auto-loop"}])
        for change in ({}, dict(labels=[]), dict(state="closed"), dict(draft=True),
                       dict(head=dict(head, sha=MAIN)), dict(head=dict(head, repo=None))):
            with patch.object(d, "api", side_effect=[{"sha": MAIN}, dict(pull, **change)]):
                self.assertEqual(d.active(run(), t), not change)

    def test_daily_cap_and_replay_across_loops(self):
        self.assertFalse(d.reserve(self.state, task(expires=1)))
        self.assertFalse(d.reserve(self.state, task(limit=0)))
        self.assertTrue(d.reserve(self.state, task()))
        self.assertFalse(d.reserve(self.state, task(key="new", limit=2)))
        self.assertFalse(d.reserve(self.state, task(run=43, limit=2)))
        self.assertFalse(d.reserve(self.state, task(key="new", run=43, loop="research")))
        self.assertTrue(d.reserve(self.state, task(key="new", run=43, loop="research", limit=2)))

    def test_reply_is_owner_only_and_pinned(self):
        good = run(d.REPLY, id=99, display_title="Codex reply to 42",
                   actor={"id": 5}, conclusion="success")
        for change in (dict(actor={"id": 9}), dict(head_sha=HEAD), dict(run_attempt=2),
                       dict(event="push"), dict(display_title="Codex reply to 43"),
                       dict(conclusion="failure"), dict(head_branch="topic")):
            with patch.object(d, "api", return_value={"workflow_runs": [dict(good, **change)]}), \
                    patch.object(d, "artifact") as artifact:
                self.assertIsNone(d.reply(task(), "key"))
                artifact.assert_not_called()
        with patch.object(d, "api", return_value={"workflow_runs": [good, good]}), \
                self.assertRaises(ValueError):
            d.reply(task(), "key")

    def test_malformed_and_oversized_answers_never_publish(self):
        for reply in (d.pack("wrong", {}, b""), d.pack("key", [], b""),
                      d.pack("key", {}, b"edit"), d.pack("key", {"x": "a"*120000}, b""),
                      "a" * 65000):
            with self.assertRaises(ValueError):
                d.unpack(reply, "key", False)
        with self.assertRaises(ValueError):
            d.unpack(d.pack("key", {}, b"x"*512001), "key", True)

    def test_only_one_bounded_archive_member(self):
        for name, size in (("../escape", 1), ("ok", d.LIMIT + 1), ("ok", 2)):
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(name, b"x"*size)
            item = dict(name="reply", expired=False, size_in_bytes=data.tell(), id=1)
            with patch.object(d, "api", side_effect=[
                    dict(total_count=1, artifacts=[item]), data.getvalue()]):
                if size == 2:
                    self.assertEqual(d.artifact(13, "reply", "ok"), b"xx")
                else:
                    with self.assertRaises(ValueError):
                        d.artifact(13, "reply", "ok")

    def test_timeout_skips_publication(self):
        Path("desktop-request.json").write_text(json.dumps(task(expires=1)))
        with patch.object(d, "api") as api:
            d.wait()
        api.assert_not_called()
        self.assertFalse((self.directory / "outputs").exists())

    def test_moved_while_waiting_is_stale(self):
        Path("desktop-request.json").write_text(json.dumps(task()))
        with patch.object(d, "api", side_effect=[run(), {"sha": MAIN}, run(), {"sha": HEAD}]), \
                patch.object(d, "reply", return_value=("{}", b"")):
            d.wait()
        self.assertEqual((self.directory / "outputs").read_text(), "stale=true\n")

    def test_edit_round_trip(self):
        self.round_trip(True)

    def test_review_round_trip(self):
        self.round_trip(False)

    def round_trip(self, edit):
        d.git(self.root, "init", "-q", "-b", "main")
        Path("README.md").write_text("before\n")
        Path("third_party").mkdir()
        Path("third_party/README").touch()
        d.git(self.root, "add", ".")
        d.git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.org",
              "commit", "-qm", "fixture")
        main = d.git(self.root, "rev-parse", "HEAD").decode().strip()
        os.environ.update(GITHUB_SHA=main, EDIT=str(edit).lower())
        loop = "research" if edit else "review"
        plan = dict(main=main, head=None if edit else main, loop=loop, mode="live",
                    provider="codex", ref="main", pr=None if edit else 3, key="assignment",
                    codex_limit=1, claude_reset=int(time.time()) + 3600)
        step = dict(action="implement" if edit else "review", branch="auto/task", draft=False)
        folder = self.directory / "plan"
        folder.mkdir()
        (folder / "plan.json").write_text(json.dumps(plan))
        (folder / "decision.json").write_text(json.dumps(step))
        active = run(d.LOOPS[loop], main)
        pull = dict(state="open", draft=False, base=dict(sha=main, ref="main"),
                    head=dict(ref="auto/task", sha=main, repo={"full_name": d.REPO}))
        checks = [{"sha": main}] + ([] if edit else [pull])
        public = self.directory / "public"
        public.mkdir()
        os.chdir(public)
        for file in ("codex-prompt.md", "codex-schema.json", "review-context.json"):
            Path(file).write_text("{}")
        d.request(folder)
        raw = Path("desktop-request.json").read_bytes()
        os.chdir(self.root)
        for preview in (True, False):
            reads = [{"workflow_runs": [active]}] + checks
            if not preview:
                reads += [active] + checks
            with patch.object(d, "api", side_effect=reads), \
                    patch.object(d, "artifact", return_value=raw):
                d.claim(self.state, preview)
            self.assertEqual(self.state.exists(), not preview)
        self.assertEqual(Path("candidate").exists(), edit)
        if edit:
            Path("candidate/README.md").write_text("after\n")
        answer = {"result": "done"} if edit else {"verdict": "blocked", "body": "one\nother=value"}
        Path("answer.json").write_text(json.dumps(answer))
        with patch.object(d, "artifact", return_value=raw), \
                patch.object(d, "api", side_effect=[active] + checks + [None]) as api:
            d.submit()
        path, submitted = api.call_args.args
        self.assertEqual(path, "actions/workflows/codex-result.yml/dispatches")
        self.assertEqual(submitted["source_run"], "42")
        self.assertEqual(Path("README.md").read_text(), "before\n")
        os.chdir(public)
        result = run(d.REPLY, main, id=99, display_title="Codex reply to 42",
                     actor={"id": 5}, conclusion="success")
        reads = [active] + checks + [{"workflow_runs": [result]}, active] + checks
        with patch.object(d, "api", side_effect=reads), \
                patch.object(d, "artifact", return_value=submitted["proposal"].encode()):
            d.wait()
        lines = (self.directory / "outputs").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0].split("=", 1)[1]), answer)
        change = self.directory / "change.patch"
        self.assertEqual(change.exists(), edit)
        if edit:
            self.assertIn("+after", change.read_text())

    def test_workflows_never_call_the_paid_action(self):
        folder = Path(__file__).resolve().parents[2] / ".github/workflows"
        for name in (*d.LOOPS.values(), "automation.yml", d.REPLY):
            workflow = (folder / name).read_text()
            for forbidden in ("OPENAI_API_KEY", "openai/codex-action", "CODEX_API_KEY",
                              "openai-api-key", "api.openai.com", "self-hosted"):
                self.assertNotIn(forbidden, workflow)
        self.assertIn(".github/workflows/" + d.REPLY, d.coordinator.PROTECTED)
        reply = (folder / d.REPLY).read_text()
        self.assertIn("github.actor_id == github.event.repository.owner.id", reply)
        self.assertIn("permissions: {}", reply)
        self.assertNotIn("secrets.", reply)
        self.assertNotIn("checkout", reply)
        worker = (folder / "automation.yml").read_text()
        self.assertIn("vars.CODEX_DESKTOP == 'on'", worker)
        self.assertIn("steps.reply.outputs.stale", worker)
        self.assertIn("steps.reply.outputs.answer != ''", worker)
        self.assertIn("needs.codex.outputs.answer != ''", worker)
        self.assertIn("needs.codex.outputs.stale != 'true'", worker)

"""Offline private-worker protocol tests. No runner registration or login."""

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

import private_codex as bridge

SOURCE = "owner/project"
WORKER = "owner/worker"
PIN = "b" * 40
MAIN = "c" * 40
RUN = dict(head_branch="main", status="in_progress", run_attempt=1, event="push",
           head_repository={"full_name": SOURCE}, head_sha=MAIN,
           path=".github/workflows/auto-review-fix.yml")
DONE = dict(head_branch="main", status="completed", run_attempt=1,
            event="workflow_dispatch", head_sha=PIN, conclusion="success",
            path=".github/workflows/private-codex.yml")


def task(**changes):
    row = dict(source=SOURCE, main=MAIN, base=MAIN, loop="review", worker=PIN,
               edit=False, run=42, pr=None, key="step", limit=1,
               expires=int(time.time()) + 3600, plan="a" * 64,
               finds={}, schema="{}", context="{}", prompt="Check the assignment")
    return bridge.encode({**row, **changes})


def digest(data):
    return hashlib.sha256(data).hexdigest()


class HandoffTest(unittest.TestCase):
    def test_dispatch_uses_the_exact_run_and_answers_only_that_request(self):
        raw = task()
        response = bridge.encode(dict(request=digest(raw), patch="",
                                      answer={"body": "checked\nunexpected=1"}))
        with patch.object(bridge, "api", side_effect=[
                {"private": True}, {"workflow_run_id": 111},
                dict(DONE, status="queued"), DONE]) as api, \
                patch.object(bridge, "download", return_value=response) as fetch:
            answer, change = bridge.dispatch(raw, WORKER, sleep=lambda _: None)
        self.assertNotIn("\n", answer)
        self.assertEqual(change, b"")
        dispatch = api.call_args_list[1].args
        self.assertEqual(dispatch[0], WORKER + "/actions/workflows/private-codex.yml/dispatches")
        self.assertEqual(dispatch[1], {"ref": "main", "inputs": {
            "source_run": "42", "request_hash": digest(raw), "worker": PIN}})
        self.assertEqual(api.call_args.args[0], WORKER + "/actions/runs/111")
        fetch.assert_called_once_with(WORKER, 111, "codex-result")

    def test_wrong_destination_deadline_or_run_cannot_return_a_proposal(self):
        for target in (SOURCE, "owner/../worker", "other/worker", "owner/worker?x"):
            with patch.object(bridge, "api") as api, self.assertRaises(ValueError):
                bridge.dispatch(task(), target)
            api.assert_not_called()
        with patch.object(bridge, "api", return_value={"private": False}), \
                self.assertRaises(ValueError):
            bridge.dispatch(task(), WORKER)
        with patch.object(bridge, "api", return_value={"private": True}) as api, \
                self.assertRaises(ValueError):
            bridge.dispatch(task(expires=1), WORKER)
        self.assertEqual(api.call_count, 1)
        for change in (dict(head_sha=MAIN), dict(run_attempt=2), dict(event="push"),
                       dict(conclusion="cancelled"), dict(path="different.yml")):
            with patch.object(bridge, "api", side_effect=[
                    {"private": True}, {"workflow_run_id": 2}, dict(DONE, **change)]), \
                    self.assertRaises(ValueError):
                bridge.dispatch(task(), WORKER)

    def test_worker_requires_a_live_main_run_and_a_matching_artifact(self):
        valid = task()
        for state in (dict(RUN, head_branch="pr"), dict(RUN, status="completed"),
                      dict(RUN, head_repository={"full_name": "stranger/project"}),
                      dict(RUN, event="pull_request"), dict(RUN, run_attempt=2),
                      dict(RUN, path=".github/workflows/ci.yml")):
            with patch.object(bridge, "api", return_value=state), \
                    patch.object(bridge, "download", return_value=valid), \
                    self.assertRaises(ValueError):
                bridge.receive(SOURCE, "42", digest(valid), PIN)
        for raw in (task(run=41), task(worker=MAIN), task(expires=0),
                    task(main=PIN), task(source="other/project"), task(loop="research")):
            with patch.object(bridge, "api", return_value=RUN), \
                    patch.object(bridge, "download", return_value=raw), \
                    self.assertRaises(ValueError):
                bridge.receive(SOURCE, "42", digest(raw), PIN)
        for head, key in ((MAIN, "bad"), (PIN, digest(valid))):
            with patch.object(bridge, "api", side_effect=[RUN, {"sha": head}]), \
                    patch.object(bridge, "download", return_value=valid), \
                    self.assertRaises(ValueError):
                bridge.receive(SOURCE, "42", key, PIN)

    def test_recheck_after_worker_wait_skips_changed_pull_requests(self):
        assignment = json.loads(task(pr=12, branch="feature", draft=False, base=PIN))
        head = dict(sha=PIN, ref="feature", repo={"full_name": SOURCE})
        base = dict(sha=MAIN, ref="main")
        pull = dict(head=head, base=base, draft=False, state="open", labels=[{"name": "auto-loop"}])
        with patch.object(bridge, "api", side_effect=[RUN, {"sha": MAIN}, pull]) as api:
            bridge.check_source(assignment)
        api.assert_called_with(SOURCE + "/pulls/12")
        for change in (dict(labels=[]), dict(state="closed"), dict(draft=True),
                       dict(head=dict(head, sha=MAIN)), dict(head=dict(head, repo=None)),
                       dict(base=dict(base, ref="elsewhere"))):
            with patch.object(bridge, "api", side_effect=[RUN, {"sha": MAIN}, dict(pull, **change)]), \
                    self.assertRaises(bridge.Stale):
                bridge.check_source(assignment)
        stale = bridge.encode(dict(request="same", stale=True))
        with self.assertRaises(bridge.Stale):
            bridge.check_result(stale, "same", True)
        with self.assertRaisesRegex(ValueError, "wrong worker result"):
            bridge.check_result(stale, "different", False)

    def test_both_loops_share_the_start_limit_even_before_record(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            first = json.loads(task())
            second = dict(first, run=43, loop="research", key="other")
            bridge.reserve(home, first)
            for blocked in (second, dict(second, key="step", limit=2),
                            dict(second, run=42, limit=2)):
                with self.assertRaises(bridge.Stale):
                    bridge.reserve(home, blocked)
            with patch.object(time, "time", return_value=time.time() + 86400):
                bridge.reserve(home, dict(second, expires=time.time() + 10))

    def test_archive_and_reply_limits(self):
        payload = {"request": "same", "patch": "", "answer": {}}
        for change in ({"request": "other"}, {"answer": []}, {"patch": "edit"},
                       {"extra": "ignored"}, {"answer": {"body": "x" * 125000}}):
            with self.assertRaises(ValueError):
                bridge.check_result(bridge.encode({**payload, **change}), "same", False)
        with self.assertRaises(ValueError):
            bridge.check_result(bridge.encode(dict(payload, patch="x" * 512001)), "same", True)
        for name, length, valid in (("codex-result.json", 2, True), ("../data", 2, False),
                                    ("codex-result.json", bridge.LIMIT + 1, False)):
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as out:
                out.writestr(name, b"y" * length)
            entry = dict(name="codex-result", id=4, expired=False, size_in_bytes=data.tell())
            with patch.object(bridge, "api", side_effect=[
                    {"artifacts": [entry], "total_count": 1}, data.getvalue()]):
                if valid:
                    self.assertEqual(bridge.download(WORKER, 1, "codex-result"), b"yy")
                else:
                    with self.assertRaises(ValueError):
                        bridge.download(WORKER, 1, "codex-result")

    def test_both_loops_use_only_the_private_worker(self):
        root = Path(__file__).resolve().parents[2]
        template = Path(__file__).with_name("private-codex.yml.example").read_text()
        workflows = root / ".github/workflows"
        workflow = (workflows / "automation.yml").read_text()
        callers = [(workflows / path).read_text() for path in bridge.LOOPS.values()]
        for text in [*callers, workflow, template]:
            for forbidden in ("OPENAI_API_KEY", "CODEX_API_KEY", "openai/codex-action",
                              "openai-api-key", "api.openai.com"):
                self.assertNotIn(forbidden, text)
        for guard in ("github.event.repository.private", "github.actor == vars.DISPATCH_ACTOR",
                      "github.sha == inputs.worker", "github.run_attempt == 1",
                      "github.ref == 'refs/heads/main'", "queue: max"):
            self.assertIn(guard, template)
        for forbidden in ("CODEX_PUBLISH_TOKEN", "pull_request:", "push:"):
            self.assertNotIn(forbidden, template)
        model = workflow.split("\n  codex:\n")[1].split("\n  publish:\n")[0]
        self.assertNotIn("self-hosted", model)
        self.assertNotIn("CODEX_HOME", model)
        limit = workflow.split("CODEX_FALLBACK_LIMIT: ", 1)[1].splitlines()[0]
        for setting in ("CODEX_WORKER_REPO", "CODEX_WORKER_SHA"):
            self.assertIn(f"vars.{setting} != '' &&", limit)
        self.assertIn("answer: $" + "{{ steps.worker.outputs.answer }}", model)
        self.assertIn("steps.prepare.outputs.stale || steps.worker.outputs.stale", model)
        self.assertIn("group: private-codex-worker", model)
        self.assertIn("autoloop/codex/private_codex.py dispatch", model)
        self.assertEqual(model.count("if: steps.prepare.outputs.stale != 'true'"), 3)
        self.assertIn("GH_TOKEN: $" + "{{ secrets.CODEX_WORKER_TOKEN }}", model)
        self.assertNotIn("CODEX_WORKER_TOKEN", workflow.split("\n  publish:\n")[1])

    def test_wrong_login_never_starts_codex_exec(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            home = Path(tmp) / "home"
            root.mkdir()
            home.mkdir()
            for message in (b"Logged in using an API key", b"Sign in with ChatGPT", b""):
                status = subprocess.CompletedProcess([], 0, b"", message)
                with patch.object(subprocess, "run", return_value=status) as run, \
                        self.assertRaisesRegex(ValueError, "account sign-in required"):
                    bridge.model(root, root / "source", {}, home)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0], ["codex", "login", "status"])

    def test_real_checkout_edit_and_read_only_round_trip_with_fake_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("origin", "home", "plan"):
                (root / name).mkdir()
            origin = root / "origin"
            bridge.git(origin, "init", "-q", "-b", "main")
            (origin / "file.txt").write_text("before\n")
            (origin / "third_party").mkdir()
            (origin / "third_party/readme").touch()
            bridge.git(origin, "add", ".")
            bridge.git(origin, "-c", "user.name=fixture", "-c", "user.email=test@example.org",
                       "commit", "-qm", "base")
            head = bridge.git(origin, "rev-parse", "HEAD").decode().strip()
            fake = root / "codex"
            fake.write_text("""#!/bin/sh
set -eu
test -z "${GH_TOKEN:-}${OPENAI_API_KEY:-}${CODEX_API_KEY:-}${CODEX_PUBLISH_TOKEN:-}"
if [ "$1" = login ]; then echo "Logged in using ChatGPT"; exit; fi
test "$1 $2 $3" = '-a never exec'
for feature in apps plugins remote_plugin multi_agent image_generation; do
    case " $* " in
        *" -c features.$feature=false "*) ;;
        *) exit 1 ;;
    esac
done
case " $* " in
    *' -c forced_login_method="chatgpt" '*) ;;
    *) exit 1 ;;
esac
test -f source/review-context.json
if [ -d source/candidate ]; then
    test -f source/finds/saved.patch
    echo after >source/candidate/file.txt
else
    test ! -d source/finds
fi
while [ "$1" != --output-last-message ]; do shift; done
echo '{"body":"proposal"}' >"$2"
""")
            fake.chmod(0o755)
            env = dict(PATH=str(root) + os.pathsep + os.environ["PATH"],
                       GITHUB_REPOSITORY=SOURCE, GITHUB_RUN_ID="42", GITHUB_SHA=head,
                       GITHUB_RUN_ATTEMPT="1", GITHUB_REF="refs/heads/main",
                       CODEX_WORKER_SHA=PIN, PLAN_HASH="d" * 64, RUNNER_TEMP=str(root),
                       GITHUB_ACTOR="owner", DISPATCH_ACTOR="owner", WORKER=PIN,
                       PRIVATE_REPOSITORY="true", GITHUB_EVENT_NAME="workflow_dispatch",
                       SOURCE=SOURCE, SOURCE_RUN="42", CODEX_HOME=str(root / "home"),
                       GH_TOKEN="dummy", OPENAI_API_KEY="dummy", CODEX_API_KEY="dummy",
                       CODEX_PUBLISH_TOKEN="dummy",
                       GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="url." + str(origin) + ".insteadOf",
                       GIT_CONFIG_VALUE_0="https://github.com/" + SOURCE + ".git")
            old = os.getcwd()
            try:
                os.chdir(root)
                Path("plan/finds").mkdir()
                Path("plan/finds/saved.patch").write_text("experiment")
                for run, (loop, edit) in enumerate((("research", True), ("review", False)), 42):
                    plan = dict(main=head, head=None if edit else head, pr=None if edit else 8,
                                loop=loop, provider="codex",
                                key=loop, codex_limit=2, mode="live", ref="main",
                                claude_reset=int(time.time()) + 3600)
                    (root / "plan/plan.json").write_bytes(bridge.encode(plan))
                    step = {} if edit else dict(action="review", branch="auto/example", draft=False)
                    (root / "plan/decision.json").write_bytes(bridge.encode(step))
                    for filename in ("codex-prompt.md", "review-context.json", "codex-schema.json"):
                        Path(filename).write_text("{}")
                    env.update(GITHUB_RUN_ID=str(run), SOURCE_RUN=str(run))
                    with patch.dict(os.environ, dict(env, EDIT=str(edit).lower()), clear=True):
                        bridge.request(root / "plan")
                        raw = Path("codex-request.json").read_bytes()
                        self.assertNotIn(b"dummy", raw)
                        state = dict(RUN, head_sha=head, path=".github/workflows/" + bridge.LOOPS[loop])
                        checks = [state, {"sha": head}]
                        if not edit:
                            checks.append(dict(state="open", draft=False, base=dict(ref="main", sha=head),
                                               head=dict(ref=step["branch"], sha=head,
                                                         repo={"full_name": SOURCE})))
                        # Approval was valid, but the caller ended during clone.
                        with patch.dict(os.environ, GITHUB_SHA=PIN, REQUEST_HASH=digest(raw)), \
                                patch.object(bridge, "api", side_effect=checks + [dict(state, status="completed")]), \
                                patch.object(bridge, "download", return_value=raw), \
                                patch.object(bridge, "reserve") as reserve:
                            bridge.work()
                            reserve.assert_not_called()
                            self.assertEqual(json.loads(Path("codex-result.json").read_text()),
                                             {"request": digest(raw), "stale": True})
                        with patch.dict(os.environ, GITHUB_SHA=PIN, REQUEST_HASH=digest(raw)), \
                                patch.object(bridge, "api", side_effect=checks * 2), \
                                patch.object(bridge, "download", return_value=raw):
                            bridge.work()
                    answer, diff = bridge.check_result(Path("codex-result.json").read_bytes(),
                                                       digest(raw), edit)
                    self.assertEqual(json.loads(answer), {"body": "proposal"})
                    self.assertEqual(b"+after" in diff, edit)
                    self.assertEqual((origin / "file.txt").read_text(), "before\n")
            finally:
                os.chdir(old)

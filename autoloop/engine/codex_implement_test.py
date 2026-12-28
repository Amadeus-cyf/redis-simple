"""Offline checks of quota routing and publication, including real git refs."""

import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import codex_fallback
import codex_implement as impl
import coordinator
import coordinator_test as fixtures
from codex_review_test import HEAD, JUDGE, LIMIT, NOW, STEP, plan

NEW = fixtures.IMPLEMENT
FIX = dict(STEP, action="fix", mark_ready=True, draft=True)
RESULT = dict(result="done", title="Server: test a change", body="Addressed 1.1",
              checks="Unit tests passed", ledger=[], ideas=[], attempted_finds=[],
              rejection=None)
FIX_RESULT = {key: RESULT[key] for key in impl.FIELDS}


class RoutingTest(unittest.TestCase):
    def test_steps_and_destinations(self):
        for step in (NEW,
                     dict(NEW, action="fix-ci",
                          failure=dict(target="main", head=fixtures.MAIN,
                                       fix_branch="auto/fix-ci-cb27a00")),
                     dict(NEW, action="fix-flake", flake={"head": HEAD},
                          fix_branch="auto/fix-flake-bbbbbbb")):
            result = plan(step, kind="scheduled", head=None)
            self.assertEqual(result["provider"], "codex")
            self.assertTrue(result["branch"].startswith("auto/"))
            self.assertFalse(result.get("quota_wait"))
        for step in (FIX, dict(FIX, action="ready"),
                     dict(FIX, action="close",
                          benchmark=dict(status="no-gain", targets=["cpu"])),
                     dict(FIX, action="fix-ci", failure=dict(FIX, target="auto"))):
            result = plan(step)
            self.assertEqual(result["branch"], STEP["branch"])
            self.assertEqual(result["provider"], "codex")
        for change in (dict(merge={"branch": "main"}), dict(branch="main"),
                       dict(branch="auto-research-state"), dict(base="other"),
                       dict(judge_changed=True), dict(action="close"),
                       dict(action="ready", mark_ready=False)):
            self.assertIsNone(plan(dict(FIX, **change))["agent"])
        self.assertIsNone(plan(NEW, head=None)["agent"])
        self.assertIsNone(plan(FIX, pr_branch="wrong")["agent"])

    def test_judge_change_allows_fixes_but_never_closes_the_pr(self):
        fix = dict(JUDGE, action="fix", draft=True, mark_ready=True, open_threads=3)
        for step in (fix, dict(fix, action="ready"),
                     dict(fix, action="fix-ci", failure=dict(fix, target="opted-in"))):
            self.assertEqual(plan(step)["provider"], "codex")
        for change in (dict(merge={"branch": "main"}), dict(mark_ready=False, action="ready"),
                       dict(action="close", benchmark=dict(status="no-gain", targets=["cpu"]))):
            self.assertIsNone(plan(dict(fix, **change))["agent"], change)

    def test_upgrades_wait_for_claude_before_starting_codex(self):
        for name in ("Redis", "LLVM", "third_party/mimalloc", "actions/checkout"):
            step = dict(NEW, action="upgrade", upgrade={"name": name})
            paused = plan(step, kind="scheduled", head=None)
            self.assertTrue(paused.get("quota_wait"))
            self.assertIsNone(paused["agent"])
            self.assertNotIn("provider", paused)
            active = plan(step, kind="scheduled", head=None, log=[])
            self.assertEqual(active["agent"], coordinator.AGENTS["upgrade"])
        self.assertNotIn("upgrade", impl.EDIT)

    def test_exact_reset_and_scheduled_budget(self):
        now = fixtures.SUNDAY_0107
        reset = now + datetime.timedelta(minutes=5)
        limit = dict(LIMIT, time=now.isoformat(), usage_reset=int(reset.timestamp()))
        args = dict(kind="scheduled", head=None, log=[limit])
        result = plan(NEW, now=now, **args)
        self.assertEqual(result["provider"], "codex")
        row = coordinator.log_line(result, "success", run={}, report={}, after=None)
        self.assertFalse(coordinator.scheduled_due(reset, [limit, row]))
        row["outcome"] = "fallback-unavailable"
        self.assertTrue(coordinator.scheduled_due(reset, [limit, row]))
        resumed = plan(NEW, now=reset, **args)
        self.assertNotIn("provider", resumed)
        self.assertEqual(resumed["agent"], "auto-research")

    def test_blocked_review_can_leave_new_work_next(self):
        cmd = fixtures.CommandsTest()
        self.addCleanup(cmd.doCleanups)
        cmd.setUp()
        os.makedirs(os.path.join(cmd.root, "state"))
        cmd.write("state/runs.jsonl", LIMIT)
        with patch.dict(os.environ, CODEX_FALLBACK_LIMIT="1", KIND="scheduled"):
            result, _ = cmd.decide([dict(STEP, open_threads=1), NEW])
        self.assertEqual(result["provider"], "codex")
        self.assertIsNone(result["pr"])
        self.assertEqual(result["action"], "implement")
        self.assertIn("run_2=false", cmd.outputs())


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enter_temp())
        self.rest, self.writer = Mock(), Mock()
        self.pull = dict(state="open", head=dict(sha=HEAD, ref=STEP["branch"],
                         repo=dict(full_name=coordinator.REPOSITORY)),
                         base=dict(ref="main", sha=fixtures.MAIN), draft=True,
                         title="Example", body="Example")
        self.rest.get_all.return_value = []
        self.rest.get.side_effect = lambda path: (
            {"object": {"sha": fixtures.MAIN}} if "/git/ref/" in path else self.pull)
        self.step, self.plan = FIX, plan(FIX)
        self.current = [FIX]
        for guard in (patch.dict(os.environ, GITHUB_SHA=fixtures.MAIN,
                                 GITHUB_RUN_NUMBER="42"),
                      patch.object(coordinator, "next_decisions",
                                   side_effect=lambda *a, **k: (self.current, False)),
                      patch.object(impl.review, "authenticate")):
            guard.start()
            self.addCleanup(guard.stop)
        self.snapshot()

    def enter_temp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def snapshot(self):
        os.environ["SNAPSHOT"] = impl.review.digest(impl.live(
            self.rest, self.plan, self.step, self.folder))

    def test_fix_can_answer_a_judge_change_on_an_older_branch(self):
        self.step = dict(JUDGE, action="fix", draft=True, mark_ready=True, open_threads=3)
        self.plan, self.current = plan(self.step), [self.step]
        self.pull["head"]["ref"] = self.step["branch"]
        self.pull["base"]["sha"] = "d" * 40
        self.pull["labels"] = [{"name": "auto-loop"}]
        self.snapshot()
        with patch.object(impl.subprocess, "run") as ready, patch.object(impl, "push") as push:
            self.assertTrue(self.submit(data=b"")["done"])
        push.assert_not_called()
        self.assertIn("/issues/175/comments", self.writer.send.call_args.args[1])
        self.assertIn("ready", ready.call_args.args[0])

    def test_retarget_or_main_move_blocks_fix_before_writing(self):
        with patch.dict(self.pull["base"], ref="other"), self.assertRaises(impl.review.Stale):
            self.submit(data=b"")
        self.rest.get.side_effect = [{"object": {"sha": fixtures.MAIN}}, self.pull,
                                     {"object": {"sha": "e" * 40}}]
        with self.assertRaisesRegex(impl.review.Stale, "main moved"):
            self.submit(data=b"")
        impl.review.authenticate.assert_not_called()
        self.writer.send.assert_not_called()

    def test_fix_that_now_requires_a_merge_cannot_publish(self):
        self.current = [dict(FIX, merge={"branch": "main"}, mergeable_state="dirty")]
        with patch.object(impl.subprocess, "run") as run, self.assertRaises(impl.review.Stale):
            self.submit(data=b"")
        impl.review.authenticate.assert_not_called()
        self.writer.send.assert_not_called()
        self.assertFalse(any(call.args[0][0] == "gh" for call in run.call_args_list))

    def test_repair_rejects_research_role_and_proposals(self):
        with patch.dict(self.plan, agent="auto-research"), self.assertRaises(ValueError):
            self.submit()
        for result in (RESULT, dict(FIX_RESULT, result="rejected")):
            with self.assertRaises(ValueError):
                self.submit(result)
        self.writer.send.assert_not_called()
        impl.review.authenticate.assert_not_called()

    def submit(self, result=None, data=b"patch"):
        if result is None:
            result = RESULT if self.plan["action"] == "implement" else FIX_RESULT
        return impl.publish(self.rest, self.writer, self.plan, self.step,
                            result, self.folder, data, wait=lambda seconds: None)

    def test_stale_and_forged_proposals_write_nothing(self):
        for change in (dict(title="line\nline"), dict(body="<!-- tag -->"),
                       dict(branch="main"), dict(checks=""), dict(result="unknown"),
                       *(dict(body=f"{icon} x") for icon in "🔍🧭🛠📐")):
            with self.assertRaises(ValueError):
                self.submit(dict(FIX_RESULT, **change))
        for change in (dict(state="closed"), dict(body="new"),
                       dict(head=dict(self.pull["head"], sha="f"*40)),
                       dict(head=dict(self.pull["head"], repo={"full_name": "fork"}))):
            with patch.dict(self.pull, **change), self.assertRaises(ValueError):
                self.submit()
        with patch.dict(self.plan, branch="main"), self.assertRaises(ValueError):
            self.submit()
        self.current = []
        with self.assertRaises(ValueError):
            self.submit()
        self.assertFalse(self.submit(dict(FIX_RESULT, result="blocked"))["done"])
        self.writer.send.assert_not_called()
        impl.review.authenticate.assert_not_called()

    def test_fix_one_branch_only(self):
        new = "d" * 40
        with patch.object(impl, "stage", return_value="tree"), \
                patch.object(impl, "push", side_effect=lambda *a:
                             self.pull["head"].update(sha=new) or new) as push, \
                patch.object(impl.subprocess, "run") as ready:
            self.assertEqual(self.submit()["head"], new)
        push.assert_called_once_with(self.plan, "tree", RESULT["title"])
        self.assertIn("/issues/175/comments", self.writer.send.call_args.args[1])
        self.assertIn("ready", ready.call_args.args[0])

    def test_new_work_opens_one_draft_on_generated_branch(self):
        self.step, self.current = NEW, [NEW]
        self.plan = plan(NEW, head=None, kind="scheduled")
        self.snapshot()
        branch = self.plan["branch"]
        self.pull["head"]["ref"] = branch
        self.writer.send.return_value = {"number": 193}
        with patch.object(impl, "stage", return_value="tree"), \
                patch.object(impl, "push", return_value=HEAD), \
                patch.object(impl.subprocess, "run") as ready:
            self.assertEqual(self.submit()["pr"], 193)
        fields = self.writer.send.call_args.args[2]
        self.assertTrue(fields["draft"])
        self.assertEqual(fields["base"], "main")
        self.assertEqual(fields["head"], branch)
        self.assertEqual(fields["title"],
                         "[autoresearch] Server: test a change")
        self.assertTrue(fields["body"].endswith(
            "Opened by auto-research with Codex."))
        ready.assert_any_call(["gh", "pr", "ready", "193", "--repo",
                               coordinator.REPOSITORY], check=True)
        self.rest.get_all.return_value = [dict(self.pull, number=193)]
        with self.assertRaises(ValueError):
            self.submit()

    def test_a_fix_the_fix_agent_opens_is_tagged_as_its(self):
        # A CI or flaky-test fix is the fix agent's work, not research's.
        title = "AOF: wait for the threads"
        for action in ("fix-ci", "fix-flake"):
            for given in (title, "[autoresearch] " + title,
                          "[auto-fix] " + title):
                self.assertEqual(impl.opened_title(action, given),
                                 "[auto-fix] " + title)
        self.assertEqual(impl.opened_title("implement", "[auto-fix] " + title),
                         "[autoresearch] " + title)

    def test_the_definitions_name_the_tags(self):
        # Claude's agents give their new pull requests the tags Codex's
        # get, and the review agent checks the same ones.
        agents = Path(__file__).resolve().parents[2] / ".claude/agents"
        text = {name: (agents / f"{name}.md").read_text(encoding="utf-8")
                for name in ("auto-fix", "auto-research", "auto-review")}
        self.assertIn(f"`{impl.FIX_TAG}Area: what changes`", text["auto-fix"])
        self.assertIn(f"`{impl.RESEARCH_TAG}Area: what changes`",
                      text["auto-research"])
        for tag in (impl.FIX_TAG, impl.RESEARCH_TAG):
            self.assertIn(f"`{tag}`", text["auto-review"])

    def test_a_fix_with_no_change_only_answers(self):
        # Accepting a review point needs a reply, not a commit.
        with patch.object(impl, "push") as push, \
                patch.object(impl.subprocess, "run"):
            self.assertTrue(self.submit(data=b"")["done"])
        push.assert_not_called()
        self.assertIn("/issues/175/comments", self.writer.send.call_args.args[1])

    def test_waits_for_github_to_show_the_pushed_head(self):
        new, reads = "d" * 40, []

        def get(path):
            if "/git/ref/" in path:
                return {"object": {"sha": fixtures.MAIN}}
            reads.append(path)
            # The first reads after the push still show the old head.
            return dict(self.pull, head=dict(self.pull["head"],
                                             sha=new if len(reads) > 3 else HEAD))
        self.rest.get.side_effect = get
        with patch.object(impl, "stage", return_value="tree"), \
                patch.object(impl, "push", return_value=new), \
                patch.object(impl.subprocess, "run"):
            report = self.submit()
        self.assertEqual(report["head"], new)

    def test_unrelated_activity_during_the_run_keeps_the_context(self):
        # A new step's reason or CI state moving, and another pull request
        # opening, change nothing the publisher depends on.
        self.current = [dict(FIX, reason="CI finished",
                             ci={"state": "pending"})]
        with patch.object(impl, "stage", return_value="tree"), \
                patch.object(impl, "push", side_effect=lambda *a:
                             self.pull["head"].update(sha="d" * 40) or "d" * 40), \
                patch.object(impl.subprocess, "run"):
            self.assertTrue(self.submit()["done"])
        self.pull["head"]["sha"] = HEAD
        self.step, self.current = NEW, [NEW]
        self.plan = plan(NEW, head=None, kind="scheduled")
        self.snapshot()
        other = dict(self.pull, number=300, title="Someone else's",
                     head=dict(self.pull["head"], ref="dependabot/x"))
        self.rest.get_all.return_value = [other]
        self.pull["head"]["ref"] = self.plan["branch"]
        self.writer.send.return_value = {"number": 193}
        with patch.object(impl, "stage", return_value="tree"), \
                patch.object(impl, "push", return_value=HEAD), \
                patch.object(impl.subprocess, "run"):
            self.assertEqual(self.submit()["pr"], 193)

    def test_ready_and_close_accept_no_patch(self):
        for action in ("ready", "close"):
            self.step = dict(FIX, action=action,
                             benchmark=dict(status="no-gain", targets=["cpu"]))
            self.plan, self.current = plan(self.step), [self.step]
            self.snapshot()
            with self.assertRaises(ValueError):
                self.submit()
            with patch.object(impl.subprocess, "run") as run:
                self.assertTrue(self.submit(data=b"")["done"])
            if action == "close":
                self.assertEqual(self.writer.send.call_args.args[2], {"state": "closed"})
                self.assertFalse(any(c.args[0][0] == "gh" for c in run.call_args_list))
            else:
                run.assert_any_call(["gh", "pr", "ready", "175", "--repo",
                                     coordinator.REPOSITORY], check=True)


class GitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                         GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="test",
                         GIT_AUTHOR_EMAIL="test@example.org", GIT_COMMITTER_NAME="test",
                         GIT_COMMITTER_EMAIL="test@example.org")
        env.start()
        self.addCleanup(env.stop)
        impl.git("init", "-q", "-b", "main")
        impl.git("init", "-q", "--bare", "remote.git")
        impl.git("remote", "add", "origin", str(Path("remote.git").resolve()))
        Path("README.md").write_text("before\n")
        impl.git("add", "README.md")
        impl.git("commit", "-qm", "base")
        self.base = impl.git("rev-parse", "HEAD").decode().strip()
        self.plan = dict(head=None, main=self.base, branch="auto/trial")

    def change(self, name, mode=0o644):
        path = Path(name)
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("after\n")
        path.chmod(mode)
        impl.git("read-tree", self.base)
        impl.git("-c", "core.filemode=true", "add", "--", name)
        return impl.git("diff", "--cached", "--binary", self.base)

    def test_prepare_and_publish_across_clean_jobs(self):
        folder = Path("plan")
        folder.mkdir()
        Path("third_party").mkdir()
        work = plan(NEW, head=None, kind="scheduled", main_sha=self.base)
        (folder / "plan.json").write_text(json.dumps(work))
        (folder / "decision.json").write_text(json.dumps(NEW))
        definition = coordinator.agent_definition(work["agent"])
        (folder / "brief.md").write_text(coordinator.brief(work, NEW, definition,
                                                           notes="saved results"))
        rest, writer = Mock(), Mock()
        rest.get_all.return_value = []
        writer.send.return_value = {"number": 193}

        def get(path):
            if path.endswith("heads/main"):
                return {"object": {"sha": self.base}}
            head = impl.git("--git-dir=remote.git", "rev-parse",
                            work["branch"]).decode().strip()
            return dict(state="open", draft=False,
                        base=dict(ref="main", sha=self.base),
                        head=dict(ref=work["branch"], sha=head,
                                  repo=dict(full_name=coordinator.REPOSITORY)))

        rest.get.side_effect = get
        output = Path("outputs").resolve()
        args = ["codex_fallback.py", "prepare", str(folder)]
        with patch.dict(os.environ, GITHUB_SHA=self.base, GITHUB_RUN_NUMBER="42",
                        GITHUB_RUN_ATTEMPT="1", GITHUB_REPOSITORY=coordinator.REPOSITORY,
                        GITHUB_OUTPUT=str(output), RUNNER_TEMP=str(Path.cwd()),
                        PLAN_HASH=codex_fallback.fingerprint(folder),
                        ANSWER=json.dumps(RESULT)), \
                patch.object(sys, "argv", args), \
                patch.object(codex_fallback, "Rest", return_value=rest), \
                patch.object(codex_fallback.agent_evidence, "run_log", return_value=[]), \
                patch.object(codex_fallback.review_loop, "Writer", return_value=writer), \
                patch.object(impl.review, "authenticate"), \
                patch.object(codex_fallback.time, "time", return_value=NOW.timestamp()), \
                patch.object(coordinator, "next_decisions", return_value=([NEW], False)):
            codex_fallback.main()
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values["edit"], "true")
            prompt = Path("codex-prompt.md").read_text()
            self.assertIn("Act as auto-research", prompt)
            self.assertIn("saved results", prompt)
            self.assertIn(work["branch"], prompt)
            self.assertNotIn("Return the structured report", prompt)
            os.environ["SNAPSHOT"] = values["snapshot"]
            self.assertFalse(Path("candidate").exists())
            impl.git("worktree", "add", "--detach", "candidate", self.base)
            Path("candidate/README.md").write_text("proposed\n")
            impl.git("-C", "candidate", "add", "-A", "--", ".", ":!third_party")
            Path("proposal").mkdir()
            Path("proposal/change.patch").write_bytes(impl.git(
                "-C", "candidate", "diff", "--cached", "--binary", self.base))
            args[1] = "publish"
            (folder / "decision.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "plan changed"):
                codex_fallback.main()
            writer.send.assert_not_called()
            (folder / "decision.json").write_text(json.dumps(NEW))
            codex_fallback.main()
            self.assertIn('"done": true', output.read_text())
            self.assertEqual(Path("README.md").read_text(), "before\n")
            self.assertEqual(impl.git("--git-dir=remote.git", "show",
                                      work["branch"] + ":README.md"), b"proposed\n")

    def test_publisher_never_checks_out_the_patch(self):
        tree = impl.stage(self.base, self.change("server/trial.cpp"))
        self.assertEqual(impl.git("show", tree + ":server/trial.cpp"), b"after\n")
        for name in (".github/workflows/ci.yml", "autoloop/engine/coordinator.py",
                     ".github/workflows/benchmark.yml", "scripts/build_latest_redis.sh",
                     "scripts/measure/judge.py", "AGENTS.md", "server/../other.md"):
            with self.assertRaises(ValueError):
                impl.stage(self.base, self.change(name))
        with self.assertRaises(ValueError):
            impl.stage(self.base, self.change("server/unsafe.cpp", 0o755))
        for data in (b"", b"GIT binary patch", b"x" * 512001):
            with self.assertRaises(ValueError):
                impl.stage(self.base, data)

    def test_an_existing_executable_keeps_its_mode(self):
        # The compare scripts every command change extends are executable.
        name = "scripts/compare_with_redis.py"
        Path("scripts").mkdir()
        Path(name).write_text("before\n")
        Path(name).chmod(0o755)
        impl.git("-c", "core.filemode=true", "add", name)
        impl.git("commit", "-qm", "executable")
        self.base = impl.git("rev-parse", "HEAD").decode().strip()
        tree = impl.stage(self.base, self.change(name, 0o755))
        self.assertEqual(impl.git("show", tree + ":" + name), b"after\n")
        with self.assertRaises(ValueError):
            impl.stage(self.base, self.change("server/new.cpp", 0o755))

    def test_markdown_line_breaks_are_accepted(self):
        Path("README.md").write_text("a line break  \nafter\n")
        impl.git("read-tree", self.base)
        impl.git("add", "README.md")
        data = impl.git("diff", "--cached", "--binary", self.base)
        tree = impl.stage(self.base, data)
        self.assertEqual(impl.git("show", tree + ":README.md"),
                         b"a line break  \nafter\n")

    def test_push_checks_the_old_tip_even_for_a_fast_forward(self):
        tree = impl.stage(self.base, self.change("README.md"))
        first = impl.push(self.plan, tree, "Test one")
        self.assertEqual(impl.git("rev-parse", "HEAD").decode().strip(), self.base)
        self.plan["head"] = first
        second = impl.push(self.plan, tree, "Test two")
        self.assertEqual(impl.git("rev-parse", second + "^").decode().strip(), first)
        self.plan["head"] = second
        impl.git("--git-dir=remote.git", "update-ref", "refs/heads/auto/trial", first)
        with self.assertRaises(subprocess.CalledProcessError):
            impl.push(self.plan, tree, "stale")
        self.assertEqual(impl.git("--git-dir=remote.git", "rev-parse",
                                  "auto/trial").decode().strip(), first)

"""Tests for unfinished.py: the work of an agent that was not done,
saved by one run and brought back by the next."""

import contextlib
import datetime
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import coordinator
import unfinished

ROOT = Path(__file__).resolve().parents[2]
HEAD, MOVED = "a" * 40, "b" * 40
IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main")


def git(folder, *arguments):
    return subprocess.run(["git", "-C", str(folder), *IDENTITY, *arguments],
                          check=True, capture_output=True, text=True
                          ).stdout.strip()


def commit(folder, message, **files):
    for name, text in files.items():
        (folder / name).write_text(text)
    git(folder, "add", "--all")
    git(folder, "commit", "--quiet", "--message", message)


def call(number, name, given, said):
    return [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": number, "name": name, "input": given}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": number,
                 "content": said}]}}]


# Claude Code's own event when it denies a command. Its message is no dict.
DENIED = {"type": "system", "subtype": "permission_denied",
          "message": "Permission for this command was denied"}


class SavedTest(unittest.TestCase):
    """Each run has a clone of its own, as each runner has, and git the
    setting that the agent's action gives it while the agent works."""
    REF = "refs/checkpoints/77/unfinished"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        self.root = Path(folder.name).resolve()
        self.origin = self.root / "origin"
        config = self.root / "gitconfig"
        config.write_text("[safe]\n\tbareRepository = explicit\n")
        action = unittest.mock.patch.dict(os.environ,
                                          GIT_CONFIG_GLOBAL=str(config))
        action.start()
        self.addCleanup(action.stop)
        git(self.root, "init", "--quiet", str(self.origin))
        commit(self.origin, "Main", a="1\n", b="1\n", **{".gitignore":
                                                         "build/\n"})
        self.head = git(self.origin, "rev-parse", "HEAD")
        self.runs = 0
        sessions = unittest.mock.patch.object(
            unfinished, "SESSIONS", self.root / "sessions")
        sessions.start()
        self.addCleanup(sessions.stop)

    def runner(self):
        """A new clone, with nothing of an earlier one, as the current
        folder."""
        self.runs += 1
        clone = self.root / f"clone-{self.runs}"
        git(self.root, "clone", "--quiet", str(self.origin), str(clone))
        os.chdir(clone)
        os.environ["GITHUB_WORKSPACE"] = str(clone)     # setUp puts it back
        return clone

    def plan(self, **more):
        path = self.root / "plan.json"
        path.write_text(json.dumps({
            "agent": "auto-fix", "action": "fix", "pr": 7, "head": self.head,
            "branch": "feature", "time": "2026-12-25T01:00:00+00:00", **more}))
        return str(path)

    def save(self, into="saved", events=(), limit=True, **plan):
        transcript = self.root / "transcript.json"
        transcript.write_text(json.dumps(list(events)))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.dict(
                os.environ, LIMIT="true" if limit else ""):
            unfinished.main(["save", "--plan", self.plan(**plan),
                             "--transcript", str(transcript), "--into",
                             str(self.root / into)])
        return out.getvalue()

    def restore(self, source="saved", **plan):
        brief = self.root / "brief.md"
        brief.write_text("The step.\n")
        unfinished.main(["restore", "--plan", self.plan(**plan), "--from",
                         str(self.root / source), "--ref", self.REF,
                         "--brief", str(brief)])
        text = brief.read_text()
        self.assertTrue(text.startswith("The step.\n\n## Go on from"), text)
        return " ".join(text.split())

    def pushed(self):
        """The head of the pull request after a push of the owner's."""
        git(self.origin, "switch", "--quiet", "-C", "feature")
        commit(self.origin, "The owner's", owners="1\n")
        git(self.origin, "switch", "--quiet", "main")
        return git(self.origin, "rev-parse", "feature")

    def test_commits_and_files_of_a_worktree_come_back(self):
        clone = self.runner()
        work = self.root / "work"
        git(clone, "worktree", "add", "--quiet", "-b", "feature", str(work))
        commit(work, "Half of it", a="2\n")
        (work / "b").write_text("2\n")
        (work / "new").write_text("n\n")
        (work / "build").mkdir()
        (work / "build/x").write_text("x")
        (work / "large").write_bytes(b"0" * (unfinished.MOST_BYTES + 1))
        before = git(work, "status", "--porcelain")
        self.assertEqual(self.save(), "saved=true\n")
        self.assertEqual(git(work, "status", "--porcelain"), before)

        clone = self.runner()
        text = self.restore()
        self.assertIn("Branch `unfinished/1`, from run 1, which had it as "
                      "`feature`", text)
        self.assertIn(f"Not kept from `{work}` of run 1: `large` (too "
                      "large, or a repository of its own).", text)
        self.assertNotIn("the pull request's head", text)
        git(clone, "switch", "--quiet", "-c", "feature", "unfinished/1")
        git(clone, "reset", "--quiet", "HEAD^")     # as the brief says
        self.assertEqual(git(clone, "log", "-1", "--format=%s"), "Half of it")
        self.assertEqual(git(clone, "status", "--porcelain").split("\n"),
                         ["M b", "?? new"])

    def test_a_second_limit_loses_nothing_either(self):
        commit(self.runner(), "One", a="2\n")
        self.save(events=call("1", "Bash", {"command": "make"}, "built"))
        # This one was stopped before it changed anything.
        clone = self.runner()
        self.restore()
        git(clone, "switch", "--quiet", "-c", "feature", "unfinished/1")
        self.save()
        clone = self.runner()
        text = self.restore()
        self.assertIn("`unfinished/1`", text)
        self.assertNotIn("`unfinished/2`", text)
        git(clone, "switch", "--quiet", "-c", "feature", "unfinished/1")
        commit(clone, "Two", b="2\n")
        self.save()
        clone = self.runner()
        text = self.restore()
        self.assertLess(text.index("`unfinished/2`, from run 3"),
                        text.index("`unfinished/1`, from run 1"))
        self.assertEqual(git(clone, "log", "--format=%s", "unfinished/2"),
                         "Two\nOne\nMain")
        self.assertEqual(git(clone, "log", "--format=%s", "unfinished/1"),
                         "One\nMain")
        for number in (1, 2, 3):
            self.assertIn(f"saved/{number}.md`", text)
        self.assertIn("built", (self.root / "saved/1.md").read_text())

    def test_each_branch_says_whether_it_lacks_the_new_head(self):
        commit(self.runner(), "One", a="2\n")
        self.save()
        # Stopped at once, on the new head: the work is still the first's.
        head = self.pushed()
        lacks = f"It lacks the pull request's head, which is {head[:12]} now"
        self.runner()
        self.assertIn(lacks, self.restore(head=head))
        self.save(head=head)
        clone = self.runner()
        self.assertEqual(self.restore(head=head).count(lacks), 1)
        # Stopped again before it took the new head in, and then after.
        git(clone, "switch", "--quiet", "-c", "feature", "unfinished/1")
        commit(clone, "Two", b="2\n")
        self.save(head=head)
        clone = self.runner()
        self.assertEqual(self.restore(head=head).count(lacks), 2)
        git(clone, "switch", "--quiet", "-c", "feature", "unfinished/2")
        git(clone, "merge", "--quiet", "--no-edit", head)
        self.save(head=head)
        self.runner()
        text = self.restore(head=head)
        self.assertEqual(text.count(lacks), 2)
        self.assertLess(text.index("`unfinished/3`, from run 4"),
                        text.index("`unfinished/2`, from run 3"))
        self.assertLess(text.index("`unfinished/2`, from run 3"),
                        text.index(lacks))
        # A head that this clone does not have is in none of them. Work
        # without a pull request has none.
        self.assertEqual(self.restore(head=MOVED).count("It lacks"), 3)
        self.assertNotIn("It lacks", self.restore(head=None))

    def test_an_earlier_branch_that_the_agent_deleted_is_done_with(self):
        commit(self.runner(), "One", a="2\n")
        self.save()
        for delete in (("branch", "--quiet", "-D", "unfinished/1"),
                       ("branch", "--quiet", "-m", "unfinished/1", "mine")):
            with self.subTest(delete=delete[2]):
                shutil.copytree(self.root / "saved", self.root / delete[2])
                clone = self.runner()
                self.restore(delete[2])
                git(clone, "switch", "--quiet", "-c", "feature",
                    "unfinished/1")
                git(clone, *delete)
                commit(clone, "Two", b="2\n")
                self.save(delete[2])
                clone = self.runner()
                text = self.restore(delete[2])
                self.assertIn("Branch `unfinished/2`, from run 2, which had "
                              "it as `feature`", text)
                self.assertNotIn("`unfinished/1`", text)
                self.assertEqual(git(clone, "log", "--format=%s",
                                     "unfinished/2"), "Two\nOne\nMain")
                self.assertEqual(git(clone, "branch", "--list",
                                     "unfinished/1"), "")

    def test_an_agent_that_goes_on_in_the_earlier_branch(self):
        clone = self.runner()
        (clone / "a").write_text("2\n")
        self.save()
        clone = self.runner()
        self.assertIn("`git reset HEAD^`", self.restore())
        git(clone, "switch", "--quiet", "unfinished/1")
        git(clone, "reset", "--quiet", "HEAD^")
        commit(clone, "Mine", a="2\n")
        self.save()
        clone = self.runner()
        text = self.restore()
        # Its top commit is the agent's own now, and not one to undo.
        self.assertIn("Branch `unfinished/1`, from run 2. Its head was "
                      f"{git(clone, 'rev-parse', 'unfinished/1')[:12]}.",
                      text)
        self.assertNotIn("git reset HEAD^", text)
        self.assertEqual(text.count("Branch `"), 1)
        # Pushed, it is done with, and nothing brings it back.
        git(clone, "push", "--quiet", "origin", "unfinished/1:feature")
        self.save()
        clone = self.runner()
        self.assertIn("It had changed no file that is not pushed.",
                      self.restore())
        self.assertEqual(git(clone, "branch", "--list", "unfinished/*"), "")

    def test_a_branch_that_no_worktree_has_open_comes_back(self):
        clone = self.runner()
        git(clone, "switch", "--quiet", "-c", "feature")
        commit(clone, "Switched away", a="2\n")
        git(clone, "switch", "--quiet", "main")
        work = self.root / "work"
        git(clone, "worktree", "add", "--quiet", "-b", "removed", str(work))
        commit(work, "Worktree gone", b="2\n")
        git(clone, "worktree", "remove", str(work))
        # One that another saved branch holds is not listed again.
        git(clone, "branch", "same", "feature")
        self.save()
        clone = self.runner()
        text = self.restore()
        for number, name, subject in ((1, "feature", "Switched away"),
                                      (2, "removed", "Worktree gone")):
            self.assertIn(f"Branch `unfinished/{number}`, from run 1, which "
                          f"had it as `{name}`", text)
            self.assertEqual(git(clone, "log", "-1", "--format=%s",
                                 f"unfinished/{number}"), subject)
        self.assertEqual(text.count("Branch `"), 2)

    def test_an_edit_in_the_second_of_the_checkout(self):
        clone = self.runner()
        time.sleep(1.01 - time.time() % 1)
        (clone / "a").unlink()
        git(clone, "checkout", "--quiet", "--", "a")
        (clone / "a").write_text("2\n")
        time.sleep(1.01 - time.time() % 1)
        self.assertEqual(self.save(), "saved=true\n")
        clone = self.runner()
        self.restore()
        self.assertEqual(git(clone, "show", "unfinished/1:a"), "2")

    def test_a_worktree_that_git_cannot_read_costs_only_itself(self):
        clone = self.runner()
        (clone / "a").write_text("2\n")
        work = self.root / "work"
        git(clone, "worktree", "add", "--quiet", "--no-checkout", "-b",
            "empty", str(work))
        self.assertEqual(self.save(), "saved=true\n")
        clone = self.runner()
        text = self.restore()
        self.assertIn(f"Not kept from `{work}` of run 1: what was not "
                      "committed, since git could not read it (", text)
        self.assertEqual(git(clone, "show", "unfinished/1:a"), "2")

    def test_repositories_inside_the_checkout(self):
        clone = self.runner()
        inside = clone / ".claude/worktrees/x"
        git(clone, "worktree", "add", "--quiet", "-b", "feature", str(inside))
        commit(inside, "Inside", a="2\n")
        git(clone, "init", "--quiet", str(clone / "scratch"))
        self.save()
        clone = self.runner()
        text = self.restore()
        # The checkout itself has nothing to keep, so it gets no branch.
        self.assertIn("Branch `unfinished/1`, from run 1, which had it as "
                      "`feature`", text)
        self.assertEqual(text.count("Branch `"), 1)
        self.assertIn("of run 1: `scratch/` (too large, or a repository of "
                      "its own)", text)
        self.assertNotIn("worktrees/x", text)
        self.assertEqual(git(clone, "log", "-1", "--format=%s",
                             "unfinished/1"), "Inside")

    def test_work_that_is_pushed_is_not_kept_again(self):
        clone = self.runner()
        git(clone, "switch", "--quiet", "-c", "feature")
        commit(clone, "Pushed", a="2\n")
        git(clone, "push", "--quiet", "origin", "feature")
        self.assertEqual(self.save(), "saved=true\n")
        self.assertFalse((self.root / "saved/work.bundle").exists())
        self.runner()
        text = self.restore()
        self.assertIn("It had changed no file that is not pushed.", text)
        self.assertIn("saved/1.md`", text)

    def test_a_merge_under_way_is_named(self):
        clone = self.runner()
        git(clone, "switch", "--quiet", "-c", "feature")
        commit(clone, "Mine", a="2\n")
        commit(self.origin, "Theirs", a="3\n")
        git(clone, "fetch", "--quiet")
        with self.assertRaises(subprocess.CalledProcessError):
            git(clone, "merge", "origin/main")
        self.save()
        clone = self.runner()
        theirs = git(self.origin, "rev-parse", "HEAD")
        self.assertIn(f"A merge of {theirs[:12]} was under way",
                      self.restore())
        self.assertIn("<<<<<<<", git(clone, "show", "unfinished/1:a"))

    def session(self, *events, name="project/one.jsonl"):
        """What Claude Code has written of a session so far."""
        file = self.root / "sessions" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("".join(f"{json.dumps(one)}\n" for one in events)
                        + '{"type": "assis')       # cut off in a line

    def cut_off(self, into="saved"):
        """Its step is over, and its action wrote no transcript."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.dict(
                os.environ, LIMIT=""):
            unfinished.main(["save", "--plan", self.plan(), "--transcript",
                             "", "--into", str(self.root / into)])
        return out.getvalue()

    def test_an_agent_that_was_cut_off(self):
        commit(self.runner(), "One", a="2\n")
        # It never started, so there is nothing to go on from.
        self.assertEqual(self.cut_off(), "")
        self.assertFalse((self.root / "saved").exists())
        self.session(*call("1", "Bash", {"command": "make"}, "built"),
                     dict(call("2", "Bash", {"command": "inside"}, "")[0],
                          isSidechain=True))
        self.session({}, name="project/agent-2.jsonl")      # a subagent's
        self.assertEqual(self.cut_off(), "saved=true\n")
        clone = self.runner()
        self.assertIn("was cut off in the middle of its work",
                      self.restore())
        self.assertEqual(git(clone, "log", "-1", "--format=%s",
                             "unfinished/1"), "One")
        record = (self.root / "saved/1.md").read_text()
        self.assertIn("$ make\n\n> built", record)
        self.assertNotIn("inside", record)

    def checkpoint(self, minutes=5, source="unfinished", **plan):
        """One that comes so long after the last. Returns the log."""
        state = self.root / "state"
        if minutes and (state / "last").is_file():
            before = time.time() - minutes * 60
            os.utime(state / "last", (before, before))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            unfinished.main(["checkpoint", "--plan", self.plan(**plan),
                             "--from", str(self.root / source), "--ref",
                             self.REF, "--state", str(state)])
        self.assertEqual(out.getvalue(), "")        # the agent never hears
        log = state / "log"
        return re.sub(r"[\d:]{8} ", "", log.read_text()
                      ) if log.is_file() else ""

    def test_the_work_of_a_lost_runner_comes_back(self):
        clone = self.runner()
        self.session(*call("1", "Bash", {"command": "make"}, "built"))
        self.assertEqual(self.checkpoint(), "")     # it has only begun
        git(clone, "switch", "--quiet", "-c", "feature")
        commit(clone, "One", a="2\n")
        (clone / "b").write_text("2\n")
        self.assertEqual(self.checkpoint(minutes=4), "")
        # Too early, and it leaves the clock as it was.
        self.assertGreater(time.time() - (
            self.root / "state/last").stat().st_mtime, 200)
        self.assertFalse(unfinished.there(self.REF, clone))
        self.assertEqual(self.checkpoint(), "checkpoint: kept\n")
        self.assertTrue(unfinished.there(self.REF, clone))
        # Nothing of it shows in the agent's checkout, nor as a branch.
        self.assertEqual(git(clone, "status", "--porcelain"), "M b")
        for where in (clone, self.origin):
            self.assertEqual(git(where, "branch", "--list", "unfinished/*"),
                             "")
        (clone / "b").write_text("3\n")
        self.checkpoint()

        # The runner is lost here, and so is the next: it has both's work.
        clone = self.runner()
        self.assertIn("was cut off", self.restore("unfinished"))
        self.assertEqual(git(clone, "show", "unfinished/1:b"), "3")
        self.assertEqual(git(clone, "show", "unfinished/1:a"), "2")
        self.assertIn("built", (self.root / "unfinished/1.md").read_text())
        commit(clone, "Two", c="2\n")
        self.checkpoint()
        clone = self.runner()
        text = self.restore("lost twice")
        for number, subject in ((1, "Unfinished: what was "
                                 "not committed yet"), (2, "Two")):
            self.assertIn(f"Branch `unfinished/{number}`, from run {number}",
                          text)
            self.assertEqual(git(clone, "log", "-1", "--format=%s",
                                 f"unfinished/{number}"), subject)

    def test_a_checkpoint_is_of_the_checkout_wherever_the_agent_is(self):
        clone = self.runner()
        self.session({})
        self.checkpoint()
        commit(clone, "One", a="2\n")
        other = self.root / "third_party"
        git(self.root, "init", "--quiet", str(other))
        os.chdir(other)
        self.assertEqual(self.checkpoint(), "checkpoint: kept\n")
        clone = self.runner()
        self.restore("from the ref")
        self.assertEqual(git(clone, "log", "-1", "--format=%s",
                             "unfinished/1"), "One")

    def test_a_checkpoint_shows_no_credential(self):
        token = "ghs_" + "a1B2" * 9
        self.runner()
        self.session(*call("1", "Bash", {"command": "env"},
                           f"GH_TOKEN={token}"))
        self.checkpoint()
        self.checkpoint()
        text = git(self.origin, "show", f"{self.REF}:1.md")
        self.assertIn("> GH_TOKEN=[a credential]", text)
        self.assertNotIn(token, text)

    def test_a_checkpoint_that_fails_only_says_so(self):
        clone = self.runner()
        self.session({})
        self.checkpoint()
        git(clone, "remote", "set-url", "origin", str(self.root / "gone"))
        self.assertRegex(self.checkpoint(), "^checkpoint: fatal: .*gone")
        self.assertFalse(unfinished.there(self.REF, clone))
        # The next one is only due after the same time again.
        self.assertEqual(self.checkpoint(minutes=0).count("checkpoint"), 1)
        with open(self.root / "state/lock", "w") as lock:
            unfinished.fcntl.flock(lock, unfinished.fcntl.LOCK_SH)
            self.assertEqual(self.checkpoint().count("checkpoint"), 1)
        for agent in ("auto-review", "smoke"):
            self.assertEqual(self.checkpoint(agent=agent).count(
                "checkpoint"), 1)

    def test_only_checkpoints_that_no_run_needs_go(self):
        clone = self.runner()
        now = datetime.datetime.now(datetime.timezone.utc)

        def row(run, days=0, **more):
            return dict(more, run=run, time=(now - datetime.timedelta(
                days=days)).isoformat())
        for run in (10, 20, 30, 40, 50, 60):
            git(clone, "push", "--quiet", "origin",
                f"HEAD:refs/checkpoints/{run}/unfinished")
        git(clone, "push", "--quiet", "origin",
            "HEAD:refs/checkpoints/40/unfinished-2")
        log = self.root / "runs.jsonl"
        log.write_text("".join(f"{json.dumps(one)}\n" for one in (
            row(20, days=15, saved="checkpoint"), {"time": now.isoformat()},
            row(30, days=13, saved="checkpoint"), row(40, saved="checkpoint"),
            row(40, slot=2), row(50, saved=True))))
        out = io.StringIO()
        for said in ("Deleted 3 ", "Deleted 0 "):
            with contextlib.redirect_stdout(out):
                unfinished.main(["prune", "--log", str(log)])
            self.assertIn(said, out.getvalue())
        self.assertEqual(
            re.findall("refs/checkpoints/(.*)", git(
                clone, "ls-remote", "origin", "refs/checkpoints/*")),
            # 60 is not in the log yet: it may be at work.
            ["30/unfinished", "40/unfinished", "40/unfinished-2",
             "60/unfinished"])

    def test_a_review_agents_work_is_not_kept(self):
        commit(self.runner(), "One", a="2\n")
        for agent in ("auto-review", "auto-design-review", "auto-improve",
                      "smoke", None):
            self.assertEqual(self.save(agent=agent), "", agent)
        self.assertFalse((self.root / "saved").exists())

    def test_why_it_stopped_is_said(self):
        commit(self.runner(), "One", a="2\n")
        refusal = call("1", "Bash", {"command": "git push origin x"},
                       "remote: Invalid username or token.")
        for number, (limit, events, printed, said) in enumerate((
                (True, [], "saved=true\n", "A usage limit stopped"),
                (True, refusal, "saved=true\nrefused=true\n",
                 "A usage limit stopped"),
                (False, [DENIED, *refusal], "saved=true\nrefused=true\n",
                 "GitHub refused the token or the push"),
                (False, [], "saved=true\n", "stopped before it was done"))):
            into = f"saved-{number}"
            self.assertEqual(self.save(into, events, limit), printed)
            self.assertIn(said, self.restore(into))

    def test_the_record_ends_with_the_whole_report(self):
        report = {"done": False, "summary": "s" * 3000 + "end"}
        self.assertIn("send", unfinished.record(
            call("1", "StructuredOutput", report, "ok")))

    def test_the_record_has_what_was_said_and_run(self):
        text = unfinished.record([
            {"type": "system"}, "odd",
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "The hash is slow."}]}},
            *call("1", "Bash", {"command": "perf stat"}, "1,000 instructions"),
            *call("2", "Read", {"file_path": "a.cpp"}, "int secret_a;"),
            *call("3", "Write", {"file_path": "/tmp/body.md",
                                 "content": "The text"}, "ok"),
            *call("4", "Agent", {"prompt": "Look"}, [
                {"type": "text", "text": "Found it"}]),
            {"type": "assistant", "parent_tool_use_id": "4", "message": {
                "content": [{"type": "text", "text": "inside"}]}},
            *call("5", "Bash", {"command": "log"}, "x" * 9000 + "end")])
        for part in ("The hash is slow.", "$ perf stat",
                     "> 1,000 instructions", '[Read] {"file_path": "a.cpp"}',
                     "[wrote /tmp/body.md]\nThe text", "> Found it",
                     "characters …]", "xend"):
            self.assertIn(part, text)
        for part in ("secret_a", "inside"):
            self.assertNotIn(part, text)
        self.assertLess(len(text), 5000)
        self.assertEqual(unfinished.record(None), "")


    def test_the_record_has_no_credential(self):
        classic, app, pat, claude, runners, plain = (
            "ghp_" + "a1B2" * 9, "ghs_12_eyJh.eyJi-" + "x_Y-" * 9,
            "github_pat_" + "a1_B" * 20, "sk-ant-oat01-" + "a_B-" * 9,
            "eyJhbGci.eyJzdWIi.c2ln-_x", "correct horse battery")
        held = {"GH_TOKEN": classic, "ACTIONS_RUNTIME_TOKEN": runners,
                "MY_PASSWORD": plain, "MY_TOKENS": "32000",
                "MY_FOLDER": "/a/long/enough/folder"}
        shown = " | ".join((classic, app, pat, claude, runners))
        with unittest.mock.patch.dict(os.environ, held):
            text = unfinished.record([
                {"type": "assistant", "message": {"content": [
                    {"type": "text", "text": f"It is {plain}."}]}},
                *call("1", "Bash", {"command": f"use {classic}"},
                      [{"type": "text", "text": shown}]),
                *call("2", "Write", {"file_path": "/x", "content": claude},
                      ""),
                *call("3", "Edit", {"new_string": f"\n{app}"}, ""),
                # Half of one that a cut leaves could still be completed.
                *call("4", "Bash", {"command": "cat"}, "-" * 1480 +
                      classic + "-" * 1600),
                *call("5", "Bash", {"command": "ls"},
                      "/a/long/enough/folder 32000 ghs_short sk-ant-x")])
        for secret in (classic, app, pat, claude, runners, plain):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret[:20], text)
        self.assertIn("It is [a credential].", text)
        self.assertIn("$ use [a credential]", text)
        self.assertIn("> " + " | ".join(["[a credential]"] * 5), text)
        self.assertIn("/a/long/enough/folder 32000 ghs_short sk-ant-x", text)
        # What it looks like is enough, as in the job's own `save`.
        self.assertEqual(unfinished.without_credentials([
            {"a": shown, "b": 1, "c": None}]), [{
                "a": " | ".join(["[a credential]"] * 5), "b": 1, "c": None}])


class RefusedTest(unittest.TestCase):
    """What GitHub answered on 2026-12-25, and what is no refusal."""
    PUSH = "cd repo; git push origin auto/x 2>&1 | tail -n 5"
    READ = "gh api repos/o/r/pulls/1 --jq .state"
    DENIED = "gh: Bad credentials (HTTP 401)"
    EXPIRED = ("remote: Invalid username or token. Password authentication "
               "is not supported for Git operations.\nfatal: Authentication "
               "failed for 'https://github.com/o/r.git/'")
    WORKFLOW = (" ! [remote rejected] x -> x (refusing to allow a GitHub App "
                "to create or update workflow `.github/workflows/ci.yml` "
                "without `workflows` permission)")

    def refused(self, *commands):
        events = [event for number, (command, said) in enumerate(commands)
                  for event in call(str(number), "Bash",
                                    {"command": command}, said)]
        return unfinished.refused(events)

    def test_the_last_thing_it_sent_was_refused(self):
        for command, said in (
                (self.PUSH, self.EXPIRED), (self.PUSH, self.WORKFLOW),
                (self.READ, self.DENIED),
                ("git -C w push", "fatal: unable to access 'x': The "
                 "requested URL returned error: 403")):
            self.assertTrue(self.refused((command, said)), said)
            # What it does afterwards on its own machine changes nothing.
            self.assertTrue(self.refused((command, said), ("ls", "a")), said)

    def test_a_read_that_works_does_not_get_over_a_refused_push(self):
        # The token is good, but may not push a workflow file.
        self.assertTrue(self.refused((self.PUSH, self.WORKFLOW),
                                     (self.READ, "open")))
        self.assertTrue(self.refused((self.PUSH, self.EXPIRED),
                                     (self.READ, self.DENIED),
                                     (self.READ, "open")))
        self.assertTrue(self.refused((self.READ, self.DENIED),
                                     (self.PUSH, self.WORKFLOW),
                                     (self.READ, "open")))

    def test_only_a_push_that_went_through_gets_over_a_refused_one(self):
        # The brief has the agent commit after a refusal, and say why.
        for command in ('git commit -qm "Keep the fix whose push GitHub '
                        'refused"', "git stash push -u",
                        "git commit -m 'Keep what git push did not take'",
                        "git log --oneline --grep push"):
            self.assertTrue(self.refused((self.PUSH, self.WORKFLOW),
                                         (command, "ok")), command)
        self.assertTrue(self.refused(
            (self.READ, self.DENIED),
            ('git commit -m "Keep what gh pr create did not take"', "ok")))
        for command in ("git push", "git add -A && git push -q origin x",
                        "git -C w -c a.b=c --no-pager push origin x",
                        "if ! git push; then echo no; fi",
                        "cd w\ntimeout 60 git push",
                        'said="$(git push 2>&1)"; echo "$said"'):
            self.assertFalse(self.refused((self.PUSH, self.WORKFLOW),
                                          (command, "x -> x")), command)
            self.assertTrue(self.refused((command, self.WORKFLOW)), command)
        self.assertTrue(self.refused(("cd w\n" + self.READ, self.DENIED)))

    def test_text_in_a_command_is_no_push(self):
        text = "Keep the fix\n\nGitHub refused\ngit push origin x."
        for command in (
                f"git commit -qm '{text}'", f'git commit -qm "{text}"',
                f"cat > answer.md <<'EOF'\nIt's {text}\nEOF",
                f"cat > a.md <<EOF && cat a.md\n{text}\nEOF\nls",
                f'git commit -m "$(cat <<\'EOF\'\n{text}\nEOF\n)"',
                f'git commit -m "$(date) {text}"',
                "cat > a.md <<E\nEnd\ngit push\nE", "echo '$(git push)'",
                "ls  # then git push"):
            self.assertTrue(self.refused((self.PUSH, self.WORKFLOW),
                                         (command, "ok")), command)

    def test_a_push_beside_text_is_one(self):
        for command in (
                'GIT_TRACE="" git push', 'git -c user.name="a b" push',
                "git -C 'my folder' push", 'bash -c "git push"',
                "timeout 60 sh -ec 'cd w; git push origin x'",
                'said="$(git push "$remote" 2>&1)"',
                "# The branch's own\ngit push\necho 'ok'",
                "git show x#1; git push",
                "echo it\\'s; git push; echo 'ok'", "git \\\n  push",
                "cat > a.md <<'EOF' && git push\nIt's text\nEOF",
                "cat > a.md <<EOF\nIt's text\nEOF\ngit push",
                "cat <<< 'text'\ngit push", "x=$((1 << n))\ngit push"):
            self.assertTrue(self.refused((command, self.WORKFLOW)), command)
            self.assertFalse(self.refused((self.PUSH, self.WORKFLOW),
                                          (command, "x -> x")), command)

    def test_what_is_no_refusal(self):
        for commands in (
                [], [(self.PUSH, "To github.com\n   1..2  x -> x")],
                # Got over: the next push went through.
                [(self.PUSH, self.EXPIRED), (self.PUSH, "x -> x")],
                [(self.READ, self.DENIED), (self.PUSH, "x -> x")],
                [(self.READ, self.DENIED), (self.READ, "open")],
                # Behind its branch: the agent merges and pushes again.
                [(self.PUSH, " ! [rejected] x -> x (fetch first)")],
                # A file or a log that only names one.
                [("cat autoloop/engine/unfinished.py", self.EXPIRED)]):
            self.assertFalse(self.refused(*commands), commands)
        for events in (None, "odd", ["odd", {}, DENIED, {
                "type": "user", "message": {"content": "git push"}}]):
            self.assertFalse(unfinished.refused(events))


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        text = (ROOT / ".github/workflows/automation.yml").read_text()
        parts = re.split(r"\n(?=  [a-z_0-9]+:\n)", text)
        self.jobs = {part.split(":")[0].strip(): part.split("\n      - ")
                     for part in parts}

    def test_both_agent_jobs_bring_it_back_and_keep_it(self):
        for job, suffix, file in (("agent", "", ""), ("agent_2", "_2", "-2")):
            steps = self.jobs[job]

            def at(start, steps=steps):
                found = [number for number, step in enumerate(steps)
                         if start in step]
                self.assertEqual(len(found), 1, start)
                return found[0]
            order = [at(start) for start in (
                "name: plan\n", "name: Take the work of an earlier run",
                "name: Bring it back", "name: Read the brief",
                "name: Have its work kept while it goes on",
                "name: Run the agent", "name: Tell a usage limit",
                "name: Keep the work that is not pushed",
                f"name: unfinished{file}\n")]
            self.assertEqual(order, sorted(order))
            take, back = steps[order[1]], steps[order[2]]
            self.assertIn(f"outputs.unfinished{suffix} != ''", take)
            self.assertIn(f"run-id: ${{{{ needs.decide.outputs.unfinished"
                          f"{suffix} }}}}", take)
            self.assertIn(f"name: ${{{{ needs.decide.outputs.unfinished_from"
                          f"{suffix} }}}}", take)
            # From the checkpoint too, when there is no artifact.
            self.assertIn(f"if: needs.decide.outputs.unfinished{suffix} "
                          "!= ''", back)
            self.assertIn(f"REF: refs/checkpoints/${{{{ needs.decide.outputs."
                          f"unfinished{suffix} }}}}/${{{{ needs.decide."
                          f"outputs.unfinished_from{suffix} }}}}\n", back)
            for part in (f"plan/plan{file}.json", f"plan/brief{file}.md"):
                self.assertIn(part, back)
            # The agent is cut off while there is time to keep its work.
            agent = steps[order[5]]
            self.assertIn("settings: ${{ steps.checkpoints.outputs.settings "
                          "}}\n", agent)
            limits = [int(re.search(r"\n +timeout-minutes: (\d+)\n",
                                    text)[1]) for text in (agent, steps[0])]
            self.assertGreaterEqual(limits[1] - limits[0], 15)
            keep = steps[order[7]]
            self.assertIn(
                "always() && (steps.claude.outputs.execution_file != '' ||\n"
                "          contains(fromJSON('[\"failure\", \"cancelled\"]'), "
                "steps.claude.outcome)) &&\n"
                "          fromJSON(steps.claude.outputs.structured_output "
                "|| '{}').done != true", keep)
            self.assertIn("LIMIT: ${{ steps.usage.outputs.limit }}", keep)
            # The agent may have changed the copy in the checkout.
            self.assertIn('git show "${GITHUB_SHA}:autoloop/engine/'
                          'unfinished.py" | python3 -I - save', keep)
            self.assertIn(f"plan/plan{file}.json", keep)
            # None of it may fail the run: the agent then starts over.
            for number in (*order[1:3], *order[7:]):
                self.assertIn("continue-on-error: true", steps[number])
            for name in ("saved", "refused"):
                self.assertIn(f"{name}: ${{{{ steps.unfinished.outputs."
                              f"{name} }}}}", steps[0])
                self.assertIn(f"{name.upper()}: ${{{{ needs.{job}.outputs."
                              f"{name} }}}}", "\n".join(self.jobs["record"]))
        for name in ("unfinished", "unfinished_from", "unfinished_2",
                     "unfinished_from_2"):
            self.assertIn(f"{name}: ${{{{ steps.plan.outputs.{name} }}}}",
                          "\n".join(self.jobs["decide"]))

    def test_the_hook_calls_the_checkpoint_of_its_own_job(self):
        for job, file in (("agent", ""), ("agent_2", "-2")):
            step, = (step for step in self.jobs[job]
                     if "        id: checkpoints\n" in step)
            with tempfile.TemporaryDirectory() as folder:
                out = Path(folder) / "out"
                subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", textwrap.dedent(
                        step.split("        run: |\n")[1])],
                    cwd=ROOT, check=True, env=dict(
                        os.environ, RUNNER_TEMP=folder, GITHUB_RUN_ID="77",
                        GITHUB_OUTPUT=str(out)))
                name, settings = out.read_text().split("=", 1)
                self.assertEqual((name, settings.count("\n")),
                                 ("settings", 1))
                hook, = json.loads(settings)["hooks"]["PostToolUse"]
                call_, = hook["hooks"]
                self.assertIs(call_["async"], True)
                self.assertRegex("Bash", hook["matcher"])
                # As Claude Code runs it, for an agent that keeps nothing.
                plan = Path(folder) / f"plan/plan{file}.json"
                plan.parent.mkdir()
                plan.write_text('{"agent": "smoke"}')
                subprocess.run(["sh", "-c", call_["command"]], check=True)
                plan.write_text('{"agent": "auto-fix"}')
                subprocess.run(["sh", "-c", call_["command"]], check=True)
                self.assertTrue((Path(folder) / "checkpoint/last").is_file())
                self.assertIn(unfinished.ref_of(
                    77, coordinator.artifact_of(
                        {"slot": 2} if file else {})) + "'",
                    call_["command"])

    def test_only_a_usage_limit_leaves_a_failed_agents_job_green(self):
        for job in ("agent", "agent_2"):
            steps = self.jobs[job]
            agent, = (step for step in steps if "        id: claude\n" in step)
            self.assertIn("\n        continue-on-error: true\n", agent)
            last = steps[-1]
            self.assertIn("name: Fail unless a usage limit stopped", last)
            self.assertIn("if: always() && steps.claude.outcome == "
                          "'failure'", last)
            script = textwrap.dedent(last.split("        run: |\n")[1])
            for limit, code in (("true", 0), ("", 1), ("false", 1)):
                self.assertEqual(subprocess.run(
                    ["bash", "-c", script], env={"LIMIT": limit},
                    capture_output=True, check=False).returncode, code)

    def test_the_script_needs_no_module_of_the_repository(self):
        folder = Path(__file__).parent
        out = subprocess.run(
            [sys.executable, "-I", "-", "save", "--help"], cwd=folder,
            input=(folder / "unfinished.py").read_text(), check=True,
            capture_output=True, text=True).stdout
        self.assertIn("--transcript", out)

    def test_these_agents_and_no_review_agent(self):
        self.assertEqual(set(unfinished.AGENTS),
                         {"auto-fix", "auto-design", "auto-research"})
        self.assertFalse(set(unfinished.AGENTS) &
                         set(coordinator.REVIEW_AGENTS))


class FoundTest(unittest.TestCase):
    """coordinator.unfinished: whose work a run goes on from."""
    PLAN = {"agent": "auto-fix", "action": "fix", "pr": 7, "loop": "review",
            "head": HEAD}

    def found(self, *rows, plan=None):
        """The number of the row whose work is found, or None."""
        return (coordinator.unfinished(plan or self.PLAN, [
            dict(self.PLAN, provider="claude", run=number, **row)
            if "agent" not in row else dict(self.PLAN, run=number, **row)
            for number, row in enumerate(rows, 1)]) or {}).get("run")

    def test_the_last_run_of_the_step_decides(self):
        stopped, waited = {"outcome": "usage-limit"}, {
            "agent": None, "outcome": "quota-wait"}
        self.assertIsNone(self.found())
        self.assertEqual(self.found(stopped), 1)
        self.assertEqual(self.found(stopped, waited, waited), 1)
        self.assertEqual(self.found(stopped, dict(stopped, slot=2)), 2)
        for outcome in ("success", "no-progress"):
            self.assertIsNone(self.found(stopped, {"outcome": outcome}))
        # A run that was lost before it saved anything hides nothing: what
        # it went on from itself is still there.
        for outcome in ("failure", "cancelled"):
            lost = {"outcome": outcome}
            self.assertIsNone(self.found(lost))
            self.assertEqual(self.found(stopped, lost, lost), 1)
            self.assertIsNone(self.found(stopped, {"outcome": "success"},
                                         lost))
            self.assertIsNone(self.found(stopped, dict(
                lost, next="opened #9")))
        # Whatever its outcome, when its line says that work was saved.
        for outcome in ("refused", "unfinished", "no-progress", "success",
                        "failure"):
            for saved in (True, "checkpoint"):
                self.assertEqual(
                    self.found({"outcome": outcome, "saved": saved}), 1)
        # Its own push may have moved the head before the limit came.
        self.assertEqual(self.found(dict(stopped, head=MOVED)), 1)

    def test_other_work_is_left_alone(self):
        stopped = {"outcome": "usage-limit"}
        for other in ({"pr": 8}, {"loop": "research"}):
            self.assertIsNone(self.found(dict(stopped, **other)))
            # And it does not hide the step's own.
            self.assertEqual(
                self.found(stopped, {"outcome": "success", **other}), 1)
        for other in ({"action": "close"}, {"provider": "other"}):
            self.assertIsNone(self.found(dict(stopped, agent="auto-fix",
                                              **other)))
        plan = dict(self.PLAN, agent="auto-review")
        self.assertIsNone(coordinator.unfinished(
            plan, [dict(plan, run=1, outcome="usage-limit")]))

    def test_a_step_after_a_review_is_another_one(self):
        stopped = {"outcome": "usage-limit"}
        for agent in ("auto-review", "auto-design-review"):
            # A limit can also come once the review is posted.
            for outcome in ("success", "usage-limit"):
                review = {"agent": agent, "action": "review",
                          "provider": "claude", "outcome": outcome}
                self.assertIsNone(self.found(stopped, review))
                self.assertEqual(self.found(review, stopped), 2)
                self.assertEqual(self.found(stopped, dict(review, pr=8)), 1)
        # One that waited for the quota never started.
        self.assertEqual(self.found(stopped, {
            "agent": None, "action": "review", "outcome": "quota-wait"}), 1)

    def planned(self, decision, loop, main=HEAD):
        plan = coordinator.plan(
            dict(decision, pr=None), kind="scheduled", mode="live", log=[],
            now=datetime.datetime(2026, 12, 25, tzinfo=datetime.timezone.utc),
            main_sha=main, run_number=42)
        self.assertIn(plan["agent"], unfinished.AGENTS)
        return dict(plan, loop=loop)

    def stopped(self, plan, after=None):
        """The log after a limit stopped it, as Record writes the line."""
        return [json.loads(json.dumps(coordinator.log_line(
            plan, "usage-limit", run={"run": 5, "attempt": 1}, report={},
            after=after)))]

    def test_new_work_goes_on_with_the_same_kind(self):
        phase = {"design": "pub-sub", "number": 1}
        decisions = [
            {"action": "implement", "phase": phase},
            {"action": "implement", "phase": dict(phase, number=2)},
            {"action": "implement"}, {"action": "upgrade"},
            {"action": "design"}]
        plans = [self.planned(one, "research") for one in decisions]
        plans.append(dict(plans[2], focus="performance"))
        for plan in plans:
            log = self.stopped(plan, after=plan["key"])
            for other in plans:
                self.assertEqual(coordinator.unfinished(other, log),
                                 log[0] if other is plan else None,
                                 (plan, other))

    def test_new_work_whose_pull_request_is_open_is_done(self):
        plan = self.planned({"action": "implement"}, "research")
        self.assertIsNone(coordinator.unfinished(
            plan, self.stopped(plan, after="opened #300")))

    def test_a_repair_of_main_goes_on_with_the_same_commit(self):
        def repair(action, commit, main=HEAD):
            branch = f"auto/{action}-{commit}"
            return self.planned(
                {"action": action, "fix_branch": branch}
                if action == "fix-flake" else
                {"action": action, "failure": {"fix_branch": branch}},
                "review", main)
        for action in ("fix-ci", "fix-flake"):
            log = self.stopped(repair(action, "1234567"))
            # Main may move on while the repair waits.
            self.assertEqual(coordinator.unfinished(
                repair(action, "1234567", MOVED), log), log[0])
            self.assertIsNone(coordinator.unfinished(
                repair(action, "89abcde"), log))


if __name__ == "__main__":
    unittest.main()

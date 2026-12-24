"""Tests for unfinished.py: the work of an agent that a usage limit stopped,
saved by one run and brought back by the next."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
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


class SavedTest(unittest.TestCase):
    """Each run has a clone of its own, as each runner has."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        self.root = Path(folder.name).resolve()
        self.origin = self.root / "origin"
        git(self.root, "init", "--quiet", str(self.origin))
        commit(self.origin, "Main", a="1\n", b="1\n", **{".gitignore":
                                                         "build/\n"})
        self.runs = 0

    def runner(self):
        """A new clone, with nothing of an earlier one, as the current
        folder."""
        self.runs += 1
        clone = self.root / f"clone-{self.runs}"
        git(self.root, "clone", "--quiet", str(self.origin), str(clone))
        os.chdir(clone)
        return clone

    def plan(self, **more):
        path = self.root / "plan.json"
        path.write_text(json.dumps({
            "agent": "auto-fix", "action": "fix", "pr": 7, "head": HEAD,
            "branch": "feature", "time": "2026-12-25T01:00:00+00:00", **more}))
        return str(path)

    def save(self, into="saved", events=(), **plan):
        transcript = self.root / "transcript.json"
        transcript.write_text(json.dumps(list(events)))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            unfinished.main(["save", "--plan", self.plan(**plan),
                             "--transcript", str(transcript), "--into",
                             str(self.root / into)])
        return out.getvalue()

    def restore(self, source="saved", **plan):
        brief = self.root / "brief.md"
        brief.write_text("The step.\n")
        unfinished.main(["restore", "--plan", self.plan(**plan), "--from",
                         str(self.root / source), "--brief", str(brief)])
        text = brief.read_text()
        self.assertTrue(text.startswith("The step.\n\n## Go on from"), text)
        return " ".join(text.split())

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
        self.assertIn("Too large to keep: `large`.", text)
        self.assertNotIn("The pull request's head was", text)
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
        text = self.restore(head=MOVED)
        self.assertIn("`unfinished/1`", text)
        self.assertNotIn("`unfinished/2`", text)
        self.assertIn("The pull request's head was aaaaaaaaaaaa then and is "
                      "bbbbbbbbbbbb now", text)
        git(clone, "switch", "--quiet", "-c", "feature", "unfinished/1")
        commit(clone, "Two", b="2\n")
        self.save()
        clone = self.runner()
        text = self.restore()
        self.assertLess(text.index("`unfinished/2`, from run 3"),
                        text.index("`unfinished/1`, from run 1"))
        self.assertEqual(git(clone, "log", "--format=%s", "unfinished/2"),
                         "Two\nOne\nMain")
        for number in (1, 2, 3):
            self.assertIn(f"saved/{number}.md`", text)
        self.assertIn("built", (self.root / "saved/1.md").read_text())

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

    def test_a_review_agents_work_is_not_kept(self):
        commit(self.runner(), "One", a="2\n")
        for agent in ("auto-review", "auto-design-review", "auto-improve",
                      "smoke", None):
            self.assertEqual(self.save(agent=agent), "", agent)
        self.assertFalse((self.root / "saved").exists())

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
            self.assertIn("if: steps.earlier.outcome == 'success'", back)
            for part in (f"plan/plan{file}.json", f"plan/brief{file}.md"):
                self.assertIn(part, back)
            keep = steps[order[6]]
            self.assertIn("if: always() && steps.usage.outputs.limit == "
                          "'true'", keep)
            # The agent may have changed the copy in the checkout.
            self.assertIn('git show "${GITHUB_SHA}:.claude/automation/'
                          'unfinished.py" | python3 -I - save', keep)
            self.assertIn(f"plan/plan{file}.json", keep)
            # None of it may fail the run: the agent then starts over.
            for number in (*order[1:3], *order[6:]):
                self.assertIn("continue-on-error: true", steps[number])
        for name in ("unfinished", "unfinished_from", "unfinished_2",
                     "unfinished_from_2"):
            self.assertIn(f"{name}: ${{{{ steps.plan.outputs.{name} }}}}",
                          "\n".join(self.jobs["decide"]))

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
        return coordinator.unfinished(plan or self.PLAN, [
            dict(self.PLAN, provider="claude", run=number, **row)
            if "agent" not in row else dict(self.PLAN, run=number, **row)
            for number, row in enumerate(rows, 1)])

    def test_the_last_run_of_the_step_decides(self):
        stopped, waited = {"outcome": "usage-limit"}, {
            "agent": None, "outcome": "quota-wait"}
        self.assertIsNone(self.found())
        self.assertEqual(self.found(stopped), (1, "unfinished"))
        self.assertEqual(self.found(stopped, waited, waited),
                         (1, "unfinished"))
        self.assertEqual(self.found(stopped, dict(stopped, slot=2)),
                         (2, "unfinished-2"))
        for outcome in ("success", "failure", "no-progress"):
            self.assertIsNone(self.found(stopped, {"outcome": outcome}))
        # Its own push may have moved the head before the limit came.
        self.assertEqual(self.found(dict(stopped, head=MOVED)),
                         (1, "unfinished"))

    def test_other_work_is_left_alone(self):
        stopped = {"outcome": "usage-limit"}
        for other in ({"pr": 8}, {"loop": "research"}):
            self.assertIsNone(self.found(dict(stopped, **other)))
            # And it does not hide the step's own.
            self.assertEqual(
                self.found(stopped, {"outcome": "success", **other}),
                (1, "unfinished"))
        for other in ({"action": "close"}, {"provider": "codex"}):
            self.assertIsNone(self.found(dict(stopped, agent="auto-fix",
                                              **other)))
        for plan in (dict(self.PLAN, agent="auto-review"),
                     dict(self.PLAN, provider="codex")):
            self.assertIsNone(coordinator.unfinished(
                plan, [dict(plan, run=1, outcome="usage-limit")]))

    def test_new_work_goes_on_with_the_same_kind(self):
        plan = {"agent": "auto-research", "action": "implement", "pr": None,
                "loop": "research", "focus": "feature",
                "phase": {"design": "pub-sub", "number": 1}}
        row = dict(plan, run=5, outcome="usage-limit")
        self.assertEqual(coordinator.unfinished(plan, [row]),
                         (5, "unfinished"))
        for change in ({"action": "upgrade"}, {"focus": "performance"},
                       {"phase": {"design": "pub-sub", "number": 2}},
                       {"phase": None}):
            self.assertIsNone(coordinator.unfinished(
                dict(plan, **change), [row]), change)


if __name__ == "__main__":
    unittest.main()

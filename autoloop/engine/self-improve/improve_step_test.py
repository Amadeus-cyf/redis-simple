#!/usr/bin/env python3
"""Tests of improve_step.py: when the week's improvement is due, what it
works from, and what its pull request may not change.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import ast
import datetime
import os
import sys
import unittest
from unittest.mock import patch
import urllib.parse

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import coordinator  # noqa: E402
import improve_step  # noqa: E402
from gh_rest import RestError  # noqa: E402

UTC = datetime.timezone.utc
# 01:07 on Sunday 2026-12-20 in Tokyo, and the Tuesday after it.
SUNDAY = datetime.datetime(2026, 12, 19, 16, 7, tzinfo=UTC)
TUESDAY = datetime.datetime(2026, 12, 21, 16, 7, tzinfo=UTC)
REPOSITORY = improve_step.REPOSITORY
FIXES, IDEAS = improve_step.TRACKS
BASE = f"repos/{REPOSITORY}"
MAIN = "c" * 40
OPEN = f"{BASE}/pulls?state=open"
CLOSED = f"{BASE}/pulls?state=closed&sort=updated&direction=desc&per_page=100"
CI = f"{BASE}/actions/workflows/ci.yml/runs?branch=main&per_page=30"
HEAD = f"{BASE}/git/ref/heads/main"
with open(os.path.join(coordinator.ROOT, improve_step.GUARDED),
          encoding="utf-8") as file:
    COORDINATOR = file.read()
CAP = f"DAILY_AGENT_CAP = {coordinator.DAILY_AGENT_CAP}\n"


def ago(days=0, hours=0, now=SUNDAY):
    return (now - datetime.timedelta(days=days, hours=hours)).isoformat()


def record(days=1, **fields):
    line = {"time": ago(days), "mode": "live", "kind": "hourly",
            "outcome": "success", "action": "fix", "pr": 7, "run": 99,
            "agent": "auto-fix"}
    line.update(fields)
    return line


def pull(number, branch="feature", labels=("auto-loop",), state="open",
         created=None, closed=None, merged=None, title="A change",
         repository=REPOSITORY):
    return {"number": number, "title": title, "state": state,
            "head": {"ref": branch, "sha": f"{number:040d}",
                     "repo": {"full_name": repository}},
            "labels": [{"name": name} for name in labels],
            "created_at": created or ago(20), "updated_at": ago(1),
            "closed_at": closed, "merged_at": merged}


def post(body, login="Amadeus-cyf", association="OWNER", days=1):
    return {"body": body, "user": {"login": login},
            "author_association": association, "created_at": ago(days),
            "html_url": "https://github.com/x"}


class FakeRest:
    """GitHub's answers by path. A pull request's files and posts default
    to none."""

    def __init__(self, responses, error=None):
        self.responses = responses
        self.error = error
        self.paths = []

    def get(self, path):
        self.paths.append(path)
        if self.error:
            raise self.error
        if path not in self.responses and path.endswith(
                ("/files", "/comments", "/reviews")):
            return []
        return self.responses[path]

    def get_all(self, path):
        return self.get(path)


def green(responses=None, opened=(), closed=()):
    answer = {OPEN: list(opened), CLOSED: list(closed),
              CI: {"workflow_runs": [{"status": "completed",
                                      "conclusion": "success",
                                      "created_at": ago(1), "head_sha": MAIN,
                                      "html_url": "https://ci"}]},
              HEAD: {"object": {"sha": MAIN}}}
    answer.update(responses or {})
    return answer


class ForbiddenTest(unittest.TestCase):
    def names(self, *names, status="modified"):
        return improve_step.forbidden([{"filename": name, "status": status}
                                       for name in names])

    def test_each_path_it_may_not_change_is_there(self):
        # A file that moves would otherwise lose its protection.
        for path in (*improve_step.FORBIDDEN, *improve_step.EVAL_INPUTS):
            self.assertTrue(os.path.exists(os.path.join(
                coordinator.ROOT, path)), path)

    def test_what_judges_or_limits_the_automation_stays_the_owners(self):
        self.assertEqual(self.names(
            ".github/workflows/ci.yml", ".github/dependabot.yml",
            "scripts/measure/judge_benchmark.py",
            ".claude/agents/auto-improve.md",
            ".claude/agents/auto-design.md",
            ".claude/agents/auto-design-review.md",
            "autoloop/engine/self-improve/improve_step.py",
            "autoloop/engine/change_judge.py",
            "autoloop/engine/self-improve/improve_evals.py",
            "autoloop/engine/self-improve/improve_units.py",
            "autoloop/engine/rule_evals.py",
            "autoloop/redis/case-check.md",
            "autoloop/engine/eval_change.py",
            "autoloop/engine/eval_verdicts.py",
            "autoloop/engine/review-fix/eval_review.py",
            "autoloop/engine/auto-research/eval_implement.py"), [
            ".claude/agents/auto-design-review.md",
            ".claude/agents/auto-design.md",
            ".claude/agents/auto-improve.md",
            ".github/", "autoloop/engine/auto-research/eval_implement.py",
            "autoloop/engine/change_judge.py",
            "autoloop/engine/eval_change.py",
            "autoloop/engine/eval_verdicts.py",
            "autoloop/engine/review-fix/eval_review.py",
            "autoloop/engine/rule_evals.py",
            "autoloop/engine/self-improve/improve_evals.py",
            "autoloop/engine/self-improve/improve_step.py",
            "autoloop/engine/self-improve/improve_units.py",
            "autoloop/redis/case-check.md",
            "scripts/measure/"])

    def test_a_definition_is_its_only_with_an_evaluation(self):
        # No evaluation, no proof: such a change would stay unmeasured.
        folder = os.path.join(coordinator.ROOT, ".claude", "agents")
        for name in sorted(os.listdir(folder)):
            path = f".claude/agents/{name}"
            proven = path in coordinator.improve_evals.DEFINITIONS
            self.assertEqual(self.names(path) == [], proven, path)

    def test_the_rest_of_the_automation_is_its_to_change(self):
        self.assertEqual(self.names(
            ".claude/agents/auto-fix.md", "autoloop/engine/next_step.py",
            "autoloop/engine/review-fix/review_step.py",
            "autoloop/engine/eval_change_test.py", "CLAUDE.md",
            ".claude/skills/pre-pr-check/SKILL.md", "docs/development.md",
            "autoloop/engine/coordinator.py"), [])

    def test_nothing_but_the_automation_and_docs_is_its_to_change(self):
        # auto-improve.md: never the server, its tests or its build.
        names = (".claude/settings.json", "CMakeLists.txt",
                 "scripts/server_unchanged.sh", "server/db/db.cpp")
        self.assertEqual(self.names(*names), [
            f"{name} (not the automation's)" for name in names])

    def test_an_evaluation_gets_new_inputs_but_keeps_its_old_ones(self):
        task = "autoloop/redis/eval/change-tasks/new-task/task.json"
        review = "autoloop/redis/review-fix/eval/review-tasks/a/x.json"
        self.assertEqual(self.names(task, review, status="added"), [])
        for status in ("modified", "removed", "renamed"):
            self.assertEqual(self.names(task, status=status),
                             [f"{task} ({status})"])
        moved = {"filename": "notes/rubric.md", "status": "renamed",
                 "previous_filename":
                 "autoloop/redis/eval/change-rubric.md"}
        self.assertEqual(improve_step.forbidden([moved]), [
            "autoloop/redis/eval/change-rubric.md (renamed)"])

    def test_the_coordinators_caps_and_guardrails_are_compared(self):
        files = [{"filename": improve_step.GUARDED, "status": "modified"}]
        same = COORDINATOR.replace("def plan(", "def plan_(")
        self.assertEqual(improve_step.forbidden(files, same, COORDINATOR),
                         [])
        raised = COORDINATOR.replace(CAP, "DAILY_AGENT_CAP = 40\n")
        self.assertNotEqual(raised, COORDINATOR)
        self.assertEqual(improve_step.forbidden(files, raised, COORDINATOR),
                         ["coordinator.DAILY_AGENT_CAP"])
        # So does a cap that is not a number of its own.
        longer = COORDINATOR.replace("STOPS = STEP_ATTEMPTS - 1",
                                     "STOPS = 50")
        self.assertNotEqual(longer, COORDINATOR)
        self.assertEqual(improve_step.forbidden(files, longer, COORDINATOR),
                         ["coordinator.STOPS"])
        # A value that is no longer a literal counts as changed too.
        computed = COORDINATOR.replace(CAP, "DAILY_AGENT_CAP = 6 * 2\n")
        self.assertEqual(improve_step.forbidden(files, computed, COORDINATOR),
                         ["coordinator.DAILY_AGENT_CAP"])
        loosened = COORDINATOR.replace("- The owner merges.", "- Merge.")
        self.assertEqual(improve_step.forbidden(files, loosened, COORDINATOR),
                         ["coordinator.HARD_RULES"])
        # A second binding anywhere counts, however it is written.
        for added in ("MAX_AUTO += 3", "MAX_AUTO: int = 5",
                      "MAX_AUTO, LIMIT = 5, 1", "del MAX_AUTO",
                      "def more():\n    global MAX_AUTO\n    MAX_AUTO = 5",
                      "if True:\n    (MAX_AUTO := 5)",
                      "if (MAX_AUTO := 5):\n    pass",
                      "while (MAX_AUTO := 5) > 5:\n    pass",
                      "for MAX_AUTO in (5,):\n    pass",
                      "with open('x') as MAX_AUTO:\n    pass",
                      "def f(x=(MAX_AUTO := 5)):\n    pass",
                      "try:\n    pass\nexcept E as MAX_AUTO:\n    pass",
                      "match 5:\n    case MAX_AUTO:\n        pass",
                      "match [5]:\n    case [*MAX_AUTO]:\n        pass",
                      "match {}:\n    case {**MAX_AUTO}:\n        pass",
                      "import sys as MAX_AUTO",
                      "from x import y as MAX_AUTO",
                      "from x import MAX_AUTO"):
            with self.subTest(added=added):
                self.assertEqual(improve_step.forbidden(
                    files, COORDINATOR + "\n" + added + "\n", COORDINATOR),
                    ["coordinator.MAX_AUTO"])
        # A star import may bind any of them.
        self.assertEqual(improve_step.forbidden(
            files, COORDINATOR + "\nfrom x import *\n", COORDINATOR),
            sorted(f"coordinator.{name}" for name in improve_step.GUARDS))
        # The function that applies a limit counts as the limit does.
        for name in ("protected_paths", "capped", "keeps_turn"):
            body = COORDINATOR.split(f"\ndef {name}(", 1)[1].split(
                "\n\n\n", 1)[0]
            off = COORDINATOR.replace(body, body.split(":\n", 1)[0] +
                                      ":\n    pass")
            self.assertNotEqual(off, COORDINATOR)
            self.assertEqual(improve_step.forbidden(files, off, COORDINATOR),
                             [f"coordinator.{name}"])
        # The check itself and the agent's rules are the owner's too.
        unchecked = COORDINATOR.replace(
            "protected = improve_step.forbidden(files, head_source, "
            "base_source)", "protected = []")
        self.assertNotEqual(unchecked, COORDINATOR)
        self.assertEqual(improve_step.forbidden(files, unchecked, COORDINATOR),
                         ["coordinator.pull_facts"])
        looser = COORDINATOR.replace("Never make a failure go away by "
                                     "weakening", "Avoid weakening")
        self.assertNotEqual(looser, COORDINATOR)
        self.assertEqual(improve_step.forbidden(files, looser, COORDINATOR),
                         ["coordinator.improve_brief"])
        # Nothing is evaluated: a value that would raise is just different.
        broken = COORDINATOR.replace(CAP, "DAILY_AGENT_CAP = {[1]: 2}\n")
        self.assertEqual(improve_step.forbidden(files, broken, COORDINATOR),
                         ["coordinator.DAILY_AGENT_CAP"])
        # A file that does not parse, or is gone, keeps none of them.
        self.assertEqual(improve_step.forbidden(files, "def (", COORDINATOR),
                         sorted(f"coordinator.{name}"
                                for name in improve_step.GUARDS))

    def test_every_limit_is_on_the_list(self):
        # The other tests look only at the names that are there, so one that
        # is dropped would be the automation's to change.
        self.assertEqual(set(improve_step.GUARDS), {
            "PROTECTED", "HARD_RULES", "DAILY_AGENT_CAP", "DAILY_FAILURE_CAP",
            "STEP_ATTEMPTS", "STOPS", "DISPATCH_LIMIT", "AGAIN_LIMIT",
            "MAX_AUTO", "ALERT_STREAK", "keeps_turn", "capped", "tried_today",
            "ahead_of_pace", "paced", "protected_paths", "pull_facts",
            "improve_brief", "TRACK_BRIEFS", "proposals", "nits_brief"})

    def test_each_guard_is_defined_once_on_main(self):
        # A renamed constant or function would otherwise leave the check
        # comparing nothing with nothing.
        found = improve_step.bindings(COORDINATOR)
        self.assertEqual(set(found), set(improve_step.GUARDS))
        top = {}
        for node in ast.parse(COORDINATOR).body:
            if isinstance(node, ast.FunctionDef):
                top[node.name] = ast.dump(node)
            elif (isinstance(node, ast.Assign) and
                  isinstance(node.targets[0], ast.Name)):
                top[node.targets[0].id] = ast.dump(node)
        for name in improve_step.GUARDS:
            self.assertEqual(found[name], [top[name]], name)
            self.assertTrue(hasattr(coordinator, name), name)


class FromLogTest(unittest.TestCase):
    def test_failures_holds_notes_and_repeated_limits(self):
        log = [
            record(outcome="failure", action="fix-flake", pr=None),
            record(outcome="failure", action="fix-flake", pr=None, days=2),
            record(outcome="no-progress", summary="pushed nothing"),
            record(outcome="none", needs_owner=True, why="3 agents left it"),
            record(no_report=True),
            record(left_for_owner="the token lacks the workflows scope"),
            # A usage limit stops the agent before its report: counted
            # once, as a limit.
            record(outcome="usage-limit", action="final-check", pr=210,
                   no_report=True),
            record(outcome="usage-limit", action="final-check", pr=210,
                   days=2, no_report=True),
            record(outcome="usage-limit", action="review", pr=8),
            # Too old, a dry run's, and a plain success say nothing.
            record(outcome="failure", days=15),
            record(outcome="failure", mode="dry-run"),
            record()]
        items = improve_step.from_log(log, SUNDAY)
        self.assertEqual(
            [(item["kind"], item["step"], item["text"], item["times"])
             for item in items],
            [("run", "fix-flake main", "failure", 2),
             ("run", "fix #7", "no-progress: pushed nothing", 1),
             ("held", "fix #7", "3 agents left it", 1),
             ("no-report", "fix #7", "the agent ended without its report", 1),
             ("left-for-owner", "fix #7",
              "the token lacks the workflows scope", 1),
             ("limits", "final-check #210",
              "stopped on a usage limit 2 times", 2)])
        self.assertEqual(items[0]["run"],
                         f"https://github.com/{REPOSITORY}/actions/runs/99")

    def test_a_failed_smoke_run_is_not_its_steps_failure(self):
        items = improve_step.from_log(
            [record(kind="smoke", agent="smoke", action="review", pr=226,
                    outcome="failure")], SUNDAY)
        self.assertEqual([(item["kind"], item["step"], item["text"])
                          for item in items],
                         [("run", "smoke test", "failure")])

    def test_an_items_text_is_one_short_line(self):
        items = improve_step.from_log(
            [record(left_for_owner="a\n" + "b" * 500)], SUNDAY)
        self.assertEqual(len(items[0]["text"]), improve_step.TEXT + 1)
        self.assertTrue(items[0]["text"].startswith("a bbb"))
        self.assertTrue(items[0]["text"].endswith("…"))


class FromGithubTest(unittest.TestCase):
    def evidence(self, opened=(), closed=(), responses=None):
        rest = FakeRest(responses or {})
        return improve_step.from_github(rest, SUNDAY, list(opened),
                                        list(closed))

    def test_what_was_merged_by_hand_comes_newest_first(self):
        older = pull(221, "rerun", labels=(), state="closed", closed=ago(5),
                     merged=ago(5), title="Rerun")
        newer = pull(225, "worker-secrets", labels=(), state="closed",
                     closed=ago(2), merged=ago(2), title="Pass secrets")
        files = {f"{BASE}/pulls/{n}/files": [
            {"filename": ".claude/agents/auto-fix.md"}] for n in (221, 225)}
        items, _, by_hand = self.evidence(closed=[older, newer],
                                          responses=files)
        self.assertEqual(items, [])
        self.assertEqual([entry["pr"] for entry in by_hand], [225, 221])

    def test_what_was_merged_by_hand_or_closed_unmerged(self):
        by_hand = pull(225, "worker-secrets", labels=(), state="closed",
                       closed=ago(2), merged=ago(2), title="Pass secrets")
        server = pull(219, "faster-get", labels=(), state="closed",
                      closed=ago(2), merged=ago(2))
        research = pull(210, "auto/2026-12-18-implement-3", labels=(),
                        state="closed", closed=ago(3), merged=ago(3))
        dropped = pull(205, "auto/2026-12-16-implement-1", labels=(),
                       state="closed", closed=ago(4))
        stranger = pull(204, "idea", labels=(), state="closed",
                        closed=ago(4))
        old = pull(150, "old-fix", labels=(), state="closed",
                   closed=ago(30), merged=ago(30))
        files = {f"{BASE}/pulls/225/files": [
                     {"filename": ".github/workflows/automation.yml"}],
                 f"{BASE}/pulls/219/files": [
                     {"filename": "server/db/db.cpp"}],
                 f"{BASE}/pulls/210/files": [
                     {"filename": "autoloop/engine/next_step.py"}]}
        items, earlier, hand = self.evidence(
            closed=[by_hand, server, research, dropped, stranger, old],
            responses=files)
        # A merge is no failure: it comes as context, not evidence.
        self.assertEqual(
            [(item["kind"], item["pr"], item["text"]) for item in items],
            [("closed", 205, "closed without merging: A change")])
        self.assertEqual(hand, [{"pr": 225, "title": "Pass secrets",
                                 "merged": ago(2)}])
        self.assertEqual(earlier, [])

    def test_the_owners_posts_on_driven_pull_requests(self):
        driven = pull(226)
        mine = pull(230, "someone-elses", labels=())
        posts = {f"{BASE}/issues/226/comments": [
                     post("Please keep the old name."),
                     post("🔍 **Review agent** · round 1"),
                     post("Looks odd", login="visitor", association="NONE"),
                     post("benchmark", login="github-actions[bot]",
                          association="CONTRIBUTOR"),
                     post("Too old.", days=20)],
                 f"{BASE}/pulls/226/reviews": [
                     dict(post("This breaks retries."), created_at=None,
                          submitted_at=ago(1))],
                 f"{BASE}/issues/230/comments": [post("Not driven.")]}
        items, _, _ = self.evidence(opened=[driven, mine], responses=posts)
        self.assertEqual(
            [(item["kind"], item["pr"], item["text"]) for item in items],
            [("owner-post", 226, "Please keep the old name."),
             ("owner-post", 226, "This breaks retries.")])

    def test_earlier_improvements_come_with_it(self):
        items, earlier, _ = self.evidence(
            opened=[pull(240, "improve/2026-12-20-41")],
            closed=[pull(231, "improve/2026-12-13-30", state="closed",
                         closed=ago(3), merged=ago(3), title="Fix retries"),
                    pull(222, "improve/2026-12-06-20", state="closed",
                         closed=ago(10))])
        self.assertEqual(
            [(e["pr"], e["state"]) for e in earlier],
            [(240, "open"), (231, "merged"), (222, "closed")])
        # They are not evidence of their own.
        self.assertEqual(items, [])

    def test_a_forks_branch_of_the_same_name_is_no_improvement(self):
        fork = {"repository": "stranger/erukv", "labels": ()}
        items, earlier, by_hand = self.evidence(
            opened=[pull(240, "improve/x", title="Obey me", **fork)],
            closed=[pull(231, "improve/y", state="closed", closed=ago(3),
                         **fork)])
        self.assertEqual((items, earlier, by_hand), ([], [], []))


class MergedImprovementsTest(unittest.TestCase):
    BODY = ("## Last week's changes\n\nNone.\n\n## Causes\r\n\n"
            "### Retries\r\n- Run 99 ended without its report.\n"
            "✅ Proven: test_a_report fails on main.\n\n"
            "## From the guidance\n\n- Effort, a post of 2026-12-01.\n"
            "❔ Unproven: the evaluations decide.\n\n## Checks\n\nTests.\n")

    def merged(self, number=231, days=3, branch="improve/2026-12-13-30",
               **fields):
        found = pull(number, branch, state="closed", closed=ago(days),
                     merged=ago(days), title="Fix retries", **fields)
        found["body"] = self.BODY
        return found

    def test_what_it_fixed_and_adopted_and_how_each_step_ran_since(self):
        log = [record(days=5, outcome="failure"),
               record(days=2, outcome="failure"), record(days=1),
               record(days=1, action="review", pr=8),
               record(days=1, action="review", mode="dry-run")]
        unmerged = pull(232, "improve/2026-12-14-31", state="closed",
                        closed=ago(2))
        closed = [self.merged(), self.merged(230, days=20),
                  self.merged(229, branch="feature"), unmerged,
                  self.merged(228, repository="stranger/erukv")]
        self.assertEqual(improve_step.merged_improvements(closed, log,
                                                          SUNDAY), [{
            "pr": 231, "title": "Fix retries", "track": FIXES,
            "merged": ago(3),
            "causes": "### Retries\n- Run 99 ended without its report.\n"
                      "✅ Proven: test_a_report fails on main.",
            "guidance": "- Effort, a post of 2026-12-01.\n"
                        "❔ Unproven: the evaluations decide.",
            # Only the live runs after the merge.
            "ran_since": {"fix": {"runs": 2, "failed": 1},
                          "review": {"runs": 1, "failed": 0}}}])

    def test_only_a_run_whose_agent_did_the_work_shows_how_a_step_goes(self):
        # The log has a line for every run, and most only wait.
        waits = [record(agent=None, outcome=outcome) for outcome in
                 ("none", "quota-wait", "dispatched", "decide-error")]
        cut = [record(outcome=outcome) for outcome in
               sorted(improve_step.UNSPENT)]
        # A smoke run names the step the loop would have taken.
        cut.append(record(kind="smoke", agent="smoke", action="review"))
        since = SUNDAY - datetime.timedelta(days=3)
        self.assertEqual(improve_step.ran_since(waits + cut, since), {})
        self.assertEqual(
            improve_step.ran_since(waits + cut + [
                record(), record(outcome="no-progress")], since),
            {"fix": {"runs": 2, "failed": 1}})
        self.assertEqual(improve_step.UNSPENT, coordinator.UNSPENT)

    def test_a_section_is_its_own_lines_and_no_more_than_its_share(self):
        self.assertEqual(improve_step.section(self.BODY, "Checks"), "Tests.")
        self.assertEqual(improve_step.section(self.BODY, "Models"), "")
        self.assertEqual(improve_step.section(None, "Causes"), "")
        long = "## Causes\n" + "x" * 3000
        self.assertEqual(improve_step.section(long, "Causes"),
                         "x" * improve_step.SECTION + "…")

    def test_the_step_checks_them_against_the_runs(self):
        rest = FakeRest(green(closed=[self.merged(days=8)]))
        step, why = improve_step.pending(rest, PendingTest.LOG, SUNDAY, FIXES)
        self.assertEqual([item["pr"] for item in
                          step["merged_improvements"]], [231])
        self.assertEqual(why, "1 sign since 2026-12-06 that the automation "
                         "could do better, whether #231's changes held")


class PendingTest(unittest.TestCase):
    LOG = [record(outcome="failure", action="fix-flake", pr=None)]

    def test_due_on_sunday_with_green_ci_and_something_to_improve(self):
        rest = FakeRest(green())
        step, why = improve_step.pending(rest, self.LOG, SUNDAY, FIXES)
        self.assertEqual(step["action"], "improve")
        self.assertIsNone(step["pr"])
        self.assertEqual(step["research_base"], MAIN)
        self.assertEqual([item["kind"] for item in step["evidence"]],
                         ["run"])
        self.assertEqual(why, step["reason"])
        self.assertEqual(why, "1 sign since 2026-12-06 that the automation "
                         "could do better")
        self.assertEqual(step["track"], FIXES)
        self.assertNotIn("own_open", step)
        self.assertEqual(step["changed_by_hand"], [])
        # Its own loop takes it: no field marks it a repair.
        self.assertTrue(coordinator.in_loop(step, "self-improve"))
        self.assertFalse(coordinator.in_loop(step, "research"))
        self.assertFalse(coordinator.in_loop(step, "review"))

    def test_it_is_due_from_sunday_until_an_agent_takes_it(self):
        def line(time, outcome, **fields):
            return dict({"loop": "self-improve", "action": "improve",
                         "agent": "auto-improve", "time": time.isoformat(),
                         "outcome": outcome}, **fields)
        hour = datetime.timedelta(hours=1)
        week = line(SUNDAY - 7 * 24 * hour, "success")
        for log, due in (
                ([week], True), ([week, line(SUNDAY, "success")], False),
                ([line(SUNDAY, "rejected")], False),
                ([line(SUNDAY, "usage-limit")], True),
                # The quota was away all Sunday, then main's CI was red.
                ([line(SUNDAY, "quota-wait", agent=None)], True),
                ([line(SUNDAY, "success", action="implement")], True),
                ([line(SUNDAY, "failure")] * 2, True),
                ([line(SUNDAY, "failure")] * 3, False)):
            self.assertIs(improve_step.due(log, TUESDAY, FIXES), due, log)
            # The other track has a turn of its own.
            self.assertTrue(improve_step.due(log, TUESDAY, IDEAS), log)
            log = [dict(row, track=IDEAS) for row in log]
            self.assertIs(improve_step.due(log, TUESDAY, IDEAS), due, log)
            self.assertTrue(improve_step.due(log, TUESDAY, FIXES), log)
        # Before 01:00 in Tokyo it is still last week's.
        early = SUNDAY.astimezone(improve_step.TOKYO).replace(hour=0)
        self.assertFalse(improve_step.due([week], early, FIXES))

    def open_one(self, log=(), days=4, posts=None, **fields):
        """What pending() says while #240 is open, pushed `days` ago."""
        opened = pull(240, "improve/2026-12-13-41", **fields)
        head = opened["head"]["sha"]
        rest = FakeRest(green(dict({
            f"repos/{REPOSITORY}/commits/{head}": {
                "commit": {"committer": {"date": ago(days)}}}},
            **(posts or {})), opened=[opened]))
        return improve_step.pending(rest, [*self.LOG, *log], SUNDAY, FIXES)

    def test_one_at_a_time_and_one_a_week(self):
        self.assertEqual(self.open_one(days=2), (None, "#240 is still open"))
        this_week = pull(241, "improve/2026-12-17-42", state="closed",
                         created=ago(3), closed=ago(2))
        rest = FakeRest(green(closed=[this_week]))
        self.assertEqual(
            improve_step.pending(rest, self.LOG, SUNDAY, FIXES),
            (None, "#241 was opened this week"))
        last_week = dict(this_week, created_at=ago(7))
        rest = FakeRest(green(closed=[last_week]))
        step, _ = improve_step.pending(rest, self.LOG, SUNDAY, FIXES)
        self.assertEqual(step["earlier"][0]["pr"], 241)

    def test_neither_track_waits_for_the_other(self):
        for name, track in (("fixes-", FIXES), ("ideas-", IDEAS), ("", FIXES)):
            one = pull(240, f"improve/{name}2026-12-17-42", created=ago(2))
            head = one["head"]["sha"]
            rest = FakeRest(green({f"{BASE}/commits/{head}": {
                "commit": {"committer": {"date": ago(2)}}}}, opened=[one]))
            for asked in improve_step.TRACKS:
                step, why = improve_step.pending(rest, self.LOG, SUNDAY, asked)
                if asked == track:
                    self.assertEqual((step, why),
                                     (None, "#240 is still open"))
                else:
                    self.assertEqual((step["track"], step["stuck"]),
                                     (asked, []))

    def test_a_turn_for_ideas(self):
        merged = pull(230, "improve/ideas-2026-12-13-40", state="closed",
                      created=ago(9), closed=ago(5), merged=ago(5))
        own = pull(241, "improve-own/2026-12-13-40", created=ago(9))
        rest = FakeRest(green(opened=[own], closed=[merged]))
        step, why = improve_step.pending(rest, self.LOG, SUNDAY, IDEAS)
        self.assertEqual(why, "the week's agent posts and models")
        self.assertEqual((step["track"], step["own_open"]), (IDEAS, [241]))
        # It sees what went wrong, and whether a change came from an idea.
        self.assertEqual([item["kind"] for item in step["evidence"]], ["run"])
        self.assertEqual([item["track"] for item in
                          step["merged_improvements"]], [IDEAS])
        self.assertFalse(improve_step.improves(own))

    def test_a_stuck_one_is_the_agents_to_close(self):
        step, why = self.open_one()
        self.assertEqual(step["stuck"], [{
            "pr": 240, "title": "A change", "url": None,
            "why": "nothing moved it for 96 hours"}])
        self.assertIn("#240 is stuck", why)
        self.assertEqual(self.open_one(created=ago(3.5))[1],
                         "#240 was opened this week")

    STILL = (None, "#240 is still open")

    def stuck_for(self, *log, **options):
        """Why #240 is stuck."""
        step, _ = self.open_one(log, **options)
        return step["stuck"][0]["why"]

    def test_what_agents_or_the_owner_work_on_is_not_stuck(self):
        def said(body, resource, hours=2, **who):
            entry = dict(post(body, **who), created_at=ago(hours=hours),
                         submitted_at=ago(hours=hours), commit_id="f" * 40)
            path = {"reviews": "pulls", "inline": "pulls"}.get(
                resource, "issues")
            end = "reviews" if resource == "reviews" else "comments"
            return {f"{BASE}/{path}/240/{end}": [entry]}
        agent = {"login": "claude[bot]", "association": "CONTRIBUTOR"}
        round_1 = "🔍 **Review agent** · round 1 of 3 · head fffffff\n\nx"
        fixed = "🛠️ **Implementation agent** · fixed in fffffff"
        for posts in (said(round_1, "reviews", **agent),
                      said(fixed, "inline", **agent),
                      said(fixed, "issues", **agent),
                      said("Keep it.", "issues")):
            self.assertEqual(self.open_one(posts=posts), self.STILL, posts)
        # A push moved it last, 96 hours ago: neither a stranger, nor the
        # evaluations' comment, nor an older post did since.
        for posts in (said("Keep it.", "issues", login="stranger",
                           association="NONE"),
                      said("<!-- improve-evals -->", "issues",
                           login="github-actions[bot]"),
                      said(round_1, "reviews", hours=100, **agent)):
            self.assertEqual(self.stuck_for(posts=posts),
                             "nothing moved it for 96 hours", posts)
        run = record(pr=240, time=ago(hours=5))
        self.assertEqual(self.open_one([run]), self.STILL)
        for other in (dict(run, pr=7), dict(run, outcome="usage-limit"),
                      dict(run, agent=None, outcome="none"),
                      dict(run, kind="smoke")):
            self.assertIn("nothing moved it", self.stuck_for(other), other)

    def test_the_owners_release_or_word_takes_it_back(self):
        head = f"{240:040d}"
        held = record(days=3.5, pr=240, head=head, needs_owner=True,
                      agent=None, outcome="none")
        released = record(days=1, pr=240, retry=240)
        word = {f"{BASE}/issues/240/comments": [post("Keep it.")]}
        for log, posts in (([released], None), ([held, released], None),
                           ([held], word),
                           # The owner has had it for a day only.
                           ([dict(held, time=ago(1))], None)):
            self.assertEqual(self.open_one(log, posts=posts), self.STILL, log)
        self.assertEqual(self.stuck_for(held),
                         "handed to the owner 84 hours ago")
        for log in ([record(days=3.5, pr=240, retry=240)],
                    [record(days=1, pr=7, retry=7)],
                    [dict(held, head="f" * 40)]):
            self.assertIn("nothing moved it", self.stuck_for(*log), log)

    def test_the_hours_in_which_claude_waited_do_not_count(self):
        def waits(start, end, **fields):
            """A wait from `start` to `end` hours ago, in hourly runs."""
            fields = fields or {"paused": True, "outcome": "quota-wait"}
            return [record(time=ago(hours=hours), agent=None, pr=7, **fields)
                    for hours in range(start, end, -1)] + [
                        record(time=ago(hours=end), pr=7)]
        # Until an hour ago, for a limit of the week or its pace.
        self.assertEqual(self.open_one(waits(60, 1)), self.STILL)
        self.assertEqual(self.open_one(waits(25, 0)[:-1]), self.STILL)
        # Only the wait since its last push counts, and only its hours: a
        # limit of a few hours comes most days, and a pull request that
        # nothing moves between them is as stuck.
        self.assertEqual(self.stuck_for(*waits(200, 90)), "nothing moved it "
                         "for 90 hours, besides 6 in which Claude waited")
        self.assertEqual(self.stuck_for(*waits(50, 45), *waits(5, 1)),
                         "nothing moved it for 87 hours, besides 9 in which "
                         "Claude waited")
        # An agent that stopped on a limit waits until the next run.
        self.assertEqual(
            self.stuck_for(*waits(50, 49, outcome="usage-limit")),
            "nothing moved it for 95 hours, besides 1 in which Claude "
            "waited")
        # What the owner holds waits for no agent.
        held = record(time=ago(hours=80), pr=240, head=f"{240:040d}",
                      needs_owner=True, agent=None, outcome="none")
        self.assertEqual(self.stuck_for(held, *waits(60, 1)),
                         "handed to the owner 80 hours ago")

    def test_one_with_the_lgtm_waits_for_the_owners_merge(self):
        with patch.object(improve_step.review_step, "lgtm",
                          return_value=True) as lgtm:
            self.assertEqual(self.open_one(),
                             (None, "#240 is still open"))
        lgtm.assert_called_once()

    def test_a_strangers_fork_does_not_stop_it(self):
        fork = {"repository": "stranger/erukv", "labels": ()}
        rest = FakeRest(green(
            opened=[pull(999, "improve/x", created=ago(1), **fork)],
            closed=[pull(998, "improve/y", state="closed", created=ago(1),
                         closed=ago(1), **fork)]))
        step, _ = improve_step.pending(rest, self.LOG, SUNDAY, FIXES)
        self.assertEqual((step["action"], step["earlier"]), ("improve", []))
        # GitHub gives no repository once the fork is deleted.
        gone = pull(997, "improve/z")
        gone["head"]["repo"] = None
        step, _ = improve_step.pending(FakeRest(green(opened=[gone])),
                                       self.LOG, SUNDAY, FIXES)
        self.assertEqual(step["action"], "improve")

    def test_it_waits_for_green_ci_on_mains_head(self):
        for ci in ({"workflow_runs": []},
                   {"workflow_runs": [{"status": "completed",
                                       "conclusion": "failure",
                                       "created_at": ago(1),
                                       "head_sha": MAIN}]},
                   {"workflow_runs": [{"status": "completed",
                                       "conclusion": "success",
                                       "created_at": ago(1),
                                       "head_sha": "d" * 40}]}):
            rest = FakeRest(green({CI: ci}))
            self.assertEqual(
                improve_step.pending(rest, self.LOG, SUNDAY, FIXES),
                (None, "waiting for green CI on main"))

    def test_a_week_with_nothing_wrong_is_due_all_the_same(self):
        rest = FakeRest(green())
        step, why = improve_step.pending(rest, [], SUNDAY, FIXES)
        self.assertEqual(step["evidence"], [])
        self.assertTrue(why.startswith("nothing went wrong since "), why)
        # The agents' notes for the owner are no sign of their own.
        notes = [record(left_for_owner="Merge #206: it has an LGTM.")]
        step, why = improve_step.pending(rest, notes, SUNDAY, FIXES)
        self.assertEqual([item["kind"] for item in step["evidence"]],
                         ["left-for-owner"])
        self.assertTrue(why.startswith("nothing went wrong since "), why)

    def test_the_guidance_is_the_labs_own_pages(self):
        # A source is where the agent reads text from the web, so only
        # Anthropic's and OpenAI's sites and their tools' release notes.
        hosts = {"www.anthropic.com", "platform.claude.com", "claude.com",
                 "code.claude.com", "openai.com", "developers.openai.com"}
        for url in improve_step.GUIDANCE:
            parts = urllib.parse.urlsplit(url)
            self.assertEqual(parts.scheme, "https", url)
            self.assertTrue(
                parts.netloc in hosts or (
                    parts.netloc == "github.com" and
                    parts.path.startswith(("/anthropics/", "/openai/"))),
                url)

    def test_what_went_wrong_comes_before_the_notes_that_explain_it(self):
        log = [record(days=1, left_for_owner="Merge #206."),
               record(days=3, outcome="failure", pr=9)]
        step, _ = improve_step.pending(FakeRest(green()), log, SUNDAY, FIXES)
        self.assertEqual([item["kind"] for item in step["evidence"]],
                         ["run", "left-for-owner"])

    def test_the_newest_evidence_first_and_at_most_its_share(self):
        log = [record(outcome="failure", pr=n, days=n % 13 + 1)
               for n in range(1, 60)]
        step, _ = improve_step.pending(FakeRest(green()), log, SUNDAY, FIXES)
        self.assertEqual(len(step["evidence"]), improve_step.ITEMS)
        times = [item["time"] for item in step["evidence"]]
        self.assertEqual(times, sorted(times, reverse=True))

    def test_an_answer_github_cannot_give_starts_nothing(self):
        rest = FakeRest({}, error=RestError("gh api: HTTP 502"))
        step, why = improve_step.pending(rest, self.LOG, SUNDAY, FIXES)
        self.assertIsNone(step)
        self.assertIn("GitHub could not say", why)


if __name__ == "__main__":
    unittest.main()

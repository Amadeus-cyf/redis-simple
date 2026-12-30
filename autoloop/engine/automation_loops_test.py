"""Run the two entry points offline, including the recorded PR #123."""

import base64
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

import agent_evidence
import eval_agent
import coordinator as c
import coordinator_test as runs
import next_step
import research_step
import review_step
import next_step_test as github


# A gh for RelayTest: "gh api --paginate PATH --jq FILTER" prints the file
# $GH_WORKFLOWS through jq, as gh's --jq does, and fails as gh does when
# there is no such file; anything else is noted in $GH_CALLS.
FAKE_GH = """
import os, subprocess, sys
arguments = sys.argv[1:]
if arguments[0] != "api":
    with open(os.environ["GH_CALLS"], "a") as calls:
        calls.write(" ".join(arguments) + "\\n")
    sys.exit(0)
if not os.path.exists(os.environ["GH_WORKFLOWS"]):
    sys.exit("gh: Server Error (HTTP 502)")
with open(os.environ["GH_WORKFLOWS"]) as workflows:
    sys.exit(subprocess.run(
        ["jq", "-r", arguments[arguments.index("--jq") + 1]],
        stdin=workflows).returncode)
"""


class Decisions(unittest.TestCase):
    def setUp(self):
        self.case = github.NextStepTest()
        self.case.setUp()
        self.run = dict(status="completed", conclusion="success",
                        created_at="2026-12-01T00:00:00Z", head_sha=runs.MAIN)
        self.case.responses[github.BASE + "/actions/workflows/ci.yml/runs"
                            "?branch=main&per_page=30"] = {
                                "workflow_runs": [self.run]}
        self.case.responses[github.BASE + "/git/ref/heads/main"] = {
            "object": {"sha": runs.MAIN}}

    def steps(self, loop, limit=2):
        status, result, errors = self.case.run_main(
            "--loop", loop, "--max-auto", str(limit), "--alternatives", "4")
        self.assertEqual(status, 0, errors)
        return result

    def test_same_queue_two_different_results(self):
        with patch.object(review_step, "pr_state") as read, \
                patch.object(review_step, "add_ci") as scan:
            research = self.steps("research")
            read.assert_not_called()
            scan.assert_not_called()
        self.assertEqual([(s["action"], s["pr"]) for s in research],
                         [("implement", None)])
        review = self.steps("review")
        self.assertEqual(review[0]["pr"], 123)
        self.assertFalse(any(s["action"] in c.RESEARCH_ACTIONS for s in review))

    def test_capacity_red_or_stale_main_never_become_research_fixes(self):
        self.assertEqual(self.steps("research", limit=1)[0]["action"], "none")
        for change in (dict(conclusion="failure"), dict(status="in_progress"),
                       dict(head_sha="a" * 40)):
            with patch.dict(self.run, change):
                self.assertEqual(self.steps("research")[0]["action"], "none")

    def test_upgrade_uses_duplicate_checks_even_with_review_pending(self):
        upstream = {"behind": [{"name": "Redis", "current": "1", "latest": "2",
                                "keywords": ["example-release"]}]}
        for title, expected in (("other", "upgrade"), ("Example-release", "implement")):
            self.case.pull()["title"] = title
            state = next_step.gather(self.case.rest(), github.REPOSITORY,
                                     upstream, max_auto=2, loop="research")
            self.assertEqual(next_step.decide(state, github.NOW)["action"], expected)

    def test_planners_do_not_call_the_other_loop_to_select_work(self):
        with patch.object(review_step, "decide", side_effect=AssertionError):
            self.assertEqual(self.steps("research")[0]["action"], "implement")
        with patch.object(research_step, "choose", side_effect=AssertionError), \
                patch.object(research_step, "decide", side_effect=AssertionError):
            self.case.responses[github.BASE + "/pulls?state=open"] = []
            self.assertEqual(self.steps("review")[0]["action"], "none")

    def test_both_loops_read_main_with_one_function(self):
        # One copy of "main's latest finished ci run", so the loops cannot
        # disagree on whether main is green.
        self.assertFalse(hasattr(research_step, "main_ci"))
        self.assertFalse(hasattr(review_step, "main_run"))
        for loop in ("research", "review"):
            with patch.object(next_step, "main_ci",
                              wraps=next_step.main_ci) as read:
                self.steps(loop)
            read.assert_called_once_with(ANY, github.REPOSITORY)

    def test_a_red_main_the_ci_scan_missed_gets_a_fix(self):
        # scan_main() leaves main to this read when GitHub refused it, and
        # research waits for green CI, so without it both loops would stall.
        head = "e" * 40
        state = {"auto": [], "max_auto": 2, "upstream": [], "prs": [],
                 "loop": "review", "ci": None,
                 "main_ci": {"conclusion": "failure", "head": head,
                             "url": "https://example.invalid/run"}}
        step = review_step.decide(state, runs.MONDAY_1500)
        self.assertEqual(step["action"], "fix-ci")
        self.assertIsNone(step["pr"])
        self.assertEqual(step["failure"]["target"], "main")
        self.assertEqual(step["failure"]["fix_branch"],
                         "auto/fix-ci-" + head[:7])
        green = dict(state, main_ci=dict(state["main_ci"], conclusion="success"))
        self.assertEqual(review_step.decide(green, runs.MONDAY_1500)["action"],
                         "none")
        # The fix-ci pull request takes no research slot, so full research
        # capacity, with every open pull request waiting, does not hold it.
        with patch.object(review_step, "needs_merge", return_value=None), \
                patch.object(review_step, "step_for_pr",
                             side_effect=lambda _, pr, __: {
                                 "action": "none", "pr": pr["number"],
                                 "reason": "the benchmark is still running"}):
            full = dict(state, auto=[301, 302],
                        prs=[{"number": 301}, {"number": 302}])
            step = review_step.decide(full, runs.MONDAY_1500)
            self.assertEqual(step["action"], "fix-ci")
            self.assertEqual(step["failure"]["fix_branch"],
                             "auto/fix-ci-" + head[:7])
            self.assertEqual([w["pr"] for w in step["prs_waiting"]], [301, 302])
            # A green main keeps the last pull request's own reason.
            step = review_step.decide(dict(full, main_ci=green["main_ci"]),
                                      runs.MONDAY_1500)
            self.assertEqual((step["action"], step["pr"]), ("none", 302))
            # The combined CLI's fallback opens new work, which still needs
            # a free slot.
            opened = Mock(return_value={"action": "implement", "pr": None,
                                        "reason": "room"})
            step = review_step.decide(full, runs.MONDAY_1500, fallback=opened)
            self.assertEqual((step["action"], step["pr"]), ("none", 302))
            opened.assert_not_called()

    def test_empty_review_never_fills_research_capacity(self):
        self.case.responses[github.BASE + "/pulls?state=open"] = []
        self.assertEqual([s["action"] for s in self.steps("review")], ["none"])


class Coordinator(unittest.TestCase):
    def setUp(self):
        self.cmd = runs.CommandsTest()
        self.addCleanup(self.cmd.doCleanups)
        self.cmd.setUp()

    def test_research_handoff_does_not_scan_or_continue_reviews(self):
        # A feature turn gathers finds too (#210); with none waiting it stays
        # a feature turn, and no test reads the repository's real finds.
        with patch.dict(os.environ, AUTOMATION_LOOP="research", EVENT="schedule",
                        RETRY="175"), \
                patch.object(c, "gather_finds", return_value=[]):
            result, folder = self.cmd.decide(
                [runs.REVIEW, runs.IMPLEMENT, dict(runs.REVIEW, pr=8)], runs.SUNDAY_0107)
        self.assertEqual(result["agent"], "auto-research")
        self.assertEqual(result["focus"], "feature")
        self.assertIsNone(result["retry"])
        self.assertIsNone(result["notice_pending"])
        self.assertFalse((Path(folder) / "plan-2.json").exists())
        self.assertIn("Never review", (Path(folder) / "brief.md").read_text())
        self.cmd.labeled.assert_not_called()
        with patch.object(c, "next_decision") as queue, \
                patch.object(c, "opened_key", return_value="opened #321") as opened:
            line, _ = self.cmd.record(result, runs.REVIEW, AGENT_RESULT="success")
            queue.assert_not_called()
            opened.assert_called_once()
        self.assertEqual(line["loop"], "research")
        self.assertEqual(line["outcome"], "success")
        # More may be owed, which only a run that ended well asks at once.
        for outcome, chains in (("success", True), ("rejected", True),
                                ("failure", False), ("none", False)):
            self.assertIs(c.should_chain(result, outcome, None), chains)

    def test_live_briefs_identify_the_caller_and_recheck_the_same_loop(self):
        for loop, workflow, steps in (
                ("research", "auto-research.yml", [runs.IMPLEMENT]),
                ("review", "auto-review-fix.yml",
                 [runs.REVIEW, dict(runs.REVIEW, action="fix", pr=42)])):
            with patch.dict(os.environ, AUTOMATION_LOOP=loop, EVENT="workflow_dispatch"):
                _, folder = self.cmd.decide(steps)
            for suffix, step in zip(("", "-2"), steps):
                brief = (Path(folder) / f"brief{suffix}.md").read_text()
                agent = c.AGENTS[step["action"]]
                self.assertTrue(brief.startswith(c.agent_definition(agent)))
                assignment = brief.split("# This run\n", 1)[1]
                self.assertIn(f"Assigned by `{workflow}`", assignment)
                self.assertIn(f"next_step.py --loop {loop}", assignment)
                self.assertIn(f'"action": "{step["action"]}"', assignment)

    def test_research_that_owes_nothing_only_logs_a_wait(self):
        os.makedirs(os.path.join(self.cmd.root, "state"), exist_ok=True)
        self.cmd.write("state/runs.jsonl", "".join(json.dumps(runs.record(
            runs.SUNDAY_0107, loop="research", kind="scheduled",
            action=action, agent="auto-research", outcome="success")) + "\n"
            for action in ("improve", "implement")))
        for event in ("schedule", "workflow_run"):
            with patch.dict(os.environ, EVENT=event, AUTOMATION_LOOP="research"), \
                    patch.object(c, "next_decisions") as scan:
                result, _ = self.cmd.decide(runs.IMPLEMENT)
            self.assertIsNone(result["agent"])
            scan.assert_not_called()
        self.cmd.labeled.assert_not_called()

    def test_manual_research_denies_repairs_and_dispatches(self):
        with patch.dict(os.environ, AUTOMATION_LOOP="research", EVENT="workflow_dispatch"):
            for step in (runs.REVIEW, dict(runs.REVIEW, action="fix", dispatch="benchmark"),
                         dict(runs.IMPLEMENT, main_ci={"conclusion": "failure"}),
                         dict(runs.IMPLEMENT, fix_branch="other"),
                         dict(runs.IMPLEMENT, research_base="0" * 40),
                         dict(runs.IMPLEMENT, action="fix-ci")):
                result, _ = self.cmd.decide(step)
                self.assertIsNone(result["agent"])
                self.assertFalse(result.get("dispatch"))
            result, _ = self.cmd.decide(dict(runs.IMPLEMENT, action="upgrade"))
            self.assertEqual(result["action"], "upgrade")
            self.assertEqual(result["agent"], "auto-research")

    def test_review_on_a_research_day_cannot_take_the_turn(self):
        with patch.dict(os.environ, AUTOMATION_LOOP="review", EVENT="schedule"):
            result, folder = self.cmd.decide(
                [runs.IMPLEMENT, runs.REVIEW, runs.IMPLEMENT], runs.SUNDAY_0107)
        self.assertEqual(result["kind"], "hourly")
        self.assertEqual(result["agent"], "auto-review")
        self.assertFalse((Path(folder) / "plan-2.json").exists())
        self.cmd.labeled.assert_called_once()
        self.assertTrue(c.scheduled_due(runs.SUNDAY_0107, [result]))
        self.assertIn("Auto-review", c.summary_markdown(result))

    def test_review_and_fix_can_share_two_slots(self):
        fix = dict(runs.REVIEW, action="fix", pr=42)
        with patch.dict(os.environ, AUTOMATION_LOOP="review"):
            first, folder = self.cmd.decide([runs.REVIEW, runs.IMPLEMENT, fix])
        second = json.loads((Path(folder) / "plan-2.json").read_text())
        self.assertEqual((first["loop"], second["loop"]), ("review", "review"))
        self.assertEqual((second["action"], second["pr"]), ("fix", 42))
        self.assertEqual((first["agent"], second["agent"]), ("auto-review", "auto-fix"))
        self.assertTrue((Path(folder) / "brief.md").read_text().startswith(
            "You are the review agent"))
        repair = (Path(folder) / "brief-2.md").read_text()
        self.assertTrue(repair.startswith("You are the fix agent"))
        self.assertNotIn("## Notes", repair)
        self.assertNotIn("## implement", repair)

    def test_each_step_has_one_definition_and_only_implement_scores_ideas(self):
        roles = {"auto-research": ("implement", "upgrade"),
                 "auto-improve": ("improve",),
                 "auto-design": ("design",),
                 "auto-review": ("review", "final-check"),
                 "auto-fix": ("fix", "fix-ci", "fix-flake", "fix-nits",
                              "ready", "settle", "close")}
        self.assertEqual(c.AGENTS, {step: role for role, steps in roles.items()
                                   for step in steps})
        for role, steps in roles.items():
            definition = c.agent_definition(role)
            self.assertEqual("## implement" in definition, role == "auto-research")
            self.assertEqual("## fix-ci and fix-flake" in definition, role == "auto-fix")
            for step in steps:
                with self.subTest(step=step):
                    plan = dict(agent=role, action=step, nits_count=1)
                    self.assertEqual("ideas" in c.report_schema(plan)["properties"],
                                     step == "implement")

    def test_the_worker_starts_each_agent_in_either_slot(self):
        workflow = (Path(c.ROOT) / ".github/workflows/automation.yml"
                    ).read_text()
        jobs = workflow.split("\njobs:\n")[1]
        for job, output, left_out in (
                ("agent", "agent", set()),
                # The second slot has no step that opens research's work.
                ("agent_2", "agent_2", {"auto-research", "smoke"})):
            condition = jobs.split(f"\n  {job}:\n")[1].split(
                "\n    environment:\n")[0]
            names, = re.findall(r"fromJSON\('(\[.*?\])'\), "
                                r"needs\.decide\.outputs\." + output + r"\)",
                                condition)
            self.assertEqual(set(json.loads(names)),
                             ({*c.AGENTS.values(), c.designs.REVIEWER,
                               "smoke"} - left_out))
        # What the review agent waits for (second_review.py).
        second = jobs.split("\n  second_review:\n")[1].split("\n  judge:")[0]
        self.assertTrue(second.startswith(
            f"    name: {c.second_review.JOB}\n"))
        self.assertIn(f"          name: {c.second_review.ARTIFACT}\n", second)
        self.assertIn("    continue-on-error: true\n", second)
        self.assertNotIn(": write", second)
        record = jobs.split("\n  record:\n")[1]
        self.assertIn("needs: [decide, judge, evals, agent, agent_2]\n",
                      record)
        for job in ("agent", "agent_2"):
            for name, value in (("AGENT_RESULT", "result"),
                                ("USAGE_LIMIT", "outputs.usage_limit"),
                                ("USAGE_RESET", "outputs.usage_reset"),
                                ("AGENT_RAN", "outputs.ran"),
                                ("REPORT", "outputs.report")):
                self.assertIn(f"\n          {name}: ${{{{ needs.{job}."
                              f"{value} }}}}\n", record)

    def test_brief_rejects_mismatched_roles_and_loops(self):
        plan = dict(runs.make_plan(runs.IMPLEMENT, kind="scheduled"), loop="research")
        for change in (dict(agent="auto-fix"), dict(agent="auto-review"),
                       dict(loop="review")):
            with self.assertRaises(ValueError):
                c.brief(dict(plan, **change), runs.IMPLEMENT, "")

    def test_quota_is_shared_but_slot_selection_stays_separate(self):
        now = runs.MONDAY_1500
        limit = runs.record(now - datetime.timedelta(minutes=1), outcome="usage-limit",
                            usage_reset=int(now.timestamp()) + 60)
        (Path(self.cmd.root) / "state").mkdir()
        for loop, other, action in (("research", "review", "implement"),
                                    ("review", "research", "review")):
            self.cmd.write("state/runs.jsonl", dict(limit, loop=other))
            with patch.dict(os.environ, AUTOMATION_LOOP=loop, EVENT="workflow_dispatch"):
                held, folder = self.cmd.decide(
                    [runs.REVIEW, runs.IMPLEMENT, dict(runs.REVIEW, action="fix", pr=42)])
                self.assertFalse((Path(folder) / "plan-2.json").exists())
                self.assertEqual(held["action"], action)
                self.assertTrue(held["quota_wait"])
                self.assertIsNone(held["agent"])
                self.assertEqual(c.classify(held, "skipped", False, None), "quota-wait")

    def test_waiting_for_main_does_not_use_todays_turn(self):
        with patch.dict(os.environ, AUTOMATION_LOOP="research", EVENT="schedule"):
            held, _ = self.cmd.decide({"action": "none"}, runs.SUNDAY_0107)
        row = c.log_line(held, "none", run={}, report={}, after=None)
        self.assertTrue(c.scheduled_due(runs.SUNDAY_0107, [row]))

    def test_evaluation_keeps_repairs_out_of_research(self):
        rest = Mock()
        rows = [runs.record(runs.MONDAY_1500, agent="auto-research", run=1,
                            loop="research", action="implement"),
                runs.record(runs.MONDAY_1500, agent="auto-fix", run=2,
                            loop="review", action="fix", outcome="failure"),
                runs.record(runs.MONDAY_1500, agent="auto-review", run=3, loop="review"),
                runs.record(runs.MONDAY_1500, agent="auto-implement", run=4,
                            action="implement", opened=201),
                runs.record(runs.MONDAY_1500, agent="auto-improve", run=5,
                            loop="research", action="improve",
                            outcome="rejected")]
        log = "\n".join(map(json.dumps, rows))
        rest.get.return_value = dict(encoding="base64",
                                     content=base64.b64encode(log.encode()).decode())
        rest.get_all.return_value = []
        activity = agent_evidence.activity(rest, 10)
        report = eval_agent.costs([], activity, {})
        self.assertIn("| research | 2/2 |", report)
        self.assertIn("| auto-improve | 1/1 |", report)
        self.assertTrue(any("weekly improvements that found nothing" in line
                            for line in report))
        self.assertIn("| review | 1/2 |", report)
        self.assertIn("| auto-research | 1/1 |", report)
        self.assertIn("| auto-review | 1/1 |", report)
        self.assertIn("| auto-fix | 0/1 |", report)
        self.assertIn("| auto-implement (legacy) | 1/1 |", report)
        self.assertEqual(activity[-2]["opened"], 201)
        self.assertIn("| unclassified | 1/1 |", report)

    def test_agent_and_workflow_absolute_script_references_resolve(self):
        root = Path(c.ROOT)
        sources = [*root.glob(".claude/agents/auto-*.md"),
                   *root.glob(".github/workflows/*.yml"),
                   root / "autoloop/routine-prompt.md"]
        for source in sources:
            for name in re.findall(r"autoloop/[a-z_/-]+\.py", source.read_text()):
                self.assertTrue((root / name).is_file(), f"{source.name} uses missing {name}")

    def test_the_routine_prompt_knows_every_merge_left_to_the_owner(self):
        prompt = (Path(c.ROOT) / "autoloop/routine-prompt.md").read_text()
        for start in review_step.MERGE_LEFT:
            self.assertIn(f"`{start}`", prompt)

    def test_the_fix_agent_knows_how_its_no_slowdown_comment_starts(self):
        rules = (Path(c.ROOT) / ".claude/agents/auto-fix.md").read_text()
        self.assertIn(f"`{review_step.NO_SLOWDOWN}<head sha7>", rules)

    def test_briefs_keep_the_routine_prompts_hard_rules(self):
        # CLAUDE.md keeps the brief's hard rules in step with the routine
        # prompt's while both exist; each names every rule below.
        prompt = (Path(c.ROOT) / "autoloop/routine-prompt.md").read_text()
        section = prompt.split("## Hard rules", 1)[1].split("\n## ", 1)[0]
        def flat(text):
            return " ".join(text.split()).lower()
        rules = ("the owner merges", "never force-push", "touch a fork",
                 "at most two open `auto/` pull requests",
                 "not counting the ci fixes (`auto/fix-ci-…`, `auto/fix-flake-…`)",
                 "one pull request per idea for its whole life: fixes, merges "
                 "of main, and dropped commits happen on it",
                 '"tried and rejected"', "the ledger",
                 "an `auto/` pull request closed without merging",
                 "closed on its `no-gain` verdict, unless the pull request "
                 "states a new reason", "never commit notes, logs, or status files",
                 "the week's improvement", "`improve/`", "`settle`",
                 "no change left", "`claude.md` wins over this",
                 "pull request state always comes from github, never from the notes",
                 *(path.rsplit("/", 2)[-2] + "/" if path.endswith("/")
                   else path.rsplit("/", 1)[-1] for path in c.PROTECTED))
        for text in (c.HARD_RULES, section):
            missing = [rule for rule in rules if rule.lower() not in flat(text)]
            self.assertEqual(missing, [])
        self.assertEqual(c.MAX_AUTO, 2)

    def test_research_wakes_every_hour_and_when_mains_ci_passes(self):
        text = (Path(c.ROOT) / ".github/workflows/auto-research.yml").read_text()
        self.assertIn("  workflow_run:\n    workflows: [ci]\n"
                      "    types: [completed]\n    branches: [main]\n", text)
        condition = " ".join(text.split("\n    if: >-\n")[1].split(
            "\n    permissions:")[0].split())
        for part in ("github.event_name != 'workflow_run' ||",
                     "github.event.workflow_run.event == 'push' &&",
                     "github.event.workflow_run.conclusion == 'success' &&",
                     "github.event.workflow_run.head_repository.full_name "
                     "== github.repository"):
            self.assertIn(part, condition)
        # A CI run that the job skips must not take the place of a wake
        # that waits, so it is in a group of its own.
        group = " ".join(text.split("\n  group: >-\n")[1].split(
            "\n  cancel-in-progress: false\n")[0].split())
        works = condition.split("github.event_name != 'workflow_run' || ")[1]
        self.assertEqual(
            group, "auto-research-loop-${{ github.ref }}${{ github.event_name "
            "== 'workflow_run' && !" + works.removesuffix(")") +
            " && format('-skipped-{0}', github.run_id) || '' }}")
        # So is a fork's run in the self-improve loop.
        own = " ".join((Path(c.ROOT) / ".github/workflows/self-improve.yml"
                        ).read_text().split())
        same = ("github.event.workflow_run.head_repository.full_name == "
                "github.repository)")
        self.assertIn(f"(github.event_name != 'workflow_run' || {same}", own)
        self.assertIn(f"github.event_name == 'workflow_run' && !({same} && "
                      "format('-skipped-{0}', github.run_id) || '' }}", own)
        # The worker takes a run for each event that starts the caller.
        worker = (Path(c.ROOT) /
                  ".github/workflows/automation.yml").read_text()
        taken = re.search(r"'\[\"research\", \"self-improve\"\]'\), "
                          r"inputs\.loop\) &&\n\s+contains\("
                          r"fromJSON\('([^']+)'\),\n\s+github\.event_name\)",
                          worker.split("\n  decide:\n")[1])
        for caller in ("auto-research", "self-improve"):
            wakes = (Path(c.ROOT) / f".github/workflows/{caller}.yml"
                     ).read_text().split("\non:\n", 1)[1].split("\n\n")[0]
            events = re.findall(r"^  (\w+):$", wakes, re.MULTILINE)
            self.assertEqual(sorted(json.loads(taken[1])), sorted(events))

    def test_the_loops_that_open_work_wake_every_hour(self):
        # Owed work may start on any day, so no hour is left out.
        def field(spec, value):
            for part in spec.split(","):
                low, _, high = part.partition("-")
                if part == "*" or int(low) <= value <= int(high or low):
                    return True
            return False
        def fires(crons, moment):
            return any(all(field(spec, value) for spec, value in zip(
                cron.split(), (moment.minute, moment.hour, moment.day,
                               moment.month, (moment.weekday() + 1) % 7)))
                for cron in crons)
        for caller, minute in (("auto-research", 7), ("self-improve", 22)):
            crons = re.findall(r"- cron: '([^']+)'", (
                Path(c.ROOT) / f".github/workflows/{caller}.yml").read_text())
            start = datetime.datetime(2026, 12, 14, 0, minute,
                                      tzinfo=datetime.timezone.utc)
            for hours in range(7 * 24):
                moment = start + datetime.timedelta(hours=hours)
                self.assertTrue(fires(crons, moment), (caller, moment))

    def test_each_caller_grants_its_mode_and_what_the_worker_needs(self):
        def read(name):
            return (Path(c.ROOT) / f".github/workflows/{name}.yml").read_text()
        def granted(block):
            return dict(re.findall(r"^      ([\w-]+): (read|write)\b",
                                   block.split("\n\n")[0], re.MULTILINE))
        needed = {}
        for block in read("automation").split("\n    permissions:\n")[1:]:
            for scope, level in granted(block.split("\n    steps:")[0].split(
                    "\n    outputs:")[0]).items():
                needed[scope] = max(level, needed.get(scope, ""))
        self.assertEqual(needed["statuses"], "read")
        research = "${{ vars.AUTO_RESEARCH_MODE }}"
        # GitHub refuses the run of a caller that grants a job of the worker
        # less than it asks for.
        for caller, mode in (("auto-research", research),
                             ("self-improve", research),
                             ("auto-review-fix", None)):
            text = read(caller)
            block = text.split("\n    permissions:\n")[1].split(
                "\n    uses:")[0]
            self.assertEqual(granted(block), needed, caller)
            if mode:
                self.assertIn(f"\n      mode: {mode}\n", text, caller)
                self.assertIn("contains(fromJSON('[\"dry-run\", \"live\"]'), "
                              "vars.AUTO_RESEARCH_MODE) &&", text, caller)

    def test_entry_points_and_protected_files(self):
        workflows = Path(c.ROOT) / ".github/workflows"
        def read(name):
            path = f".github/workflows/{name}.yml"
            self.assertIn(path, c.PROTECTED)
            return (workflows / (name + ".yml")).read_text()
        research, review = read("auto-research"), read("auto-review-fix")
        improve = read("self-improve")
        worker, relay = read("automation"), read("auto-loop")
        self.assertIn("loop: research", research)
        self.assertIn("loop: review", review)
        self.assertIn("loop: self-improve", improve)
        self.assertNotIn("improve", research.split("\non:\n")[1])
        self.assertIn("    workflows: [ci, benchmark, change-eval]\n", review)
        for event in ("issue_comment:", "push:", "retry:", "benchmark"):
            self.assertNotIn(event, research)
            self.assertNotIn(event, improve)
            self.assertIn(event, review)
        for job in (worker, relay):
            self.assertNotIn("gh workflow run auto-research.yml", job)
            self.assertIn("gh workflow run auto-review-fix.yml", job)
        self.assertIn("AUTOMATION_LOOP:", worker)
        # Only the run log's read and write wait for the other loop: the
        # agents of both loops work side by side (the owner's choice).
        header, jobs = worker.split("\njobs:\n", 1)
        self.assertNotIn("concurrency:", header)
        blocks = re.split(r"\n  (?=[a-z_0-9]+:\n)", jobs)
        shared = [b.split(":", 1)[0].strip() for b in blocks
                  if "group: ${{ github.ref == 'refs/heads/main' && "
                     "'auto-research-state'" in b]
        self.assertEqual(shared, ["decide", "record"])
        self.assertIn("queue: max", worker)
        groups = [re.search(r"\nconcurrency:\n  group: (?:>-\n    )?(\S+)-\$",
                            caller)[1]
                  for caller in (research, review, improve)]
        self.assertEqual(len(set(groups)), 3)
        self.assertNotIn("secrets: inherit", review + research + improve)


class WaitingDesignTest(unittest.TestCase):
    """automation.yml's step that opens an issue for each design that waits
    for the owner. Its gh lists the titles in $GH_TITLES, and notes each
    issue it is asked to open."""

    GH = """
import os, sys
arguments = sys.argv[1:]
if arguments[:2] == ["issue", "list"]:
    print(os.environ["GH_TITLES"])
else:
    with open(os.environ["GH_CALLS"], "a") as calls:
        calls.write(arguments[arguments.index("--title") + 1] + "\\n")
"""

    def opened(self, waits, titles):
        worker = (Path(c.ROOT) /
                  ".github/workflows/automation.yml").read_text()
        step = worker.split(
            "- name: Tell the owner that a design waits for them\n")[1].split(
                "\n      - name: ")[0]
        script = "\n".join(line[10:] for line in step.split(
            "        run: |\n")[1].splitlines())
        with tempfile.TemporaryDirectory() as directory:
            gh, calls = Path(directory) / "gh", Path(directory) / "calls"
            gh.write_text(f"#!{sys.executable}{self.GH}")
            gh.chmod(0o755)
            calls.write_text("")
            subprocess.run(["bash", "-e", "-c", script], check=True, env={
                "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}",
                "GITHUB_REPOSITORY": "owner/name",
                "GITHUB_REPOSITORY_OWNER": "owner",
                "GH_CALLS": str(calls), "WAITS": "\n".join(waits),
                "GH_TITLES": "\n".join(titles)})
            return calls.read_text().splitlines()

    def test_each_design_gets_one_issue_whatever_else_waits(self):
        title = "A design waits for you: "
        a, b = "a: its phase 2 was closed (#7)", "b: 2 runs in a row"
        self.assertEqual(self.opened([a], []), [title + a])
        self.assertEqual(self.opened([a, b], [title + a, "Another"]),
                         [title + b])
        # The owner released a, and b still waits.
        self.assertEqual(self.opened([b], [title + a, title + b]), [])


@unittest.skipUnless(shutil.which("jq"), "needs jq")
class ProposalsTest(unittest.TestCase):
    """automation.yml's step that opens an issue for each idea that no task
    can prove."""

    GH = """
import json, os, sys
arguments = sys.argv[1:]
if arguments[:2] == ["issue", "list"]:
    print(os.environ["GH_TITLES"])
elif arguments[:2] == ["issue", "create"]:
    with open(os.environ["GH_CALLS"], "a") as calls:
        calls.write(json.dumps([arguments[arguments.index("--title") + 1],
                                arguments[arguments.index("--label") + 1],
                                sys.stdin.read()]) + "\\n")
"""

    def test_one_issue_for_each_new_idea(self):
        worker = (Path(c.ROOT) /
                  ".github/workflows/automation.yml").read_text()
        step = worker.split("- name: Open the issues that an agent leaves "
                            "the owner\n")[1].split("\n      - name: ")[0]
        script = "\n".join(line[10:] for line in step.split(
            "        run: |\n")[1].split("\n      # ")[0].splitlines())
        old, new = "[self-improve: idea] Old", "[self-improve: idea] `a` $(x)"
        label, color, about = c.NITS_LABEL
        for slot in ("record", "record-2", None):
            with self.subTest(slot), tempfile.TemporaryDirectory() as folder:
                gh, calls = Path(folder) / "gh", Path(folder) / "calls"
                gh.write_text(f"#!{sys.executable}{self.GH}")
                gh.chmod(0o755)
                calls.write_text("")
                for name in ("record", "record-2"):
                    (Path(folder) / name).mkdir()
                    (Path(folder) / name / "proposals.jsonl").write_text(
                        "".join(json.dumps({
                            "title": title, "body": "a\n`b`", "label": label,
                            "color": color, "about": about}) + "\n"
                                for title in (old, new))
                        if name == slot else "")
                subprocess.run(["bash", "-e", "-c", script], check=True, env={
                    "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}",
                    "GITHUB_REPOSITORY": "owner/name",
                    "RUNNER_TEMP": folder, "GH_CALLS": str(calls),
                    "GH_TITLES": old})
                self.assertEqual(
                    [json.loads(line) for line in
                     calls.read_text().splitlines()],
                    [[new, label, "a\n`b`\n"]] if slot else [])


@unittest.skipUnless(shutil.which("jq"), "jq stands in for gh's --jq")
class RelayTest(unittest.TestCase):
    """auto-loop.yml's dispatch step, as a pull request's own copy of that
    file runs it, with FAKE_GH as its gh."""

    REVIEW = ".github/workflows/auto-review-fix.yml"
    OTHERS = [".github/workflows/auto-loop.yml",
              ".github/workflows/auto-research.yml",
              ".github/workflows/self-improve.yml"]

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        gh = self.directory / "gh"
        gh.write_text(f"#!{sys.executable}{FAKE_GH}")
        gh.chmod(0o755)
        relay = (Path(c.ROOT) / ".github/workflows/auto-loop.yml").read_text()
        step = relay.split("- name: Dispatch auto-review-fix.yml on main\n")[1]
        script = []
        for line in step.split("        run: |\n")[1].splitlines():
            if line.strip() and not line.startswith(" " * 10):
                break
            script.append(line[10:])
        (self.directory / "step.sh").write_text("\n".join(script) + "\n")

    def dispatch(self, known):
        """The step's exit status, what it printed, and the gh calls it
        made after asking which workflows GitHub knows: those at the paths
        `known`, or with None the question fails."""
        workflows, calls = self.directory / "known", self.directory / "calls"
        calls.write_text("")
        if known is not None:
            workflows.write_text(json.dumps(
                {"total_count": len(known),
                 "workflows": [{"path": path, "state": "active"}
                               for path in known]}))
        done = subprocess.run(
            ["bash", "-e", str(self.directory / "step.sh")],
            capture_output=True, text=True, env={
                "PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}",
                "REPOSITORY": "owner/name", "NUMBER": "216",
                "ACTION": "ready_for_review", "GH_CALLS": str(calls),
                "GH_WORKFLOWS": str(workflows)})
        return done.returncode, done.stdout, calls.read_text().splitlines()

    def test_starts_the_review_loop_main_has(self):
        status, _, calls = self.dispatch([*self.OTHERS, self.REVIEW])
        self.assertEqual((status, calls), (0, [
            "workflow run auto-review-fix.yml --repo owner/name --ref main "
            "-f kind=auto -f hint=#216 ready_for_review"]))

    def test_the_pull_request_adding_the_loop_passes_and_starts_nothing(self):
        # Main has no auto-review-fix.yml until this pull request merges,
        # and its "ready for review" runs this copy of auto-loop.yml.
        status, printed, calls = self.dispatch(self.OTHERS)
        self.assertEqual((status, calls), (0, []))
        self.assertIn("::notice title=No review loop to start::", printed)
        self.assertIn("#216", printed)

    def test_a_question_github_does_not_answer_fails_the_step(self):
        status, _, calls = self.dispatch(None)
        self.assertNotEqual(status, 0)
        self.assertEqual(calls, [])

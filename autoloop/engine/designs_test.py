"""Tests for designs.py: a large feature's design, and its phases."""

import datetime
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import designs
import loop_paths
import models

loop_paths.include(loop_paths.REVIEW)
import review_step  # noqa: E402

NOW = datetime.datetime(2026, 12, 24, 6, tzinfo=datetime.timezone.utc)
HOME = "Amadeus-cyf/erukv"
FEATURE = {"action": "implement", "pr": None, "reason": "room"}


def document(*statuses, needs=None):
    """A design whose phases have these statuses, each after the last."""
    needs = needs or ["none"] + [str(n) for n in range(1, len(statuses))]
    phases = "".join(
        f"### Phase {n}: Part {n}\n\n- **Status:** {status}\n"
        f"- **Needs:** {need}\n- **Adds:** a thing that takes\n  two lines\n"
        f"- **Checks:** a test\n- **Speed:** a target\n\n"
        for n, (status, need) in enumerate(zip(statuses, needs), 1))
    return "# Design: Replication\n\nWhat it gives.\n\n" + "".join(
        f"## {name}\n\nText.\n\n" for name in designs.SECTIONS[:-1]
    ) + "## Phases\n\n" + phases


def pull(branch, merged=False, repository=HOME, day=20):
    """A pull request of `branch`; `day` is when a closed one closed."""
    closed = f"2026-12-{day}T00:00:00Z"
    return {"number": 300 + day,
            "head": {"ref": branch, "repo": {"full_name": repository}},
            "closed_at": closed, "merged_at": closed if merged else None}


def state(texts, opened=(), closed=(), request="", log=()):
    return designs.state(
        {name: designs.parse(text) for name, text in texts.items()},
        [pull(branch) for branch in opened], closed, HOME, request, log)


class DocumentTest(unittest.TestCase):
    def test_a_good_one(self):
        found = designs.parse(document("built", "planned"))
        self.assertEqual(found["problems"], [])
        self.assertEqual(found["title"], "Replication")
        self.assertEqual(found["phases"][1], {
            "number": 2, "title": "Part 2", "status": "planned",
            "needs": "1", "adds": "a thing that takes two lines",
            "checks": "a test", "speed": "a target"})
        self.assertEqual(designs.parse(
            document("planned").replace("\n", "\r\n"))["problems"], [])

    def test_what_is_wrong_is_said(self):
        good = document("planned", "planned")
        for old, new, said in (
                ("# Design: ", "# ", "first line"),
                ("## Left out\n\nText.", "## Left out\n", "`## Left out`"),
                ("## Risks", "## Dangers", "`## Risks`"),
                ("## Performance\n\nText.", "", "`## Performance`"),
                ("- **Speed:** a target\n", "", "phase 1 has no `- **Speed"),
                ("### Phase 2", "### Phase 3", "not numbered"),
                ("### Phase", "### Step", "0 phases"),
                ("- **Checks:** a test\n", "", "phase 1 has no `- **Checks"),
                ("Status:** planned", "Status:** done", "status is not one"),
                ("Needs:** 1", "Needs:** 2", "itself or a later"),
                ("Needs:** 1", "Needs:** the first", "not `none` or"),
                ("## Risks", "## Goal\n\nMore.\n\n## Risks",
                 "more than one `## Goal`"),
                ("- **Speed:** a target\n",
                 "- **Speed:** less\n- **Speed:** a target\n",
                 "phase 1 has more than one `- **Speed:**`")):
            with self.subTest(said=said):
                self.assertIn(old, good)
                self.assertIn(said, "; ".join(
                    designs.parse(good.replace(old, new))["problems"]))
        self.assertIn("phase 2 is built before a phase it needs",
                      designs.parse(document("planned", "built"))["problems"])
        many = designs.MOST_PHASES + 1
        self.assertIn(f"it has {many} phases", designs.parse(
            document(*["planned"] * many))["problems"][0])

    def test_the_design_agent_signs_as_itself(self):
        text = (designs.ROOT / ".claude/agents/auto-design.md").read_text()
        self.assertNotIn("Implementation agent", text)
        for start in ("fixed in <sha7>", "cannot merge origin/<base>"):
            self.assertIn(f"📐 **Design agent** · {start}", text)

    def test_the_design_review_agent_signs_as_itself(self):
        text = (designs.ROOT /
                ".claude/agents/auto-design-review.md").read_text()
        for tag in ("🧭 **Design review agent**",
                    review_step.LGTM_COMMENTS[1]):
            self.assertIn(f"`{tag}`", text)
        self.assertRegex("🧭 **Design review agent**",
                         review_step.REVIEWER_TAG)

    def test_the_design_agents_run_opus_at_xhigh_or_more(self):
        """The owner's rule. In Actions the model is models.json's and the
        effort the workflow's; a session takes both from the definition."""
        enough = ("xhigh", "max")
        for agent in (designs.AGENT, designs.REVIEWER):
            text = (designs.ROOT / f".claude/agents/{agent}.md").read_text()
            head = text.split("---\n")[1]
            self.assertIn("\nmodel: opus\n", head, agent)
            self.assertIn(re.search(r"^effort: (.+)$", head, re.M)[1],
                          enough, agent)
        self.assertTrue(models.live(str(designs.ROOT)).startswith(
            "claude-opus-"))
        flow = (designs.ROOT / ".github/workflows/automation.yml").read_text()
        efforts = re.findall(r"--effort (\S+)", flow)
        self.assertEqual(len(efforts), flow.count("claude_args:"))
        self.assertLessEqual(set(efforts), set(enough))

    def test_headings_in_code_are_no_sections(self):
        text = document("planned").replace(
            "## Risks\n\nText.",
            "## Risks\n\n```\n## Phases\n\nno\n```\nText.")
        self.assertEqual(designs.parse(text)["problems"], [])

    def test_the_agents_form_is_the_one_that_is_read(self):
        text = (designs.ROOT / ".claude/agents/auto-design.md").read_text()
        form = text.split("```markdown\n")[1].split("```")[0]
        for name in designs.SECTIONS:
            self.assertIn(f"\n## {name}\n", form)
            form = form.replace(f"\n## {name}\n", f"\n## {name}\n\nText.\n")
        self.assertEqual(designs.parse(form)["problems"], [])
        self.assertIn(f"At most {designs.MOST_PHASES} phases", text)

    def test_the_overview_says_what_each_agent_does(self):
        text = (designs.ROOT / "autoloop/README.md").read_text()
        table = text.split("### What each agent does")[1].split("\n### ")[0]
        for path in (designs.ROOT / ".claude/agents").glob("*.md"):
            self.assertIn(f"| [{path.stem}](", table)

    def test_the_designs_on_this_branch_hold(self):
        with redirect_stdout(io.StringIO()) as said:
            self.assertEqual(designs.main(["check"]), 0, said.getvalue())

    def test_the_command_names_the_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "Bad_Name.md"
            path.write_text("x")
            with redirect_stdout(io.StringIO()) as said:
                self.assertEqual(designs.main(["check", str(path)]), 1)
        self.assertIn("Bad_Name.md: its first line", said.getvalue())
        self.assertIn("its name is not", said.getvalue())


class NextTest(unittest.TestCase):
    def test_nothing_there_leaves_room_for_a_design(self):
        self.assertEqual(state({}), {"design": True})
        done = {"replication": document("built", "built")}
        self.assertEqual(state(done), {"design": True})

    def test_an_approved_designs_next_phase(self):
        found = state({"replication": document("built", "planned", "planned")})
        self.assertEqual(found["phase"]["number"], 2)
        self.assertEqual((found["phase"]["design"], found["phase"]["path"],
                          found["phase"]["of"]),
                         ("replication", "docs/designs/replication.md", 3))
        # One whose needs are not built is passed over.
        self.assertEqual(state({"a": document(
            "built", "built", "planned", "planned",
            needs=["none", "1", "2", "1"])})["phase"]["number"], 3)

    def test_what_was_begun_comes_first(self):
        texts = {"a": document("planned"), "b": document("built", "planned")}
        self.assertEqual(state(texts)["phase"]["design"], "b")

    def test_one_phase_and_one_design_at_a_time(self):
        texts = {"a": document("built", "planned")}
        self.assertIn("one phase at a time", state(
            texts, ["auto/phase-a-2-77"])["waits"])
        self.assertIn("one design at a time", state(
            {}, ["auto/design-2026-12-24-5"])["waits"])
        # An open design holds up no approved one.
        self.assertIn("phase", state(texts, ["auto/design-2026-12-24-5"]))
        # A fork may name its branch as it likes.
        self.assertEqual(designs.state(
            {}, [pull("auto/design-x", repository="else/erukv")], [],
            HOME), {"design": True})

    def test_a_phase_closed_unmerged_waits_for_the_owner(self):
        texts = {"a": document("built", "planned")}
        gone = [pull("auto/phase-a-2-77")]
        held = state(texts, closed=gone)
        self.assertIn("a: its phase 2 was closed without merging (#320)",
                      held["waits"])
        # Each design has a reason of its own, for an issue of its own.
        both = state(dict(texts, b=document("planned")), closed=[
            *gone, pull("auto/phase-b-1-78")])
        self.assertEqual([reason.split(":")[0] for reason in both["held"]],
                         ["a", "b"])
        self.assertEqual(both["held"][0], *held["held"])
        self.assertEqual(state(texts, closed=gone, request="A")["phase"][
            "number"], 2)
        # A merged one corrected the design, so the phase is still to come.
        self.assertIn("phase", state(texts, closed=[
            pull("auto/phase-a-2-77", merged=True)]))
        # Another design goes on meanwhile, and the owner is still told.
        more = dict(texts, b=document("planned"))
        self.assertEqual((state(more, closed=gone)["phase"]["design"],
                          state(more, closed=gone)["held"]),
                         ("b", held["held"]))
        for opened, said in (("auto/phase-b-1-78", "one phase at a time"),
                             ("auto/design-2026-12-24-5",
                              "one design at a time")):
            found = state(texts if "design" in opened else more, [opened],
                          closed=gone)
            self.assertIn(said, found["waits"])
            self.assertEqual(found["held"], held["held"])
        # Not of a phase that the owner asked for again, now in review.
        self.assertNotIn("held", state(texts, ["auto/phase-a-2-79"],
                                       closed=gone))

    def test_a_phases_newest_closed_pull_request_decides(self):
        texts = {"a": document("built", "planned")}
        gone = pull("auto/phase-a-2-77", day=20)
        corrected = pull("auto/phase-a-2-90", merged=True, day=21)
        again = pull("auto/phase-a-2-95", day=22)
        # GitHub lists the newest first; the order given is no matter.
        for closed in ([corrected, gone], [gone, corrected]):
            self.assertEqual(state(texts, closed=closed)["phase"]["number"],
                             2)
        self.assertIn("a: its phase 2 was closed", state(
            texts, closed=[again, corrected, gone])["waits"])
        # Another phase's, a design's, and a fork's say nothing of it.
        for branch, repository in (("auto/phase-a-1-99", HOME),
                                   ("auto/design-2026-12-24-5", HOME),
                                   ("auto/phase-a-2-99", "else/x")):
            self.assertIn("phase", state(texts, closed=[
                corrected, pull(branch, repository=repository, day=23)]))

    def test_a_phase_that_runs_cannot_build_waits_for_the_owner(self):
        texts = {"a": document("built", "planned")}

        def runs(*outcomes, phase="a/2"):
            return [{"action": "implement", "phase": phase,
                     "outcome": outcome} for outcome in outcomes]
        for log in ([], runs("no-progress"), runs("usage-limit") * 3,
                    runs("failure", "failure", phase="a/1"),
                    runs("failure", "failure", "success"),
                    runs("failure", "success", "failure"),
                    [{"action": "implement", "outcome": "failure"}] * 3):
            self.assertEqual(state(texts, log=log)["phase"]["number"], 2, log)
        for log in (runs("no-progress", "failure"),
                    runs("cancelled", "usage-limit", "rejected"),
                    runs("success", "no-progress", "no-progress")):
            self.assertEqual(state(texts, log=log)["waits"],
                             "a: 2 runs in a row opened no pull request for "
                             "its phase 2, so the owner says whether it goes "
                             "on")
        # The owner's request goes on with it.
        self.assertEqual(state(texts, log=log, request="a")["phase"][
            "number"], 2)

    def test_a_design_that_cannot_be_read_is_not_built(self):
        self.assertIn("docs/designs/a.md has not the form",
                      state({"a": "# x"})["waits"])
        self.assertIn("has not the form",
                      state({"a": "# x"}, request="a")["waits"])

    def test_a_request_names_a_design_or_a_new_feature(self):
        texts = {"a": document("planned"), "b": document("planned")}
        self.assertEqual(state(texts, request="b")["phase"]["design"], "b")
        self.assertEqual(state(texts, request="pub sub"), {"design": True})
        # A name without a letter that a file's may have is no design's.
        self.assertEqual(state(texts, request="複製"), {"design": True})

    def test_a_request_finds_its_design_in_any_spelling(self):
        texts = {"pub-sub": document("built", "planned")}
        gone = [pull("auto/phase-pub-sub-2-77")]
        for request in ("pub-sub", "pub/sub", "Pub/Sub", " pub  sub ",
                        "`pub_sub`"):
            for closed in ([], gone):
                self.assertEqual(state(texts, closed=closed, request=request)[
                    "phase"]["number"], 2, request)
        self.assertIn("has not the form",
                      state({"pub-sub": "# x"}, request="pub/sub")["waits"])

    def test_a_request_for_a_finished_design_waits(self):
        texts = {"a": document("built", "built"), "b": document("planned")}
        self.assertIn("every phase of docs/designs/a.md is built",
                      state(texts, request="A")["waits"])
        self.assertEqual(state(texts, request="a streams"), {"design": True})

    def test_branches(self):
        self.assertEqual(designs.phase_of("auto/phase-pub-sub-12-345"),
                         ("pub-sub", 12))
        for branch in ("auto/phase-x", "auto/design-1", "", None):
            self.assertIsNone(designs.phase_of(branch))
        only = ["docs/designs/a.md"]
        for branch in ("auto/design-2026-12-24-5", "auto/phase-a-2-77"):
            self.assertTrue(designs.is_design(branch, only))
            for names in ([], only + ["README.md"],
                          only + ["server/server.cpp"]):
                self.assertFalse(designs.is_design(branch, names))
        for branch in ("docs", None):
            self.assertFalse(designs.is_design(branch, only))


class ApprovedTest(unittest.TestCase):
    """The owner approves a design with all of its phases, so a phase's pull
    request may not change what they approved."""

    def problems(self, after, before=None):
        return designs.kept(designs.parse(before or document(
            "built", "planned", "planned")), designs.parse(after), 2)

    def test_what_a_phase_may_change(self):
        good = document("built", "built", "planned")
        self.assertEqual(self.problems(good), [])
        # A detail it found wrong, for its review to judge.
        self.assertEqual(self.problems(good.replace(
            "**Adds:** a thing", "**Adds:** another thing")), [])
        phases = good.split("### Phase ")
        for after, said in (
                (document("built", "planned", "planned"),
                 "phase 2's `Status` is not `built`"),
                (document("built", "built", "built"),
                 "it changes phase 3's `Status`"),
                (document("built", "built"), "it adds or removes a phase"),
                (document("built", "built", "planned", "planned"),
                 "it adds or removes a phase"),
                (document("built", "built", "planned",
                          needs=["none", "1", "1"]),
                 "it changes phase 3's `Needs`"),
                (good.replace("Phase 3: Part 3", "Phase 3: Less"),
                 "it changes phase 3's `Title`"),
                # Its own target too.
                ("### Phase ".join([*phases[:2], phases[2].replace(
                    "a target", "half the target"), phases[3]]),
                 "it changes phase 2's `Speed`")):
            self.assertEqual(self.problems(after), [said])

    def test_a_second_copy_does_not_hide_a_change(self):
        # Each keeps what was approved, once, beside a lower target.
        good = document("built", "built", "planned")
        phases = good[good.index("## Phases"):]
        third = good[good.index("### Phase 3"):]
        lower = good.replace(third, third.replace("a target", "less"))
        self.assertEqual(self.problems(lower),
                         ["it changes phase 3's `Speed`"])
        for after, said in (
                (good + "## Performance\n\nHalf as fast.\n",
                 "more than one `## Performance`"),
                (lower + phases, "more than one `## Phases`"),
                (lower + third,
                 "its phases are not numbered 1, 2, 3 in order"),
                (good.replace(third, third.replace(
                    "- **Speed:**", "- **Speed:** less\n- **Speed:**")),
                 "phase 3 has more than one `- **Speed:**` line")):
            self.assertEqual(self.problems(after), [said])

    def test_the_targets_that_a_speed_names_are_approved_too(self):
        targets = ("## Performance\n\nA table.\n\n### Targets\n\n- At least as "
                   "fast,\n  within 20%.\n\n```sh\n## run\nbench --clients 50\n"
                   "```\n")
        before, good = (document(*statuses).replace(
            "## Performance\n\nText.\n", targets).replace(
                "a target", "it meets the [targets](#targets)")
            for statuses in (("built", "planned", "planned"),
                             ("built", "built", "planned")))
        self.assertEqual(designs.parse(before)["problems"], [])
        self.assertEqual(self.problems(good, before), [])
        said = ["it changes `## Performance`, which holds the targets"]
        for old, new in (("At least as", "At least half as"),
                         ("within 20%", "within 60%"),
                         ("A table.", "Another table."),
                         # A program that measures less, in a code block
                         # whose heading ends no section.
                         ("--clients 50", "--clients 1")):
            self.assertIn(old, good)
            self.assertEqual(self.problems(good.replace(old, new), before),
                             said)
        # Wrapped anew it says the same.
        self.assertEqual(self.problems(good.replace(
            "At least as fast,\n  within", "At least as fast, within"),
            before), [])
        # The sections beside it are not the owner's targets.
        self.assertEqual(self.problems(good.replace(
            "## Risks\n\nText.", "## Risks\n\nAnother."), before), [])

    def test_the_command_compares_a_branch_with_its_base(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / designs.FOLDER).mkdir(parents=True)
            file, code = root / designs.FOLDER / "a.md", root / "code.cpp"
            another = root / designs.FOLDER / "b.md"

            def git(*arguments):
                return subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@t",
                     "-c", "commit.gpgsign=false", *arguments], cwd=root,
                    check=True, capture_output=True, text=True).stdout

            git("init", "-q")
            file.write_text(document("planned", "planned"))
            another.write_text(document("planned"))
            code.write_text("1")
            git("add", "-A")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD").strip()
            lower = document("built", "planned").replace("a target", "less")

            def run(text, built, branch="auto/phase-a-1-7",
                    change=lambda: None):
                git("reset", "-q", "--hard", base)
                file.write_text(text)
                code.write_text(built)
                change()
                git("add", "-A")
                git("commit", "-qm", "change")
                said = io.StringIO()
                with unittest.mock.patch.object(designs, "ROOT", root), \
                        redirect_stdout(said):
                    code_ = designs.main(["approved", "--base", base,
                                          "--branch", branch])
                return code_, said.getvalue()

            self.assertEqual(run(document("built", "planned"), "2"), (0, ""))
            failed, said = run(lower, "2")
            self.assertEqual(failed, 1)
            self.assertIn("docs/designs/a.md: it changes phase 1's `Speed`",
                          said)
            self.assertIn("which they approve", said)
            # A correction has nothing else in it: the owner decides on it.
            self.assertEqual(run(lower, "1"), (0, ""))
            # Another branch is no phase's, and another design no part of it.
            self.assertEqual(run(lower, "2", branch="feature")[0], 0)
            for change in (lambda: another.write_text("x"),
                           # Git names only the new place of a moved file,
                           # unless it is told to look for none.
                           lambda: another.rename(root / "b.md")):
                self.assertIn("docs/designs/b.md: another design's document",
                              run(document("built", "planned"), "2",
                                  change=change)[1])

    def test_ci_runs_it_on_a_phase_s_pull_request(self):
        text = (designs.ROOT / ".github/workflows/ci.yml").read_text()
        step = text.split("- name: Keep a phase to its approved design\n")[
            1].split("\n      - ")[0]
        self.assertIn(f"startsWith(github.head_ref, '{designs.PHASE_PREFIX}')",
                      step)
        self.assertIn('designs.py approved --base HEAD^1 --branch "${BRANCH}"',
                      step)

    def test_phases_left(self):
        for statuses, left in ((("built", "planned"), True),
                               (("built", "built"), False),
                               (("odd", "planned"), False)):
            self.assertEqual(designs.phases_left(
                {"a": designs.parse(document(*statuses))}), left)
        self.assertFalse(designs.phases_left({}))


def ran(outcome, days=1, agent="auto-design"):
    return {"action": "design", "agent": agent, "outcome": outcome, "time": (
        NOW - datetime.timedelta(days=days)).isoformat()}


class TurnTest(unittest.TestCase):
    def test_how_often_one_is_proposed(self):
        for log, spent in (
                ([], False), ([ran("success")], True),
                ([ran("rejected")], True), ([ran("no-progress")], True),
                ([ran("success", days=15)], False),
                ([ran("failure")], False), ([ran("usage-limit")] * 3, False),
                ([ran("failure"), ran("cancelled")], True),
                ([ran("quota-wait", agent=None)], False),
                ([dict(ran("success"), action="implement")], False)):
            self.assertEqual(designs.spent(log, NOW), spent, log)

    def test_the_turn(self):
        phase = state({"a": document("planned")})
        step = designs.take(FEATURE, phase, [ran("success")], NOW)
        self.assertEqual((step["action"], step["phase"]["design"]),
                         ("implement", "a"))
        self.assertIn("phase 1 of 1", step["reason"])
        step = designs.take(FEATURE, {"design": True}, [], NOW)
        self.assertEqual(step["action"], "design")
        self.assertEqual(designs.take(FEATURE, {"design": True},
                                      [ran("success")], NOW), FEATURE)
        step = designs.take(FEATURE, {"waits": "why"}, [], NOW)
        self.assertEqual((step["action"], step["reason"]),
                         ("implement", "room; designs: why"))

    def test_the_owners_request(self):
        step = designs.take(FEATURE, {"design": True}, [ran("success")], NOW,
                            "cluster")
        self.assertEqual((step["action"], step["request"]),
                         ("design", "cluster"))
        self.assertEqual(designs.take(FEATURE, {"waits": "why"}, [], NOW,
                                      "cluster")["action"], "none")
        self.assertEqual(designs.requested("design: pub/sub\n  please"),
                         "pub/sub please")
        for hint in ("improve", "", None, "after run 5"):
            self.assertEqual(designs.requested(hint), "")

    def test_which_turns_ask(self):
        upgrade = dict(FEATURE, action="upgrade")
        for step, focus, request, asks in (
                (FEATURE, "feature", "", True),
                (FEATURE, "performance", "", False),
                (FEATURE, "performance", "x", True),
                (upgrade, "feature", "", False),
                (upgrade, "feature", "x", True),
                ({"action": "none"}, "feature", "x", False)):
            self.assertEqual(designs.concerns(step, focus, request), asks)

    def test_next_prints_mains(self):
        with redirect_stdout(io.StringIO()) as said:
            self.assertEqual(designs.main(["next"]), 0)
        self.assertIsInstance(json.loads(said.getvalue()), dict)


if __name__ == "__main__":
    unittest.main()

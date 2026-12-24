"""Tests for designs.py: a large feature's design, and its phases."""

import datetime
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import designs

NOW = datetime.datetime(2026, 12, 24, 6, tzinfo=datetime.timezone.utc)
HOME = "Amadeus-cyf/redis-simple"
FEATURE = {"action": "implement", "pr": None, "reason": "room"}


def document(*statuses, needs=None):
    """A design whose phases have these statuses, each after the last."""
    needs = needs or ["none"] + [str(n) for n in range(1, len(statuses))]
    phases = "".join(
        f"### Phase {n}: Part {n}\n\n- **Status:** {status}\n"
        f"- **Needs:** {need}\n- **Adds:** a thing that takes\n  two lines\n"
        f"- **Checks:** a test\n\n"
        for n, (status, need) in enumerate(zip(statuses, needs), 1))
    return "# Design: Replication\n\nWhat it gives.\n\n" + "".join(
        f"## {name}\n\nText.\n\n" for name in designs.SECTIONS[:-1]
    ) + "## Phases\n\n" + phases


def pull(branch, merged=False, repository=HOME):
    return {"head": {"ref": branch, "repo": {"full_name": repository}},
            "merged_at": "2026-12-20T00:00:00Z" if merged else None}


def state(texts, opened=(), closed=(), request=""):
    return designs.state(
        {name: designs.parse(text) for name, text in texts.items()},
        [pull(branch) for branch in opened], closed, HOME, request)


class DocumentTest(unittest.TestCase):
    def test_a_good_one(self):
        found = designs.parse(document("built", "planned"))
        self.assertEqual(found["problems"], [])
        self.assertEqual(found["title"], "Replication")
        self.assertEqual(found["phases"][1], {
            "number": 2, "title": "Part 2", "status": "planned",
            "needs": "1", "adds": "a thing that takes two lines",
            "checks": "a test"})
        self.assertEqual(designs.parse(
            document("planned").replace("\n", "\r\n"))["problems"], [])

    def test_what_is_wrong_is_said(self):
        good = document("planned", "planned")
        for old, new, said in (
                ("# Design: ", "# ", "first line"),
                ("## Left out\n\nText.", "## Left out\n", "`## Left out`"),
                ("## Risks", "## Dangers", "`## Risks`"),
                ("### Phase 2", "### Phase 3", "not numbered"),
                ("### Phase", "### Step", "0 phases"),
                ("- **Checks:** a test\n", "", "phase 1 has no `- **Checks"),
                ("Status:** planned", "Status:** done", "status is not one"),
                ("Needs:** 1", "Needs:** 2", "itself or a later"),
                ("Needs:** 1", "Needs:** the first", "not `none` or")):
            with self.subTest(said=said):
                self.assertIn(old, good)
                self.assertIn(said, "; ".join(
                    designs.parse(good.replace(old, new))["problems"]))
        self.assertIn("phase 2 is built before a phase it needs",
                      designs.parse(document("planned", "built"))["problems"])
        many = designs.MOST_PHASES + 1
        self.assertIn(f"it has {many} phases", designs.parse(
            document(*["planned"] * many))["problems"][0])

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
            {}, [pull("auto/design-x", repository="else/redis-simple")], [],
            HOME), {"design": True})

    def test_a_phase_closed_unmerged_waits_for_the_owner(self):
        texts = {"a": document("built", "planned")}
        gone = [pull("auto/phase-a-2-77")]
        self.assertIn("a: its phase 2 was closed", state(
            texts, closed=gone)["waits"])
        self.assertEqual(state(texts, closed=gone, request="A")["phase"][
            "number"], 2)
        # A merged one corrected the design, so the phase is still to come.
        self.assertIn("phase", state(texts, closed=[
            pull("auto/phase-a-2-77", merged=True)]))
        # Another design goes on meanwhile.
        self.assertEqual(state(dict(texts, b=document("planned")),
                               closed=gone)["phase"]["design"], "b")

    def test_a_design_that_cannot_be_read_is_not_built(self):
        self.assertIn("docs/designs/a.md has not the form",
                      state({"a": "# x"})["waits"])
        self.assertIn("has not the form",
                      state({"a": "# x"}, request="a")["waits"])

    def test_a_request_names_a_design_or_a_new_feature(self):
        texts = {"a": document("planned"), "b": document("planned")}
        self.assertEqual(state(texts, request="b")["phase"]["design"], "b")
        self.assertEqual(state(texts, request="pub sub"), {"design": True})

    def test_branches(self):
        self.assertEqual(designs.phase_of("auto/phase-pub-sub-12-345"),
                         ("pub-sub", 12))
        for branch in ("auto/phase-x", "auto/design-1", "", None):
            self.assertIsNone(designs.phase_of(branch))
        self.assertTrue(designs.is_design("auto/design-2026-12-24-5"))
        only = ["docs/designs/a.md"]
        self.assertTrue(designs.is_design("auto/phase-a-2-77", only))
        for branch, names in (("auto/phase-a-2-77", ()),
                              ("auto/phase-a-2-77", only + ["README.md"]),
                              ("docs", only), (None, only)):
            self.assertFalse(designs.is_design(branch, names))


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

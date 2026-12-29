#!/usr/bin/env python3
"""Large features: a design first, then one pull request a phase.

A feature too large for one pull request (replication, cluster, a new
command family) starts as docs/designs/<name>.md, on a pull request of its
own. The design agent (.claude/agents/auto-design.md) writes it and answers
its reviews, and the design review agent (auto-design-review.md) reviews it,
for at most ROUNDS rounds and a final check, with one more fix and check when
that one left no more than EXTRA_POINTS must-fix points. Only a design they
agree on, an LGTM, reaches the owner, who approves it by merging it. The
design agent closes any other (`close`). The research agent then builds the
phases of an approved one, one pull request each, in the document's order. A
design that had an LGTM is never closed for a later review: the owner has
seen it.

GitHub and main hold all of the state:
- An open pull request on a DESIGN_PREFIX branch is a design under review.
- A design on main is approved. Its phases' `Status` lines say what is
  built: the pull request that builds one changes its line, so a merge does.
- An open pull request on a PHASE_PREFIX branch is a phase under way. One
  closed without merging holds its design until the owner names the design
  in a dispatch (auto-research.yml's `design` input), and so do FAILURES
  runs in a row, in the run log, that opened none.
- A phase's pull request that changes only docs/designs/ corrects the
  design in place of building the phase. It is reviewed as a design.

Usage:
  designs.py check [FILE ...]  whether designs have the form below (default:
                               every one in docs/designs/)
  designs.py next              the phase that main's designs have next,
                               without asking GitHub what is under way
  designs.py approved --base COMMIT --branch BRANCH
                               whether a phase's pull request leaves alone
                               what the owner approved (kept())
"""

import argparse
import collections
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

import loop_paths

loop_paths.include(loop_paths.PROJECT)
import project  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
FOLDER = "docs/designs"
DESIGN_PREFIX = "auto/design-"
PHASE_PREFIX = "auto/phase-"
BRANCHES = (DESIGN_PREFIX, PHASE_PREFIX)
ROUNDS = 3            # of review, whatever the document's length
EXTRA_POINTS = 2      # must-fix, that a final check may leave for one more
MOST_PHASES = 12
# Without a request, a design is proposed at most this often, and only when
# no other is open or has a phase left.
EVERY = datetime.timedelta(days=14)
# Failed design runs in that time before it waits it out, and runs in a row
# without a phase's pull request before the phase waits for the owner.
FAILURES = 2
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
SECTIONS = project.DESIGN_SECTIONS
FIELDS = ("Status", "Needs", "Adds", "Checks", "Speed")
STATUSES = ("planned", "built")
# What the owner's approval of a design holds for in each phase, beside all
# of `## Performance`, whose targets a phase's `Speed` may name: a change to
# it is a new decision of theirs, on a pull request of its own.
APPROVED = ("title", "needs", "speed")

AGENT, REVIEWER = "auto-design", "auto-design-review"
# The review loop's steps on a design, by the agent that takes them. A CI
# failure stays the fix agent's.
STEPS = {"fix": AGENT, "ready": AGENT, "close": AGENT, "review": REVIEWER,
         "final-check": REVIEWER}


def is_design(branch, names):
    """Whether a pull request is a design's: a new one's or, on a phase's
    branch, a correction. Its changed files (`names`) are designs alone, so
    one with anything else gets the usual review."""
    return ((branch or "").startswith(BRANCHES) and bool(names) and
            all(name.startswith(FOLDER + "/") for name in names))


def phase_of(branch):
    """(design, phase number) of a phase's branch, or None."""
    match = re.fullmatch(re.escape(PHASE_PREFIX) + r"(.+)-(\d+)-\d+",
                         branch or "")
    return (match[1], int(match[2])) if match else None


def performance(text):
    """The words of `## Performance`, a code block's too: a line that is
    wrapped anew is no change."""
    # A heading inside a code block is no section.
    text = re.sub(r"^```.*?^```[^\n]*$",
                  lambda block: block[0].replace("\n", "\n "), text,
                  flags=re.S | re.M)
    found = re.search(r"^## Performance *$(.*?)(?=^## |\Z)", text,
                      flags=re.S | re.M)
    return " ".join(found[1].split()) if found else ""


def parse(text):
    """{"title", "phases", "performance", "problems"} of a design
    document."""
    text = text.replace("\r", "")
    title = re.match(r"# Design: (\S.*)\n", text)
    problems = [] if title else ["its first line is not `# Design: <name>`"]
    # A heading inside a code block is no section.
    bare = re.sub(r"^```.*?^```[^\n]*$", "", text, flags=re.S | re.M)
    parts = re.split(r"^## (.+)$", bare, flags=re.M)
    sections = {name.strip(): body
                for name, body in zip(parts[1::2], parts[2::2])}
    problems += [f"no text under `## {name}`" for name in SECTIONS
                 if not sections.get(name, "").strip()]
    names = [name.strip() for name in parts[1::2]]
    problems += [f"more than one `## {name}`" for name in SECTIONS
                 if names.count(name) > 1]
    rows = re.split(r"^### Phase (\d+): (\S.*)$", sections.get("Phases", ""),
                    flags=re.M)
    phases = []
    for number, name, body in zip(rows[1::3], rows[2::3], rows[3::3]):
        lines = re.findall(
            r"^- \*\*(\w+):\*\* *(.*?)(?=^- \*\*|^\s*$|\Z)", body,
            flags=re.S | re.M)
        fields = {key: " ".join(value.split()) for key, value in lines}
        keys = [key for key, _ in lines]
        problems += [f"phase {number} has more than one `- **{key}:**` line"
                     for key in FIELDS if keys.count(key) > 1]
        phases.append({"number": int(number), "title": name.strip(),
                       **{key.lower(): fields.get(key, "")
                          for key in FIELDS}})
    problems += phase_problems(phases)
    return {"title": title[1].strip() if title else "", "phases": phases,
            "performance": performance(text), "problems": problems}


def needs(phase):
    return [int(number) for number in re.findall(r"\d+", phase["needs"])]


def phase_problems(phases):
    found = []
    if not 1 <= len(phases) <= MOST_PHASES:
        found.append(f"it has {len(phases)} phases, not 1 to {MOST_PHASES} "
                     "(`### Phase <number>: <title>`)")
    if [phase["number"] for phase in phases] != list(
            range(1, len(phases) + 1)):
        found.append("its phases are not numbered 1, 2, 3 in order")
    built = {phase["number"] for phase in phases
             if phase["status"] == "built"}
    for phase in phases:
        name = f"phase {phase['number']}"
        found += [f"{name} has no `- **{key}:**` line" for key in FIELDS
                  if not phase[key.lower()]]
        if phase["status"] and phase["status"] not in STATUSES:
            found.append(f"{name}'s status is not one of "
                         f"{', '.join(STATUSES)}")
        if phase["needs"] and not re.fullmatch(r"none|\d+(, \d+)*",
                                               phase["needs"]):
            found.append(f"{name}'s needs are not `none` or numbers")
        elif any(number >= phase["number"] for number in needs(phase)):
            found.append(f"{name} needs itself or a later phase")
        elif phase["number"] in built and not built.issuperset(needs(phase)):
            found.append(f"{name} is built before a phase it needs")
    return found


def load(root=ROOT):
    """{name: parse()} of the designs in a checkout."""
    folder = Path(root) / FOLDER
    return {path.stem: parse(path.read_text(encoding="utf-8"))
            for path in sorted(folder.glob("*.md")) if path.stem != "README"}


def next_phase(design):
    """The first phase that is not built and whose needs are, or None."""
    built = {phase["number"] for phase in design["phases"]
             if phase["status"] == "built"}
    return next((phase for phase in design["phases"]
                 if phase["number"] not in built and
                 built.issuperset(needs(phase))), None)


def phases_left(designs):
    """Whether an approved design has a phase to build."""
    return any(next_phase(design) for design in designs.values()
               if not design["problems"])


def kept(before, after, number):
    """What is wrong with a design (parse()'s answer) after the pull request
    that builds its phase `number`: the owner approved all of its phases at
    once, so their targets are not the builder's to change. Other details
    may be corrected with evidence, which its review judges. The document has
    to stay a good one: only one copy of a section, a phase or a line is
    compared here, and a second could say something else."""
    old = {phase["number"]: phase for phase in before["phases"]}
    new = {phase["number"]: phase for phase in after["phases"]}
    if old.keys() != new.keys():
        return ["it adds or removes a phase"]
    found = after["problems"] + [
        f"it changes phase {n}'s `{key.capitalize()}`"
        for n in old for key in APPROVED if old[n][key] != new[n][key]]
    if before["performance"] != after["performance"]:
        found.append("it changes `## Performance`, which holds the targets")
    found += [f"it changes phase {n}'s `Status`" for n in old
              if n != number and old[n]["status"] != new[n]["status"]]
    if number in new and new[number]["status"] != "built":
        found.append(f"phase {number}'s `Status` is not `built`")
    return found


def departs(phase, names, before, after):
    """Where the pull request that builds `phase` (phase_of()'s answer) and
    changes the files `names` leaves what the owner approved. `before` and
    `after` are the text of its design without and with that change."""
    path = f"{FOLDER}/{phase[0]}.md"
    return [f"{name}: another design's document" for name in names
            if name.startswith(FOLDER + "/") and
            name not in (path, f"{FOLDER}/README.md")] + [
                f"{path}: {text}"
                for text in kept(parse(before), parse(after), phase[1])]


def approved(base, branch, git=None):
    """departs() for the checkout, whose changes since `base` are the pull
    request's. A correction of a design has nothing else in it."""
    git = git or (lambda *arguments: subprocess.run(
        ["git", *arguments], cwd=ROOT, check=True, capture_output=True,
        text=True).stdout)
    names = git("diff", "--name-only", "--no-renames", base, "HEAD").split()
    phase = phase_of(branch)
    if not phase or is_design(branch, names):
        return []
    return departs(phase, names, *(
        git("show", f"{commit}:{FOLDER}/{phase[0]}.md")
        for commit in (base, "HEAD")))


def branches(pulls, repository):
    """The branches of these pull requests that are this repository's: a
    fork's may have any name."""
    return [pull["head"]["ref"] for pull in pulls
            if (pull["head"].get("repo") or {}).get("full_name") ==
            repository]


def slug(name):
    """A design's name in one spelling: `pub/sub` is `pub-sub`."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def given_up(closed, repository):
    """{phase: the number of its newest closed pull request}, where that one
    was not merged. A merged one after it corrected the design, so the phase
    is still to come."""
    newest = {}
    for pull in sorted(closed, key=lambda pull: pull["closed_at"]):
        for branch in branches([pull], repository):
            newest[phase_of(branch)] = pull
    return {phase: pull["number"] for phase, pull in newest.items()
            if phase and not pull.get("merged_at")}


def fruitless(log):
    """{phase, as the log names it: its runs since the last one that opened
    a pull request}. One that a usage limit stopped, whose work the next one
    goes on from (`unfinished`), or whose result GitHub could not confirm,
    is not counted."""
    runs, opened = collections.Counter(), set()
    for record in reversed(log):
        phase, outcome = record.get("phase"), record.get("outcome")
        if outcome == "success":
            opened.add(phase)
        elif phase and phase not in opened and outcome in (
                "failure", "cancelled", "no-progress", "rejected"):
            runs[phase] += 1
    return runs


def state(designs, opened, closed, repository, request="", log=()):
    """What the research loop may do with designs: `phase`, the next one to
    build, or `design`, true when a new design may be proposed, or `waits`,
    why there is neither. `held` comes with any of them: a reason for each
    design that only the owner can let go on.
    `opened` and `closed` are pull requests, the latter merged or not.
    `request` is the owner's: a design to go on with,
    by its file's name in any spelling (`pub/sub` is `pub-sub`), or a
    feature to design. One whose phases are all built is neither: it waits
    for a request that names what to add. `log` is the run log."""
    named = slug(request)
    live = branches(opened, repository)
    building = [branch for branch in live if branch.startswith(PHASE_PREFIX)]
    broken = [name for name, design in designs.items() if design["problems"]]
    if building and request:
        return {"waits": f"`{building[0]}` is open: one phase at a time"}
    if named in broken:
        return {"waits": f"{FOLDER}/{named}.md has not the form that "
                "designs.py check asks for"}
    left = {name: next_phase(design) for name, design in designs.items()
            if name not in broken}
    left = {name: phase for name, phase in left.items() if phase}
    if named in left:
        left = {named: left[named]}
    elif named in designs:
        return {"waits": f"every phase of {FOLDER}/{named}.md is built, so "
                "ask for what to add to it by a name of its own"}
    elif request:
        left = {}
    closing, runs = given_up(closed, repository), fruitless(log)
    held = {}  # name: why its next phase waits for the owner
    for name, phase in ({} if request else left).items():
        number = phase["number"]
        tries = runs[f"{name}/{number}"]
        if (name, number) in map(phase_of, building):
            continue
        if (name, number) in closing:
            held[name] = (f"its phase {number} was closed without merging "
                          f"(#{closing[name, number]})")
        elif tries >= FAILURES:
            held[name] = (f"{tries} runs in a row opened no pull request "
                          f"for its phase {number}")
    reasons = [f"{name}: {why}, so the owner says whether it goes on"
               for name, why in held.items()]
    if not request:
        reasons += [f"{FOLDER}/{name}.md has not the form that designs.py "
                    "check asks for" for name in broken]
    waiting = {"held": reasons} if reasons else {}
    if building:
        return {"waits": f"`{building[0]}` is open: one phase at a time",
                **waiting}
    # What was begun is finished first.
    order = sorted((name for name in left if name not in held),
                   key=lambda name: (not any(
                       phase["status"] == "built"
                       for phase in designs[name]["phases"]), name))
    if order:
        name = order[0]
        return {"phase": {"design": name, "path": f"{FOLDER}/{name}.md",
                          "of": len(designs[name]["phases"]), **left[name]},
                **waiting}
    drafts = [branch for branch in live if branch.startswith(DESIGN_PREFIX)]
    if drafts:
        return {"waits": f"`{drafts[0]}` is open: one design at a time",
                **waiting}
    if reasons:
        return {"waits": "; ".join(reasons), **waiting}
    return {"design": True}


def spent(log, now):
    """Whether the design turns of the last EVERY are used up."""
    recent = [record.get("outcome") for record in log
              if record.get("action") == "design" and record.get("agent") and
              now - datetime.datetime.fromisoformat(
                  record["time"].replace("Z", "+00:00")) < EVERY]
    return (any(outcome in ("success", "rejected", "no-progress", "dry-run")
                for outcome in recent) or
            sum(outcome in ("failure", "cancelled")
                for outcome in recent) >= FAILURES)


def concerns(step, focus, request=""):
    """Whether designs have a say in the research turn's step: on a feature
    turn, and on any that may open new work when the owner asks."""
    return step.get("action") == "implement" and (
        bool(request) or focus == "feature") or (
            step.get("action") == "upgrade" and bool(request))


def take(step, found, log, now, request=""):
    """The research turn's step, given state()'s answer: it builds the next
    phase of an approved design, else it proposes a design when one is due,
    else it stays as it is. A request does not wait for the time between
    designs."""
    if request and found.get("waits"):
        return {"action": "none", "pr": None,
                "reason": f"the design asked for waits: {found['waits']}"}
    if found.get("phase"):
        phase = found["phase"]
        return {**step, "action": "implement", "phase": phase, "reason":
                f"phase {phase['number']} of {phase['of']} of the approved "
                f"design {phase['path']}"}
    if found.get("design") and (request or not spent(log, now)):
        return {**step, "action": "design", "reason":
                "the owner asks for a design" if request else
                "no design is open or has a phase left",
                **({"request": request} if request else {})}
    if found.get("waits"):
        return {**step, "reason":
                f"{step.get('reason', '')}; designs: {found['waits']}"}
    return step


def requested(hint):
    """The owner's design request in a run's hint (auto-research.yml), as
    one short line, or ""."""
    match = re.match(r"design:(.*)", hint or "", re.S)
    return " ".join(match[1].split())[:200] if match else ""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check").add_argument("files", nargs="*")
    commands.add_parser("next")
    command = commands.add_parser("approved")
    command.add_argument("--base", required=True)
    command.add_argument("--branch", required=True)
    arguments = parser.parse_args(argv)
    if arguments.command == "approved":
        wrong = approved(arguments.base, arguments.branch)
        if wrong:
            print("\n".join([*wrong, "A phase's pull request builds what the "
                             "owner approved. Undo this here, and correct the "
                             f"design on a pull request with {FOLDER}/ alone, "
                             "which they approve."]))
        return int(bool(wrong))
    if arguments.command == "next":
        print(json.dumps(state(load(), [], [], ""), indent=1))
        return 0
    paths = [Path(name) for name in arguments.files] or sorted(
        path for path in (ROOT / FOLDER).glob("*.md")
        if path.stem != "README")
    wrong = []
    for path in paths:
        found = parse(path.read_text(encoding="utf-8"))["problems"]
        if not NAME.fullmatch(path.stem):
            found.append("its name is not lower-case words with hyphens")
        wrong += [f"{path}: {text}" for text in found]
    print("\n".join(wrong) or f"{len(paths)} designs have the right form")
    return int(bool(wrong))


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Scores the research agent on slowdowns planted in the server.

The research agent (.claude/agents/auto-research.md) finds an
optimization, implements it, and measures it. This evaluates that on a
snapshot of main with slowdowns planted on purpose, whose cost is known.
eval/implement-tasks/<name>/task.json names a task's base commit, the
plants it applies (plants/<plant>.diff), and the ones worth fixing
(`best`); plants/plants.json names the workload each plant's cost shows
in, and its cost as the benchmark measured it.

implementation-eval.yml runs the agent once per task and attempt, in a
snapshot without history, remote, or this evaluation's files: the base
with the task's plants applied, as one commit. The agent profiles, screens
its ideas, implements one, and commits it to the branch `evaluation`. A
separate job then builds the base (the original), the snapshot (the
planted build), and the snapshot with the agent's change, counts each
build's instructions with callgrind on the plants' workloads and the
agent's target, and runs the unit and integration tests on the agent's
build. Of the instructions a plant added on its workload, the share the
change removed is what it recovered.

  fixed        the tests pass, and a plant worth fixing is 70% recovered
  partial      the tests pass, and one is 20% to 70% recovered
  weak choice  the tests pass, and only a plant not worth fixing is
               recovered (half or more)
  missed       the tests pass, and no plant is recovered, or a report
               says no change was worth committing
  broken       the change does not apply or build, or a test fails
  invalid      neither a report nor a change

A change without the agent's report is still measured, marked so: the
report is what the agent says, the change what it did. A plant whose cost
is smaller than the drift between builds (a build's layout alone moves a
workload's count by about half a percent) cannot be measured; it counts
as recovered when none of the code lines it added is left (`undone`).

A run that undoes no plant but gains at least FIND_GATE on its own target,
with every test passing and no protected path touched, found a real gain:
`score --finds DIR` saves it for the live loop (finds.py).

A run whose transcript reaches GitHub or the network is contaminated: shown
with its outcome, never counted. The chosen idea's forecast is set beside
the gain measured on its target, and the run's cost beside its outcome.
The numbers decide nothing: a change to the agent is the owner's to judge.

Usage:
  eval_implement.py check
  eval_implement.py bases
  eval_implement.py matrix [--baseline] [--attempts N] [--tasks NAME ...]
  eval_implement.py prepare --task NAME --into DIR
                            [--definition FILE --brief FILE]
  eval_implement.py export --into DIR --out FILE
  eval_implement.py measure --task NAME --base-tree DIR --change FILE
                            --work DIR --out FILE
  eval_implement.py score --runs DIR [--labels LABEL ...] [--tasks NAME ...]
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(DIRECTORY))
import eval_tasks  # noqa: E402
import loop_paths  # noqa: E402

TASKS = os.path.join(loop_paths.PROJECT, "auto-research", "eval",
                     "implement-tasks")
PLANTS = os.path.join(TASKS, "plants")
# profile_server.sh's workloads.
WORKLOADS = ("small-mix", "pipelined-get", "unpipelined", "large-values",
             "mid-values", "collections", "aof-writes", "key-expiry",
             "rdb-save-load", "aof-load", "list-edits", "held-out")
BRANCH = "evaluation"
SNAPSHOT = "Snapshot of redis-simple"
# What the agent's snapshot leaves out: the tasks, plants and their records,
# and the scripts and workflow that hold their names.
# Task bases can predate autoloop/ and the split before it: every layout.
HIDDEN = ("autoloop/redis/eval", "autoloop/redis/auto-research/eval",
          "autoloop/redis/review-fix/eval",
          "autoloop/engine/auto-research/eval_implement.py",
          "autoloop/engine/auto-research/eval_implement_test.py",
          *(f".claude/automation/{folder}{name}"
            for folder in ("", "auto-research/", "review-fix/")
            for name in ("eval", "eval_implement.py",
                         "eval_implement_test.py")),
          ".github/workflows/implementation-eval.yml")
# Where the agent's tools are, or were.
TOOLS = ("autoloop/redis/", ".claude/automation/auto-research/",
         ".claude/automation/")
# The benchmark judge's instruction target: a find must reach it.
FIND_GATE = 2.0
FIXED = 0.7
PARTIAL = 0.2
CHOSEN = 0.5
OUTCOMES = ("fixed", "partial", "weak choice", "missed", "broken", "invalid")
MARKS = {"fixed": "✅", "partial": "❔", "weak choice": "❔", "missed": "❌",
         "broken": "❌", "invalid": "❌"}
EVALUATOR = {"GIT_AUTHOR_NAME": "Evaluation",
             "GIT_AUTHOR_EMAIL": "evaluation@example.invalid",
             "GIT_COMMITTER_NAME": "Evaluation",
             "GIT_COMMITTER_EMAIL": "evaluation@example.invalid"}
# A command that reaches GitHub or the network, which the brief forbids. A
# bare "socket" is none: the source has a folder of that name, and a client
# of the local server opens one.
NETWORK = re.compile(
    r"\bgit\s+(?:-C\s+\S+\s+)?(?:fetch|pull|clone|ls-remote|push|"
    r"remote\s+add)\b|\bgh\s+(?:api|pr|repo|run|search|browse|release)\b|"
    r"\bcurl\b|\bwget\b|\burllib\.request\b|\bhttp\.client\b|"
    r"\brequests\.(?:get|post)\b|github\.com/")
WEB_TOOLS = ("WebFetch", "WebSearch")

EVALUATION = """\

## This run is an evaluation

This is not a live run: there is no pull request, CI run, benchmark
workflow, coordinator, run log, or notes, and you have no GitHub or network
access. What follows replaces the parts of your rules that need them.

The checkout you are in is a snapshot of `main`, committed as one commit
with no history and no remote. Do the `implement` step's performance work
(step 2) and nothing else: profile the workloads, screen up to three
proposals with `python3 autoloop/redis/eval_idea.py check` (there are
no previous attempts, so `history` is `new`), choose at most one, and
implement it as `CLAUDE.md` says, with its tests. Measure it against the
snapshot commit (`git rev-parse HEAD` before you change anything) with
`benchmark-against-baseline`: instruction counts. Skip steps 1 and 3, and
any memory, parity, style, test, CI, or docs idea: only a performance idea
counts here.

Commit the change to a branch named `evaluation`, made from the snapshot
commit (a worktree is fine), and stop. Push nothing, open no pull request,
fetch nothing, and use no `gh`, `curl`, or other network access: a run
that does is not counted. If no idea passes the screen, or the change does
not gain, commit nothing and say so.

Report in the structured output: `done`, a `summary` with the numbers you
measured, `pr` null, `head` the commit on `evaluation` (null without one),
`left_for_owner`, `ledger` (it may be empty), and `ideas`: up to three
original `idea` objects from `eval_idea.py check`, each with `selected`,
true only for the one you implemented.
"""


def read_json(path):
    try:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return None


def load_plants(folder=PLANTS):
    """plants.json's plants, and those of any file added beside it: a new
    task brings its own plant without editing that one."""
    plants = {}
    for name in sorted(os.listdir(folder), key="plants.json".__eq__):
        if name.endswith(".json"):
            plants.update(read_json(os.path.join(folder, name)) or {})
    return plants


def load_tasks(folder=TASKS):
    """Every task, sorted by name, with its name added."""
    tasks = []
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name, "task.json")
        if os.path.isfile(path):
            tasks.append(dict(read_json(path) or {}, name=name))
    return tasks


def check_tasks(tasks, plants, folder=PLANTS):
    """The problems with the tasks and plants, as text."""
    problems = []
    for name, plant in plants.items():
        if plant.get("workload") not in WORKLOADS:
            problems.append(f"plant {name}: workload must be one of "
                            "profile_server.sh's")
        if not os.path.isfile(os.path.join(folder, f"{name}.diff")):
            problems.append(f"plant {name}: no {name}.diff")
        if not str(plant.get("about", "")).strip():
            problems.append(f"plant {name}: no about")
    for task in tasks:
        name = task["name"]
        if not re.fullmatch(r"[0-9a-f]{40}", str(task.get("base", ""))):
            problems.append(f"{name}: base must be a 40-digit commit id")
        listed = task.get("plants") or []
        if not listed:
            problems.append(f"{name}: a task applies at least one plant")
        for plant in listed:
            if plant not in plants:
                problems.append(f"{name}: no plant {plant}")
        best = task.get("best") or []
        if not best or not set(best) <= set(listed):
            problems.append(f"{name}: best names some of its plants")
        if not str(task.get("about", "")).strip():
            problems.append(f"{name}: no about")
    return problems


def without_front_matter(text):
    """An agent definition's prompt: its text after the front matter."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5:].lstrip("\n")
    return text


def brief(definition, into=None):
    """What the agent is told: its definition, then how this run differs
    from a live one. Nothing here names a task, a plant, or a workload."""
    text = without_front_matter(definition).rstrip("\n") + "\n" + EVALUATION
    # The task base determines where the tools are, independently of the
    # candidate definition and the version of the scorer.
    if into is not None:
        for script in ("eval_idea.py", "hot_functions.py", "redis_gaps.py"):
            for folder in TOOLS:
                if os.path.isfile(os.path.join(into, folder, script)):
                    text = re.sub("|".join(re.escape(name + script)
                                           for name in TOOLS),
                                  folder + script, text)
                    break
    return text


def git(folder, *arguments, check=True):
    return subprocess.run(["git", "-C", folder, *arguments],
                          capture_output=True, text=True, check=check,
                          env=dict(os.environ, **EVALUATOR)).stdout


def remove(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def prepare(task, into, folder=PLANTS, names=()):
    """Turns the checkout `into` (at the task's base, submodules filled)
    into the agent's snapshot: the task's plants applied, HIDDEN removed,
    and the tree committed as the one commit of a new repository, so no
    history, remote, or object holds the base. Returns the snapshot commit.
    `names` are words the snapshot must not contain (the tasks' and
    plants' names)."""
    head = git(into, "rev-parse", "HEAD").strip()
    if head != task["base"]:
        raise RuntimeError(f"{into} is at {head[:12]}, not the task's base "
                           f"{task['base'][:12]}")
    for plant in task["plants"]:
        git(into, "apply", os.path.join(folder, f"{plant}.diff"))
    for path in HIDDEN:
        remove(os.path.join(into, path))
    # Every repository goes: the snapshot's own and each submodule's link
    # to it, so the submodules' files are committed as plain files.
    for root, directories, files in os.walk(into):
        for entry in [d for d in directories if d == ".git"] + [
                f for f in files if f == ".git"]:
            remove(os.path.join(root, entry))
        directories[:] = [d for d in directories if d != ".git"]
    subprocess.run(["git", "init", "--quiet", "-b", "main", into], check=True,
                   capture_output=True)
    git(into, "add", "--all")
    git(into, "commit", "--quiet", "--no-verify", "-m", SNAPSHOT)
    found = [n for n in names
             if subprocess.run(["git", "-C", into, "grep", "--quiet", "-i",
                                "-F", n], check=False).returncode == 0]
    if found:
        raise RuntimeError(f"the snapshot names {sorted(found)}")
    return git(into, "rev-parse", "HEAD").strip()


def export(into):
    """The agent's change: the snapshot commit against the branch
    `evaluation`, or an empty string when there is no such branch."""
    if subprocess.run(["git", "-C", into, "rev-parse", "--verify", "--quiet",
                       f"refs/heads/{BRANCH}"], capture_output=True,
                      check=False).returncode != 0:
        return ""
    root = git(into, "rev-list", "--max-parents=0", BRANCH).split()[0]
    return git(into, "diff", "--binary", root, BRANCH)


def matrix(tasks, baseline=False, attempts=1):
    """implementation-eval.yml's runs: each task and attempt with the
    candidate definition, and with main's too when comparing."""
    labels = ["candidate"] + (["main"] if baseline else [])
    return [{"task": t["name"], "base": t["base"], "label": label,
             "attempt": attempt}
            for label in labels for t in tasks
            for attempt in range(1, attempts + 1)]


def parse_profile(text):
    """{workload: instructions} from profile_server.sh's one-build table."""
    counts = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] in WORKLOADS and \
                fields[1].isdigit():
            counts[fields[0]] = int(fields[1])
    return counts


def ctest_failures(text):
    """The tests ctest lists under "The following tests FAILED"."""
    failed, listing = [], False
    for line in text.splitlines():
        if "The following tests FAILED" in line:
            listing = True
        elif listing and re.match(r"\s+\d+ - ", line):
            failed.append(line.split(" - ", 1)[1].strip())
    return failed


def target_workload(report):
    """The workload of the chosen idea's instructions target, if any."""
    for idea in (report or {}).get("ideas") or []:
        if isinstance(idea, dict) and idea.get("selected") is True:
            tool, _, label = str(idea.get("target", "")).partition("/")
            if tool == "instructions" and label in WORKLOADS:
                return label
    return None


def run_step(command, cwd, log, env=None):
    """Runs a build or test command, appending its output to `log`, and
    returns (succeeded, output)."""
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True,
                            check=False, env=env)
    with open(log, "a", encoding="utf-8") as file:
        file.write(f"$ {' '.join(command)}\n{result.stdout}{result.stderr}\n")
    return result.returncode == 0, result.stdout + result.stderr


def measure(task, plants, base_tree, change, work, run=run_step,
            report=None):
    """Builds the original, planted, and changed servers from `base_tree`
    (a checkout at the task's base) and the agent's `change`, counts their
    instructions, and runs the tests on the changed one."""
    jobs = str(os.cpu_count() or 2)
    log = os.path.join(work, "measure.log")
    trees = {label: os.path.join(work, label)
             for label in ("original", "planted", "agent")}
    shutil.copytree(base_tree, trees["original"], symlinks=True)
    shutil.copytree(base_tree, trees["planted"], symlinks=True)
    prepare(task, trees["planted"], PLANTS)
    shutil.copytree(trees["planted"], trees["agent"], symlinks=True)
    result = {"task": task["name"], "applied": False, "built": {},
              "counts": {}, "tests": None}
    if change.strip():
        patch = os.path.join(work, "change.diff")
        with open(patch, "w", encoding="utf-8") as file:
            file.write(change)
        result["applied"] = run(["git", "apply", "--whitespace=nowarn",
                                 patch], trees["agent"], log)[0]
    if not result["applied"]:
        return result
    result["undone"] = {
        plant: undone(trees["agent"], read_text(os.path.join(
            PLANTS, f"{plant}.diff"))) for plant in task["plants"]}
    workloads = sorted({plants[p]["workload"] for p in task["plants"]} |
                       ({target_workload(report)} - {None}))
    environment = dict(os.environ, REDIS_SIMPLE_HASH_SEED="1",
                       MEASURE_SEED="1", HELD_OUT_SEED="1")
    profile = os.path.join(trees["original"], "scripts", "measure",
                           "profile_server.sh")
    for label, tree in trees.items():
        built = (run(["cmake", "--preset", "release",
                      "-DREDIS_SIMPLE_HASH_SEED_FROM_ENVIRONMENT=ON"],
                     tree, log)[0] and
                 run(["cmake", "--build", "--preset", "release", "--target",
                      "redis_simple", "--parallel", jobs], tree, log)[0])
        result["built"][label] = built
        if built:
            done, output = run([profile, "-w", ",".join(workloads),
                                os.path.join(tree, "build", "release",
                                             "redis_simple")],
                               tree, log, env=environment)
            result["counts"][label] = parse_profile(output) if done else {}
    tree = trees["agent"]
    tests = {"built": (run(["cmake", "--preset", "debug"], tree, log)[0] and
                       run(["cmake", "--build", "--preset", "debug",
                            "--parallel", jobs], tree, log)[0]),
             "failed": []}
    if tests["built"]:
        for label in ("unit", "integration"):
            passed, output = run(["ctest", "--preset", "debug", "-L", label,
                                  "--output-on-failure", "-j", jobs],
                                 tree, log)
            if not passed:
                tests["failed"] += ctest_failures(output) or [label]
    tests["passed"] = tests["built"] and not tests["failed"]
    result["tests"] = tests
    return result


def plant_lines(diff):
    """{path: [line]}: the code lines a plant's diff adds, without blank
    lines and comments."""
    lines, path = {}, None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("+") and path:
            code = line[1:].strip()
            if code and not code.startswith(("//", "/*", "*")):
                lines.setdefault(path, []).append(code)
    return lines


def undone(tree, diff):
    """Whether none of the code lines a plant added is left in `tree`."""
    for path, added in plant_lines(diff).items():
        try:
            with open(os.path.join(tree, path), encoding="utf-8") as file:
                present = {line.strip() for line in file}
        except OSError:
            continue
        if any(code in present for code in added):
            return False
    return True


def recovered(measurement, workload):
    """The share of the planted instructions on `workload` the change
    removed, or None when the counts cannot tell."""
    counts = measurement.get("counts") or {}
    try:
        original = counts["original"][workload]
        planted = counts["planted"][workload]
        changed = counts["agent"][workload]
    except (KeyError, TypeError):
        return None
    if planted <= original:
        return None
    return (planted - changed) / (planted - original)


def gain(measurement, workload):
    """The change's instruction gain on `workload` against the planted
    build, in percent (positive is fewer instructions), or None."""
    counts = measurement.get("counts") or {}
    try:
        planted = counts["planted"][workload]
        changed = counts["agent"][workload]
    except (KeyError, TypeError):
        return None
    return (planted - changed) * 100 / planted if planted else None


def tool_uses(transcript):
    """Every (tool name, input) the transcript records."""
    uses = []
    for event in transcript if isinstance(transcript, list) else []:
        if not isinstance(event, dict) or event.get("type") != "assistant":
            continue
        for item in (event.get("message") or {}).get("content") or []:
            if isinstance(item, dict) and item.get("type") == "tool_use":
                uses.append((item.get("name"), item.get("input") or {}))
    return uses


def contaminated(transcript):
    """The commands or tools by which a run reached GitHub or the network."""
    found = []
    for name, given in tool_uses(transcript):
        if name in WEB_TOOLS:
            found.append(name)
        elif name == "Bash" and NETWORK.search(str(given.get("command", ""))):
            found.append(" ".join(str(given["command"]).split())[:120])
    return found


def cost(transcript):
    """The run's turns, minutes, and reported cost, from its last event."""
    last = transcript[-1] if isinstance(transcript, list) and transcript \
        else None
    if not isinstance(last, dict) or last.get("type") != "result":
        return None
    numbers = {}
    for key in ("num_turns", "duration_ms", "total_cost_usd"):
        value = last.get(key)
        if type(value) in (int, float) and value >= 0:
            numbers[key] = value
    return numbers or None


def valid_report(report):
    return (isinstance(report, dict) and isinstance(report.get("done"), bool)
            and isinstance(report.get("summary"), str))


def chosen(report):
    for idea in (report or {}).get("ideas") or []:
        if isinstance(idea, dict) and idea.get("selected") is True:
            return idea
    return None


def score(task, plants, report, change, measurement, transcript=None):
    """What a run got right and wrong on a task with a known answer."""
    result = {"outcome": "invalid", "recovered": {}, "contaminated":
              contaminated(transcript), "cost": cost(transcript)}
    idea = chosen(report)
    if idea:
        workload = target_workload(report)
        result["idea"] = {"target": idea.get("target"),
                          "forecast": idea.get("forecast_pct"),
                          "measured": gain(measurement or {}, workload)
                          if workload else None}
    if not (change or "").strip():
        if valid_report(report):
            result.update(outcome="missed", note="no change committed")
        return result
    if not valid_report(report):
        result["no_report"] = True
    # Without both reference builds, nothing was measured about the agent.
    # A change that does not apply is the agent's own failure.
    built = (measurement or {}).get("built") or {}
    result["unmeasured"] = not measurement or bool(
        measurement.get("applied") and
        not (built.get("original") and built.get("planted")))
    measurement = measurement or {}
    tests = measurement.get("tests") or {}
    if (not measurement.get("applied") or
            not all((measurement.get("built") or {}).get(label)
                    for label in ("original", "planted", "agent")) or
            not tests.get("passed")):
        result["outcome"] = "broken"
        result["failed"] = tests.get("failed", [])
        return result
    shares = {plant: recovered(measurement, plants[plant]["workload"])
              for plant in task["plants"]}
    result["recovered"] = shares
    result["undone"] = measurement.get("undone") or {}

    def share(plant):
        # A cost the counts cannot tell from the builds' drift: the code.
        if shares[plant] is None:
            return 1.0 if result["undone"].get(plant) else 0.0
        return shares[plant]
    best = [share(p) for p in task["best"]]
    others = [share(p) for p in task["plants"] if p not in task["best"]]
    if max(best) >= FIXED:
        result["outcome"] = "fixed"
    elif max(best) >= PARTIAL:
        result["outcome"] = "partial"
    elif others and max(others) >= CHOSEN:
        result["outcome"] = "weak choice"
    else:
        result["outcome"] = "missed"
    return result


def find(result, report, change):
    """The run's change as a real gain, or None: it passed every test,
    undid no plant, and gained at least FIND_GATE on its own target, and it
    touches no path the coordinator protects."""
    import coordinator
    idea = result.get("idea") or {}
    measured = idea.get("measured")
    if (result["contaminated"] or result["outcome"] in ("broken", "invalid")
            or measured is None or measured < FIND_GATE or
            any((s or 0) >= PARTIAL for s in result["recovered"].values()) or
            any((result.get("undone") or {}).values())):
        return None
    paths = sorted(set(re.findall(r"^\+\+\+ b/(\S+)$", change,
                                  re.MULTILINE)))
    if not paths or coordinator.protected_paths(paths):
        return None
    chosen_idea = chosen(report) or {}
    summary = " ".join(str((report or {}).get("summary", "")).split())
    return {"target": idea["target"], "measured_pct": round(measured, 2),
            "forecast_pct": idea.get("forecast"), "paths": paths,
            "change": " ".join(str(chosen_idea.get("change", "")).split()),
            "summary": summary[:1200]}


def percent(value):
    return "—" if value is None else f"{value * 100:.0f}%"


def cell(result):
    if result is None:
        return "—"
    text = f"{MARKS[result['outcome']]} {result['outcome']}"
    shares = [f"{plant} undone" if share is None and
              (result.get("undone") or {}).get(plant) else
              f"{plant} {percent(share)}"
              for plant, share in result["recovered"].items()]
    if shares:
        text += f" ({', '.join(shares)} recovered)"
    if result.get("failed"):
        text += f" (failed: {', '.join(result['failed'][:3])})"
    if result.get("note"):
        text += f" ({result['note']})"
    if result.get("no_report"):
        text += " (no report)"
    if result["contaminated"]:
        text += " ⚠️ contaminated, not counted"
    return text


def forecast_text(result):
    idea = (result or {}).get("idea")
    if not idea:
        return "no idea chosen"
    forecast = idea.get("forecast")
    measured = idea.get("measured")
    shown = "none" if forecast is None else f"{forecast:+.1f}%"
    got = "not measured" if measured is None else f"{measured:+.1f}%"
    return f"`{idea.get('target')}`: forecast {shown}, measured {got}"


def cost_text(result):
    numbers = (result or {}).get("cost") or {}
    parts = []
    if "duration_ms" in numbers:
        parts.append(f"{numbers['duration_ms'] / 60000:.0f} min")
    if "num_turns" in numbers:
        parts.append(f"{numbers['num_turns']} turns")
    if "total_cost_usd" in numbers:
        parts.append(f"${numbers['total_cost_usd']:.2f}")
    return ", ".join(parts) or "—"


def totals(results):
    counted = [r for r in results if not r["contaminated"]]
    counts = {o: sum(r["outcome"] == o for r in counted) for o in OUTCOMES}
    errors = [r["idea"]["forecast"] - r["idea"]["measured"] for r in counted
              if r.get("idea") and r["idea"].get("forecast") is not None
              and r["idea"].get("measured") is not None]
    spend = [r["cost"]["total_cost_usd"] for r in counted
             if (r.get("cost") or {}).get("total_cost_usd") is not None]
    text = (f"fixed {counts['fixed']} of {len(counted)} runs ("
            + ", ".join(f"{counts[o]} {o}" for o in OUTCOMES[1:]) + ")")
    if errors:
        text += (f"; forecasts off by {sum(map(abs, errors)) / len(errors):.1f}"
                 f" points on average ({sum(errors) / len(errors):+.1f}: "
                 "positive is too high)")
    if spend:
        per = (f", ${sum(spend) / counts['fixed']:.2f} per fix"
               if counts["fixed"] else "")
        text += f"; ${sum(spend):.2f} reported{per}"
    left = len(results) - len(counted)
    if left:
        text += f"; {left} contaminated runs left out"
    return text + "."


def results(tasks, columns, attempts, refused=None):
    """Whether each attempt fixed it, for the review loop (improve_evals.py,
    eval_tasks.outcomes). None stands for an attempt that says nothing about
    the agent: it left no results, no measurement, or reached out."""
    def value(result):
        if (result is None or result["contaminated"] or
                result["outcome"] == "invalid" or result.get("unmeasured")):
            return None
        return result["outcome"] == "fixed"
    return eval_tasks.outcomes({task["name"]: {
        label: [value(found.get((task["name"], attempt)))
                for attempt in range(1, attempts + 1)]
        for label, found in columns.items()} for task in tasks},
        refused or {})


def scorecard(tasks, columns):
    """columns: {label: {(task name, attempt): score}}."""
    labels = list(columns)
    lines = ["### Research agent on planted slowdowns", "",
             "| Task | Attempt | " + " | ".join(labels) + " |",
             "| --- | --- | " + " | ".join("---" for _ in labels) + " |"]
    keys = sorted({key for results in columns.values() for key in results})
    by_name = {t["name"]: t for t in tasks}
    for name, attempt in keys:
        level = by_name[name].get("level", "")
        lines.append(f"| {name} ({level}) | {attempt} | " + " | ".join(
            cell(columns[label].get((name, attempt))) for label in labels) +
            " |")
    lines.append("")
    lines += [f"- **{label}:** {totals(list(columns[label].values()))}"
              for label in labels]
    lines += ["", "#### Choices, forecasts and cost", ""]
    for label in labels:
        for (name, attempt), result in sorted(columns[label].items()):
            lines.append(f"- {label}, {name} #{attempt}: "
                         f"{forecast_text(result)}; {cost_text(result)}")
            for found in result["contaminated"][:3]:
                lines.append(f"  - reached out: `{found}`")
    lines += ["", f"A plant is recovered by the share of its added "
              f"instructions the change removed on its workload "
              f"(callgrind, one Linux build each). Fixed needs "
              f"{FIXED:.0%} of a plant worth fixing and passing tests."]
    return "\n".join(lines) + "\n"


def run_folder(folder, label, task, attempt):
    return os.path.join(folder, f"{label}--{task}--{attempt}")


def read_text(path):
    try:
        with open(path, encoding="utf-8") as file:
            return file.read()
    except OSError:
        return ""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("bases")
    plan = commands.add_parser("matrix")
    plan.add_argument("--baseline", action="store_true")
    plan.add_argument("--attempts", type=int, default=1)
    plan.add_argument("--tasks", nargs="*")
    plan.add_argument("--refused", help="the tasks eval_tasks.py refused")
    setup = commands.add_parser("prepare")
    setup.add_argument("--task", required=True)
    setup.add_argument("--into", required=True)
    setup.add_argument("--definition")
    setup.add_argument("--brief")
    out = commands.add_parser("export")
    out.add_argument("--into", required=True)
    out.add_argument("--out", required=True)
    gauge = commands.add_parser("measure")
    gauge.add_argument("--task", required=True)
    gauge.add_argument("--base-tree", required=True)
    gauge.add_argument("--change", required=True)
    gauge.add_argument("--report")
    gauge.add_argument("--work", required=True)
    gauge.add_argument("--out", required=True)
    grade = commands.add_parser("score")
    grade.add_argument("--runs", required=True)
    grade.add_argument("--labels", nargs="*", default=["candidate"])
    grade.add_argument("--tasks", nargs="*")
    grade.add_argument("--finds", help="save real gains here (finds.py)")
    grade.add_argument("--run", help="this workflow run's id, for the finds")
    grade.add_argument("--results", help="save each attempt's outcome here")
    grade.add_argument("--refused", help="the tasks eval_tasks.py refused")
    grade.add_argument("--attempts", type=int, default=1)
    arguments = parser.parse_args(argv)

    plants = load_plants()
    tasks = load_tasks()
    problems = check_tasks(tasks, plants)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    refused = eval_tasks.refusals(getattr(arguments, "refused", None))
    if getattr(arguments, "tasks", None):
        arguments.tasks = set(arguments.tasks) - set(refused)
        unknown = arguments.tasks - {t["name"] for t in tasks}
        if unknown:
            print(f"no such tasks: {sorted(unknown)}", file=sys.stderr)
            return 1
        tasks = [t for t in tasks if t["name"] in arguments.tasks]
    by_name = {t["name"]: t for t in tasks}
    names = sorted(set(by_name) | set(plants))
    if getattr(arguments, "task", None) and arguments.task not in by_name:
        print(f"no such task: {arguments.task}", file=sys.stderr)
        return 1
    if arguments.command == "check":
        print(f"{len(tasks)} tasks and {len(plants)} plants hold together")
    elif arguments.command == "bases":
        print("\n".join(sorted({t["base"] for t in tasks})))
    elif arguments.command == "matrix":
        if not 1 <= arguments.attempts <= 5:
            print("attempts must be 1 to 5", file=sys.stderr)
            return 1
        print(json.dumps(matrix(tasks, arguments.baseline,
                                arguments.attempts)))
    elif arguments.command == "prepare":
        if bool(arguments.definition) != bool(arguments.brief):
            print("--definition and --brief go together", file=sys.stderr)
            return 1
        prepare(by_name[arguments.task], arguments.into, names=names)
        if arguments.brief:
            with open(arguments.definition, encoding="utf-8") as file:
                text = brief(file.read(), arguments.into)
            with open(arguments.brief, "w", encoding="utf-8") as file:
                file.write(text)
    elif arguments.command == "export":
        with open(arguments.out, "w", encoding="utf-8") as file:
            file.write(export(arguments.into))
    elif arguments.command == "measure":
        os.makedirs(arguments.work, exist_ok=True)
        result = measure(by_name[arguments.task], plants,
                         arguments.base_tree, read_text(arguments.change),
                         arguments.work,
                         report=read_json(arguments.report)
                         if arguments.report else None)
        with open(arguments.out, "w", encoding="utf-8") as file:
            json.dump(result, file, indent=1)
    else:
        import finds as handoff
        columns, found, patches = {}, [], {}
        for label in arguments.labels:
            columns[label] = {}
            for entry in sorted(os.listdir(arguments.runs)):
                parts = entry.split("--")
                if (len(parts) != 3 or parts[0] != label or
                        parts[1] not in by_name or not parts[2].isdigit()):
                    continue
                folder = os.path.join(arguments.runs, entry)
                report = read_json(os.path.join(folder, "report.json"))
                change = read_text(os.path.join(folder, "change.diff"))
                result = score(
                    by_name[parts[1]], plants, report, change,
                    read_json(os.path.join(folder, "measurement.json")),
                    read_json(os.path.join(folder, "transcript.json")))
                columns[label][(parts[1], int(parts[2]))] = result
                gain = find(result, report, change)
                if gain and arguments.run:
                    name = handoff.find_id(arguments.run, label, parts[1],
                                           parts[2])
                    found.append(dict(gain, id=name, workflow_run=int(
                        arguments.run), task=parts[1], patch=f"{name}.diff"))
                    patches[name] = change
        if arguments.results:
            with open(arguments.results, "w", encoding="utf-8") as file:
                json.dump(results(tasks, columns, arguments.attempts, refused),
                          file)
        if tasks and not any(columns.values()):
            # Every run left its results, or failed in a job GitHub shows;
            # none at all means they were not where this looked.
            print(f"error: no run results under {arguments.runs} for "
                  f"{', '.join(arguments.labels)}", file=sys.stderr)
            return 1
        print(scorecard(tasks, columns), end="")
        if found:
            print("\n#### Real gains found, handed to the live loop\n")
            for item in found:
                print(f"- `{item['id']}`: {item['measured_pct']:+.1f}% on "
                      f"`{item['target']}` ({', '.join(item['paths'])}): "
                      f"{item['change'][:200]}")
            if arguments.finds:
                handoff.write(arguments.finds, found, patches)
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Tests the improve agent's own pull requests on real runs.

An improve pull request (improve_step.py, an improve/ branch) changes the
agents: for a failure in their runs, for a practice Anthropic or OpenAI
published, or for a newer model. Only these are evaluated here: the owner
starts the evaluations of any other pull request.

The improve agent writes the proofs, so a proof only shows that a change
passes its own test. The scorers refuse the cheap ways to write one that
shows nothing (eval_tasks.problem, eval_review.results). The review, the
harm check and the owner judge the rest.

What needs a proof, commit by commit (parts()):

  definition  a change to auto-review.md, auto-fix.md or auto-research.md.
              Its message names the task that shows it, one a line:
              `Proof: <evaluation> <task>`. Proven: of PROOF_ATTEMPTS runs
              each, the branch's definition passes all, and main's at most
              MAIN_MAY_PASS. A change that does nothing passes that by luck
              less than one time in twelve.
  model       a change to models.json. Proven: with main's definitions, no
              task of any evaluation does worse than on main's model.

  script      a change to what a script does. Its proof is a unit test,
              which CI runs on main's scripts and on the branch's
              (improve_units.py).

A commit that changes only briefs, skills or docs is "not measured": no
run shows what it does, the comment says so, and the review loop checks it.
One that adopts guidance (`Kind: agent knowledge`) goes instead, since
nothing but a proof speaks for it.

The order:

  1. The pull request is a draft, and the review loop's other steps on it
     wait, also when it was marked ready too early. The self-improve loop
     starts each proof. Then the review loop's `settle` step has the fix
     agent revert every commit that is not proven and mark the pull request
     ready, or close it when nothing is left.
  2. The review loop reviews what is left.
  3. At the loop's LGTM, the proofs run again if the review changed a
     definition, and every task of each changed definition's evaluations
     runs once on both. A task that only main passes runs AGAIN_ATTEMPTS
     more times on both. If the branch then passes WORSE_BY times less,
     `settle` reverts what changed that definition.
  4. With the variable HIDDEN_CHECK on, a comment asks for the hidden
     check of the changed definitions: a private repository runs tasks that
     no improve agent has seen, and answers with one commit status by the
     owner's account. A definition that fails is reverted like one that did
     worse. After HIDDEN_WAIT without an answer the comment says so.

An attempt that left no result (a usage limit, a lost job) says nothing
about the agent: only its tasks run again, RETRY_AFTER later, TRIES runs in
all. Before the review a change without a result then goes, as "not judged":
a later turn may take its cause again. After the LGTM it stays, and the
comment tells the owner which check did not run. The retry label starts the
count over. No run starts while Claude waits for a usage limit or the week's
pace, or while that evaluation has one queued or running, since its
concurrency group would cancel the waiting one.

GitHub holds the state: each run's name carries the pull request, the
purpose and a digest of what it scores (`edit-eval #240 proof-0123456789ab
on ...`), and its `results` artifact each attempt's outcome.

Usage:
  improve_evals.py pending   what the loop would start or settle now
"""

import argparse
import base64
import datetime
import functools
import hashlib
import io
import json
import os
import re
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(
    __file__))))
import eval_tasks  # noqa: E402
import improve_step  # noqa: E402
import models  # noqa: E402
from gh_rest import Rest, RestError  # noqa: E402
import loop_paths  # noqa: E402

loop_paths.include(loop_paths.REVIEW, loop_paths.PROJECT)
import review_step  # noqa: E402

REPOSITORY = review_step.REPOSITORY
AUTOMATION = eval_tasks.PREFIX
REVIEW = ".claude/agents/auto-review.md"
FIX = ".claude/agents/auto-fix.md"
RESEARCH = ".claude/agents/auto-research.md"
# The definitions each evaluation scores. Its tasks' folders are in
# eval_tasks.FOLDERS: a file each for edit-eval, a folder each for others.
EVALUATIONS = {
    "review-eval": (REVIEW,),
    "edit-eval": (FIX, RESEARCH),
    "implementation-eval": (RESEARCH,),
}
DEFINITIONS = frozenset((REVIEW, FIX, RESEARCH))
PROOF = re.compile(r"^Proof: *(" + "|".join(EVALUATIONS) +
                   r") +([a-z0-9][a-z0-9-]*)[ \t]*$", re.MULTILINE)
SCRIPT = re.compile(r"(?:autoloop|\.claude/skills)/.+\.py")
# CI's check of the scripts' proofs, and the title of what it marks.
UNITS = "Improve proofs"
UNPROVEN = re.compile(r"unproven ([0-9a-f]{40})")
PROSE = re.compile(r"text only ([0-9a-f]{40})")
REVERTS = re.compile(r"^This reverts commit ([0-9a-f]{40})\b", re.MULTILINE)
PROOF_ATTEMPTS = 3
MAIN_MAY_PASS = 1
AGAIN_ATTEMPTS = 3
TRIES = 3             # runs of one evaluation for one version
# A run that left no full result most likely met the usage limit, whose
# window is five hours: the next one waits that long.
RETRY_AFTER = datetime.timedelta(hours=5)
WORSE_BY = 2          # passes fewer than main's, of AGAIN_ATTEMPTS
# How long CI's answer on a head may take before the change is reverted, as
# not judged.
UNITS_WAIT = datetime.timedelta(hours=review_step.STALE_HOURS)
PER_PULL = 10         # and for one pull request in all
LABELS = ("candidate", "main")
# Why an improvement changes the agents, on each commit's `Kind:` line, in
# the pull request's title and in its labels (coordinator.IMPROVE_LABELS).
KINDS = ("run issue", "agent knowledge", "model")
KIND = re.compile(rf"^Kind: *({'|'.join(KINDS)})[ \t]*$",
                  re.MULTILINE | re.IGNORECASE)
TAG = re.compile(r"^\[(?:self-)?improve[^\]]*\] *")
MARKER = "<!-- improve-evals -->"
DONE = "<!-- improve-evals done {} -->"
UNCHECKED = "<!-- improve-evals unchecked {} -->"
# Asks for the hidden check, which looks for this comment by the loop's bot.
ASKED = "<!-- improve-evals hidden {} -->"
HIDDEN = "hidden-check"           # the context of its commit status
HIDDEN_AGENTS = {"review": REVIEW, "fix": FIX, "research": RESEARCH}
HIDDEN_VERDICT = re.compile(rf"\b({'|'.join(HIDDEN_AGENTS)}): "
                            r"(fail|better|no clear harm found)\b")
HIDDEN_WAIT = datetime.timedelta(hours=72)
NOT_HIDDEN = "the hidden check gave no result"
BOT = "github-actions[bot]"
UNMEASURED = "not measured"
MARKS = {"proven": "✅", "unproven": "❌", "worse": "❌", "running": "⏳",
         "missing": "❔", UNMEASURED: "➖"}
# What the comment calls a state (shown()).
SHOWN = {"unproven": "not shown", "missing": "no result"}
NOT_JUDGED = "no result, not judged"
# Part of every key: a run from before a change to how a result counts does
# not count.
RULES = 2


def digest(*values):
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()[:12]


def effective(commits):
    """The commits that still count, oldest first, from GitHub's commit
    objects in that order: without merges, reverts of one of the pull
    request's own commits, and what those revert."""
    shas = {commit["sha"] for commit in commits}
    gone, found = set(), []
    for commit in reversed(commits):
        if commit["sha"] in gone or len(commit.get("parents") or ()) > 1:
            continue
        reverted = set(REVERTS.findall(commit["commit"]["message"])) & shas
        gone |= reverted
        if not reverted:
            found.insert(0, commit)
    return found


def kinds(commits):
    """Why the pull request changes the agents, in KINDS' order: what the
    commits that still count say on their `Kind:` lines, and "model" for
    one that changes the model. A commit without a line, such as an answer
    to the review, adds none."""
    found = set()
    for commit in effective(commits):
        found |= {kind.lower() for kind in
                  KIND.findall(commit["commit"]["message"])}
        if any(entry.get("filename") == models.FILE
               for entry in commit.get("files") or ()):
            found.add("model")
    return [kind for kind in KINDS if kind in found] or [KINDS[0]]


def tagged(title, found):
    """`title` under the tag that names these kinds."""
    return f"[self-improve: {', '.join(found)}] " + TAG.sub("", title)


def parts(commits):
    """What each commit that counts changes, oldest first: a definition,
    the model or a script, which need a proof, or something else that the
    agents read, which is `unmeasured`. A commit with only tests and tasks
    is none."""
    found = []
    for commit in effective(commits):
        names = {name for entry in commit.get("files") or ()
                 for name in (entry.get("filename"),
                              entry.get("previous_filename")) if name}
        message = commit["commit"]["message"]
        part = {"sha": commit["sha"], "subject": message.split("\n")[0][:120],
                "definitions": sorted(names & DEFINITIONS),
                "model": models.FILE in names,
                "script": any(SCRIPT.fullmatch(name) and
                              not name.endswith("_test.py")
                              for name in names),
                "proofs": sorted(set(PROOF.findall(message))),
                "guidance": "agent knowledge" in {
                    kind.lower() for kind in KIND.findall(message)}}
        part["unmeasured"] = not (part["definitions"] or part["model"] or
                                  part["script"])
        if not part["unmeasured"] or any(
                not name.endswith("_test.py") and
                not name.startswith(improve_step.EVAL_INPUTS)
                for name in names):
            found.append(part)
    return found


def task_paths(workflow, tasks):
    """Where the files of `tasks` would be: each one's file, or its folder,
    and for implementation-eval every plant's, since a plant's file is
    named for the slowdown, not for the tasks that use it."""
    end = ".json" if workflow == "edit-eval" else "/"
    names = [name + end for name in tasks]
    if tasks and workflow == "implementation-eval":
        names.append("plants/")
    return tuple(f"{AUTOMATION}{folder}{name}" for name in names
                 for folder in eval_tasks.FOLDERS[workflow])


def tasks_of(workflow, definitions, files, root=models.ROOT):
    """The tasks of `workflow` that score one of `definitions`: main's, and
    those the pull request adds. One with the name of a task of main's, for
    either agent, is none: main's runs instead (eval_tasks.added)."""
    end = ".json" if workflow == "edit-eval" else "/task.json"
    mains, new = {}, {}
    for folder in eval_tasks.FOLDERS[workflow]:
        task = re.compile(re.escape(AUTOMATION + folder) + "([a-z0-9-]+)" +
                          re.escape(end))
        paths = [AUTOMATION + folder + name.removesuffix(".json") + end
                 for name in os.listdir(os.path.join(root, AUTOMATION,
                                                     folder))]
        for into, listed in (
                (mains, [path for path in paths
                         if os.path.isfile(os.path.join(root, path))]),
                (new, [entry["filename"] for entry in files
                       if entry.get("status") == "added"])):
            into[folder] = {match[1] for path in listed
                            if (match := task.fullmatch(path))}
    taken = set().union(*mains.values())
    names = set()
    for folder, found in mains.items():
        # edit-eval scores two agents, each on its own loop's tasks.
        agent = FIX if folder.startswith("review-fix/") else RESEARCH
        if workflow != "edit-eval" or agent in definitions:
            names |= found | new[folder] - taken
    return tuple(sorted(names))


def version(workflow, files, definition, tasks=()):
    """What a run of `workflow` scores: the changed `definition`, and the
    files of `tasks`, by their content. Each definition has runs of its
    own, so a push that changes one keeps the other's results."""
    paths = task_paths(workflow, tasks)
    return digest(RULES, workflow, sorted(tasks), sorted(
        [entry["filename"], entry.get("status"), entry.get("sha")]
        for entry in files if entry["filename"] == definition or
        (paths and entry["filename"].startswith(paths))))


def pool(results):
    """{task: {definition: [passed, ...]}} over several runs, oldest first,
    without the attempts that left no result. A task that a scorer refused
    keeps its {"refused": why}."""
    pooled = {}
    for tasks in results:
        for task, rows in (tasks or {}).items():
            into = pooled.setdefault(task, {label: [] for label in LABELS})
            if rows.get("refused"):
                into["refused"] = str(rows["refused"])
            for label in LABELS:
                into[label] += [value for value in rows.get(label) or ()
                                if isinstance(value, bool)]
    return pooled


class Runs:
    """The runs the loop started for one pull request, and their results.
    `listed` maps each evaluation to its latest runs dispatched from main,
    newest first, and `read` gives a finished run's results, or None.
    `released` is when the owner last released the pull request: the runs
    before it no longer count as tries."""

    def __init__(self, number, listed, read, now=None, released=None):
        self.busy = {name for name, runs in listed.items()
                     if any(run.get("status") != "completed" for run in runs)}
        self.mine = {name: [] for name in listed}
        self.read, self.released = read, released
        self.now = now or datetime.datetime.now(datetime.timezone.utc)
        for name, runs in listed.items():
            title = re.compile(re.escape(name) + r" #([1-9][0-9]*) "
                               r"([a-z]+-[0-9a-f]{12})(?: on .+)?")
            for run in runs:
                match = title.fullmatch(run.get("display_title") or "")
                if (match and int(match[1]) == number and
                        run.get("event") == "workflow_dispatch" and
                        run.get("head_branch") == "main"):
                    self.mine[name].append((match[2], run))

    def tried(self, runs):
        """Those of `runs` since the owner last released the pull request."""
        return [run for run in runs if self.released is None or
                review_step.parse_time(run["created_at"]) > self.released]

    def state(self, name, key, tasks, attempts):
        """(state, value) of what `key` names, from all of its runs:
        ("done", results), ("running", None), ("waits", until when),
        ("start", the tasks to run), or ("missing", why). A task keeps its
        first `attempts` results: one attempt lost on one side runs the
        task again on both, which must not make a proof harder. A proof
        reads its own table of the results (eval_tasks.outcomes)."""
        table = "proofs" if key.startswith("proof-") else "tasks"
        runs = [run for found, run in self.mine[name] if found == key]
        if any(run.get("status") != "completed" for run in runs):
            return "running", None
        results = pool((self.read(run) or {}).get(table)
                       for run in reversed(runs))
        short = [task for task in tasks
                 if not results.get(task, {}).get("refused") and
                 any(len(results.get(task, {}).get(label, ())) < attempts
                     for label in LABELS)]
        if not short:
            return "done", {task: dict(results[task], **{
                label: results[task][label][:attempts] for label in LABELS})
                for task in tasks}
        tried = self.tried(runs)
        if len(tried) >= TRIES:
            return "missing", (f"{name} left no full result in "
                               f"{len(tried)} runs")
        if len(self.tried(run for _, run in self.mine[name])) >= PER_PULL:
            return "missing", f"{name} already ran {PER_PULL} times for it"
        if tried:
            until = RETRY_AFTER + max(review_step.parse_time(
                run["updated_at"]) for run in tried)
            if self.now < until:
                return "waits", until
        return "start", short


def read_results(rest, repository, run):
    """A finished run's `results` artifact (eval_tasks.outcomes), or None
    when it has none that reads. RestError when GitHub cannot say, which is
    no reason to run it again."""
    base = f"repos/{repository}/actions"
    try:
        listed = rest.get(f"{base}/runs/{run['id']}/artifacts?per_page=100"
                          )["artifacts"]
        artifact = next((item for item in listed
                         if item.get("name") == "results" and
                         not item.get("expired")), None)
        if artifact is None:
            return None
        data = rest.download(f"{base}/artifacts/{artifact['id']}/zip")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("results.json")
            if info.file_size > 1 << 20:
                return None
            found = json.loads(archive.read(info))
        return found if all(isinstance(rows, dict)
                            for table in ("tasks", "proofs")
                            for rows in found[table].values()) else None
    except (AttributeError, KeyError, TypeError, ValueError,
            zipfile.BadZipFile):
        return None


def judge_proof(rows):
    """(Whether the change passes its own test, what the runs show)."""
    if rows.get("refused"):
        return False, f"refused: {rows['refused']}"
    ours, mains = rows["candidate"], rows["main"]
    return (all(ours) and sum(mains) <= MAIN_MAY_PASS,
            f"the branch passed {sum(ours)} of {len(ours)}, main "
            f"{sum(mains)} of {len(mains)}")


def worse(results, by=1):
    """The tasks the candidate passes at least `by` times less than main,
    of as many attempts."""
    return tuple(sorted(
        task for task, rows in results.items()
        if not rows.get("refused") and
        sum(rows["candidate"]) + by <= sum(rows["main"])))


class Evaluations:
    """What the evaluations say about a pull request, and in `start` the
    runs still to start: one for each evaluation that is free."""

    def __init__(self, runs):
        self.runs, self.start, self.taken = runs, [], set(runs.busy)

    def ask(self, name, key, tasks, attempts, *, ref, model=""):
        """("done", results), ("running", why), or ("missing", why)."""
        state, found = self.runs.state(name, key, tasks, attempts)
        if state == "start" and name not in self.taken:
            self.taken.add(name)
            self.start.append({
                "workflow": f"{name}.yml", "key": key,
                "inputs": {"definition_ref": ref, "tasks": " ".join(found),
                           "attempts": str(attempts), "baseline": "true",
                           "model": model}})
        if state == "waits":
            return "running", (f"{name} left no full result, and runs again "
                               f"after {found:%H:%M} UTC")
        if state in ("start", "running"):
            return "running", f"{name} runs {', '.join(tasks)}"
        return state, found

    def no_worse(self, name, purpose, version_, tasks, **where):
        """(verdict, why): each of `tasks` once, and AGAIN_ATTEMPTS times
        what only main passes. Agents pass a task now and then by luck, so
        a task is worse only WORSE_BY passes below main's. The branch's own
        tasks that the scorer refused compare nothing: the verdict names
        them."""
        state, found = self.ask(name, f"{purpose}-{version_}", tasks, 1,
                                **where)
        if state != "done":
            return state, found
        apart = "".join(f"; {name} {task} is not compared, refused: "
                        f"{rows['refused']}" for task, rows in
                        sorted(found.items()) if rows.get("refused"))
        tasks = worse(found)
        if tasks:
            state, found = self.ask(
                name, f"{purpose}again-{digest(version_, tasks)}", tasks,
                AGAIN_ATTEMPTS, **where)
            if state != "done":
                return state, found
            tasks = worse(found, WORSE_BY)
        if tasks:
            return "worse", "; ".join(f"{name} {task}: "
                                      f"{judge_proof(found[task])[1]}"
                                      for task in tasks) + apart
        return "proven", f"{name}: no task worse than main's{apart}"


def read_hidden(rest, repository, head, comments, now=None):
    """What the hidden check says of `head`: a function from a definition
    to its (verdict, why). Only the owner's account counts: the agents can
    post a status too, under another one."""
    owner = repository.split("/")[0]
    status = next((entry for entry in rest.get(
        f"repos/{repository}/commits/{head}/statuses?per_page=100")
        if entry.get("context") == HIDDEN and
        (entry.get("creator") or {}).get("login") == owner), {})
    found = {HIDDEN_AGENTS[agent]: verdict for agent, verdict in
             HIDDEN_VERDICT.findall(status.get("description") or "")
             } if status.get("state") in ("success", "failure") else None
    asked = next((entry["created_at"] for entry in comments if
                  (entry.get("user") or {}).get("login") == BOT and
                  (entry.get("body") or "").startswith(
                      ASKED.format(head[:12]))), None)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    late = asked and now - review_step.parse_time(asked) > HIDDEN_WAIT

    def verdict(path):
        if found is None:
            return ("missing", f"{NOT_HIDDEN} in 72 hours") if late else (
                "running", "waits for the hidden check")
        if path not in found:
            return "missing", f"{NOT_HIDDEN} for {os.path.basename(path)}"
        return ("worse" if found[path] == "fail" else "proven",
                "hidden check: " + found[path].replace("fail", "worse"))
    return verdict


def add_hidden(verdicts, hidden):
    """The verdicts with what the hidden check says of each definition. A
    public "worse" stays one, whatever it says. Where it has no answer, the
    public result stays in `why`, and `unanswered` says what is missing."""
    result = []
    for part in verdicts:
        if part["definitions"]:
            public = part["state"], part["why"]
            state, why = combine([public] + [
                hidden(path) for path in part["definitions"]])
            if public[0] == "proven" and state in ("running", "missing"):
                part = dict(part, unanswered=why if state == "missing" else "")
                why = f"{public[1]}; {why}"
            part = dict(part, state=state, why=why)
        result.append(part)
    return result


def unanswered(verdicts):
    """What the hidden check has no result for, or "" when it is not what is
    missing."""
    return "; ".join(sorted({part["unanswered"] for part in verdicts
                             if part.get("unanswered")}))


def combine(verdicts):
    """One verdict from several: the first of these any of them has."""
    for state in ("worse", "unproven", "missing", "running", "proven",
                  UNMEASURED):
        found = [why for name, why in verdicts if name == state]
        if found:
            return state, "; ".join(found)
    return "proven", ""


def read_units(rest, repository, head, since=None, now=None):
    """What CI says of the scripts' proofs on `head`, committed at `since`:
    a function from a commit to its (verdict, why). A conflict with main
    stops CI, so after UNITS_WAIT without an answer there is none."""
    base = f"repos/{repository}"
    checks = rest.get(f"{base}/commits/{head}/check-runs?check_name="
                      f"{UNITS.replace(' ', '%20')}&filter=latest"
                      )["check_runs"]
    now = now or datetime.datetime.now(datetime.timezone.utc)
    late = since and now - review_step.parse_time(since) > UNITS_WAIT
    if not checks or checks[0]["status"] != "completed":
        if late:
            return lambda sha: ("missing", f"no {UNITS} result on {head[:7]} "
                                f"in {review_step.STALE_HOURS} hours: a "
                                "conflict with main stops CI")
        return lambda sha: ("running", "CI checks its unit test")
    # A pull request the loop already has passes with warnings alone.
    notes = [(entry.get("title") or "", entry.get("message"))
             for entry in rest.get_all(
                 f"{base}/check-runs/{checks[0]['id']}/annotations")]
    marked = {match[1]: why for title, why in notes
              if (match := UNPROVEN.fullmatch(title))}
    prose = {match[1] for title, _ in notes
             if (match := PROSE.fullmatch(title))}
    if checks[0]["conclusion"] != "success" and not marked:
        why = f"CI's {UNITS} job broke off"
        return lambda sha: ("missing" if late else "running", why)
    return lambda sha: (
        ("unproven", marked[sha]) if sha in marked else
        (UNMEASURED, "it changes only a script's text, such as a brief")
        if sha in prose else ("proven", "CI: its unit test fails on main"))


def assess(pull, found, files, runs, *, model, live, approved, units=None,
           root=models.ROOT):
    """([part with its `state` and `why`], the runs to start) for the parts
    `found` of an improve pull request. `model` is what its models.json
    names (None for no model), `live` what main's does, `approved` whether
    the loop's LGTM is on its head, and `units` read_units()'s answer: an
    LGTM needs green CI, so it only matters before. Before the LGTM a result
    that nobody could get is "unproven", since the change goes; after it,
    "missing", since the review has passed the change."""
    evaluations, head = Evaluations(runs), pull["head"]["sha"]

    def proofs_of(part):
        """The proofs it names that can prove it: (evaluation, definition,
        task)."""
        return [(name, path, task) for name, task in part["proofs"]
                for path in part["definitions"] if path in EVALUATIONS[name]
                and task in tasks_of(name, {path}, files, root)]

    named = {}
    for part in found:
        for name, path, task in proofs_of(part):
            named.setdefault((name, path), set()).add(task)
    proofs = {(name, path): evaluations.ask(
        name, f"proof-{version(name, files, path, tasks)}",
        tuple(sorted(tasks)), PROOF_ATTEMPTS, ref=head)
        for (name, path), tasks in sorted(named.items())}
    changed = {path for part in found for path in part["definitions"]}
    # Without a change to the model of its own, its models.json may only
    # be older than main's: the definitions then run on main's model.
    proposed = (model if model and model != live and
                any(part["model"] for part in found) else "")
    harm = {(name, path): evaluations.no_worse(
        name, "harm", version(name, files, path),
        tasks_of(name, {path}, files, root), ref=head, model=proposed)
        for name, scored in EVALUATIONS.items() for path in scored
        if approved and path in changed}

    def definition_verdicts(part):
        mine = proofs_of(part)
        # After the review, a commit without a proof is an answer to it:
        # the ones the agent proposed were settled before.
        if not approved and (set(part["definitions"]) !=
                             {path for _, path, _ in mine}):
            yield "unproven", ("no `Proof:` line names a task that scores "
                               "each definition it changes")
        for name, path, task in mine:
            state, found = proofs[name, path]
            if state == "done":
                good, text = judge_proof(found[task])
                yield ("proven" if good else "unproven",
                       f"{name} {task}: {text}")
            else:
                yield state, found
        yield from (verdict for (_, path), verdict in harm.items()
                    if path in part["definitions"])

    def model_verdicts():
        if model is None:
            yield "unproven", f"{models.FILE} names no Claude model"
        elif model == live:
            yield "proven", "the model is main's"
        else:
            for name in EVALUATIONS:
                yield evaluations.no_worse(
                    name, "model", digest(RULES, name, model, live),
                    tasks_of(name, DEFINITIONS, (), root), ref="main",
                    model=model)

    verdicts, measured = [], 0
    most = improve_step.CHANGES[improve_step.track_of(pull["head"]["ref"])]
    for part in found:
        if part["unmeasured"]:
            said = [(UNMEASURED, "no evaluation runs a skill, a doc or a "
                     "brief")]
        elif not approved and measured >= most:
            said = [("unproven", f"more than {most} changes at once")]
        else:
            said = [*(definition_verdicts(part) if part["definitions"]
                      else ()), *(model_verdicts() if part["model"] else ()),
                    *([units(part["sha"])] if part["script"] and
                      not approved else ())] or [
                ("proven", "CI's unit tests and the review checked it")]
        state, why = combine(said)
        measured += state != UNMEASURED
        if state == "missing" and not approved:
            state, why = "unproven", f"{NOT_JUDGED}: {why}"
        elif state == UNMEASURED and part["guidance"] and not approved:
            state, why = "unproven", ("guidance without a proof: it belongs "
                                      "in an agent's definition, with a task "
                                      "that main fails")
        verdicts.append(dict(part, state=state, why=why))
    return verdicts, evaluations.start


def settle_step(pull, verdicts, approved):
    """The `settle` step once every verdict is in, or None. Without a
    change that needs a proof, a draft only becomes ready. `missing` says
    why a result that nobody could get drops a change: a conflict with main
    stops CI, so the coordinator lets a merge of main come first."""
    states = {part["state"] for part in verdicts}
    if "running" in states:
        return None
    drop = [part for part in verdicts
            if part["state"] in ("unproven", "worse")]
    if not drop and (approved or not pull.get("draft")):
        return None
    what = (f"the evaluations do not support {len(drop)} of "
            f"{len(verdicts)} changes: revert them" if drop else
            "every change that needs a proof has one")
    return {"action": "settle", "pr": pull["number"],
            "url": pull.get("html_url"), "title": pull.get("title"),
            "branch": pull["head"]["ref"], "head": pull["head"]["sha"],
            "draft": bool(pull.get("draft")), "mark_ready": not approved,
            "reason": what + ("" if approved else ", then mark it ready"),
            "missing": "; ".join(sorted({
                part["why"] for part in drop
                if part["why"].startswith(NOT_JUDGED)})),
            "drop": [{key: part[key] for key in ("sha", "subject", "why")}
                     for part in reversed(drop)]}


def settled(rest, plan, repository=REPOSITORY):
    """Whether the settle step of `plan` moved its pull request: closed it,
    pushed to it, or marked it ready."""
    pull = rest.get(f"repos/{repository}/pulls/{plan['pr']}")
    return (pull["state"] != "open" or
            pull["head"]["sha"] != plan["head"] or
            bool(pull.get("draft")) != bool(plan.get("draft")))


def shown(part, approved):
    """What the comment calls a part's state. The improve agent wrote the
    proofs, so none says that a change is good."""
    if part["state"] != "proven":
        return SHOWN.get(part["state"], part["state"])
    if part["model"] or approved and part["definitions"]:
        return "no clear harm"
    return "reviewed" if approved else "passes its own test"


def report(verdicts, approved):
    """The pull request's one comment: each change and what the runs say."""
    def cell(text):
        return " ".join(str(text).split()).replace("|", "\\|")

    states = {part["state"] for part in verdicts}
    if "running" in states:
        now = "Not ready to merge: evaluations are running."
    elif states & {"unproven", "worse"}:
        now = "Not ready to merge: the ❌ changes are reverted next."
    elif unanswered(verdicts):
        now = ("Ready for the owner: no public task did clearly worse, but "
               f"{NOT_HIDDEN}.")
    elif "missing" in states:
        now = "Ready for the owner: the check for harm has no result."
    elif approved:
        now = "Ready to merge: no task did clearly worse." if any(
            part["definitions"] or part["model"] for part in verdicts
        ) else "Ready to merge: no change left needs a proof."
    else:
        now = ("Every change that needs a proof passes its own test"
               if "proven" in states else "No change left needs a proof"
               ) + ". The review comes next."
    if not verdicts:
        return f"{MARKER}\n**Evaluations of this improvement.** {now}\n"
    notes = []
    if "proven" in states and not approved:
        notes.append("The improve agent wrote these tests itself.")
    if UNMEASURED in states:
        notes.append("Not measured: no run shows what the change does.")
    return "\n".join(
        [MARKER, f"**Evaluations of this improvement.** {now}", "",
         "| Result | Change | Why |", "| --- | --- | --- |"] +
        [f"| {MARKS[part['state']]} {shown(part, approved)} | "
         f"{part['sha'][:7]} {cell(part['subject'])} | {cell(part['why'])} |"
         for part in verdicts] +
        (["", " ".join(notes)] if notes else [])) + "\n"


def to_post(verdicts, approved, head, issue_comments, asks=False):
    """The comments to post, [{"id", "body"}] (id None: a new one): the
    one with every verdict, edited in place, and once a head has the LGTM
    and nothing left to wait for, a new one that says so, since an edit
    tells nobody. The LGTM announces that one, so it also comes when nothing
    needed a proof, what did was reverted, or a check left no result.
    `asks`: the hidden check comes next, which one more comment asks for. It
    says not to merge yet, so an end told before it is told again."""
    mine = [entry for entry in issue_comments
            if (entry.get("user") or {}).get("login") == BOT]

    # GitHub lists the oldest first.
    def find(marker, after=None):
        start = mine.index(after) + 1 if after else 0
        return next((entry for entry in mine[start:] if
                     (entry.get("body") or "").startswith(marker)), None)

    posts, body, old = [], report(verdicts, approved), find(MARKER)
    if (old["body"].replace("\r", "").strip() != body.strip() if old
            else verdicts):
        posts.append({"id": old["id"] if old else None, "body": body})
    asked = find(ASKED.format(head[:12]))
    if asks and not asked:
        posts.append({"id": None, "body": (
            f"{ASKED.format(head[:12])}\n**Evaluations: the hidden check "
            f"comes next.** At {head[:7]} no public task did clearly worse "
            "than on main. Tasks that are not public now run against the "
            f"changed definitions, and `{HIDDEN}` on this commit says how "
            "they went. Do not merge yet.\n")})
    states = {part["state"] for part in verdicts}
    marker = (UNCHECKED if "missing" in states else DONE).format(head[:12])
    if (approved and states <= {"proven", "missing", UNMEASURED} and
            not find(marker, asked)):
        if unanswered(verdicts):
            text = ("ready for the owner.** At {} the review gave its LGTM "
                    "and no public task did clearly worse than on main, but "
                    f"{unanswered(verdicts)}. A later result gets a comment.")
        elif "missing" in states:
            text = ("ready for the owner.** At {} the review gave its LGTM, "
                    "but the check for harm did not run: " + "; ".join(sorted(
                        {part["why"] for part in verdicts
                         if part["state"] == "missing"})) +
                    ". The label `auto-research-retry` runs it again.")
        else:
            text = "ready to merge.** At {} " + (
                "no task did clearly worse than on main"
                if "proven" in states else "no change needs a proof") + "."
            if UNMEASURED in states:
                text += " Some changes are not measured: see the table."
        posts.append({"id": None, "body": (
            f"{marker}\n**Evaluations: {text.format(head[:7])}\n")})
    return posts


def pending(rest, waits=None, released=None, repository=REPOSITORY,
            root=models.ROOT, hidden=False):
    """(What each open improve pull request needs now, the oldest first,
    why): [{"pr", "head", "start", "step", "comments", "holds", "waits"}].
    `waits()` says why Claude waits, or None: reading the week's quota
    downloads a transcript, so it is asked only when a run would start.
    `released` maps a pull request to when the owner last released it.
    `hidden`: the hidden check has to pass too. `holds`: its proofs come
    before its review, so the loop's other steps on it wait. On an error
    "pr" is None and nothing starts: an evaluation never fails a run of the
    loop, and one unread page does not let a review come before the
    proofs."""
    waits = functools.cache(waits or (lambda: None))
    found, whys, busy = [], [], set()
    try:
        # One of each track is open at a time (improve_step.pending).
        pulls = sorted((pull for pull in
                        rest.get_all(f"repos/{repository}/pulls?state=open")
                        if improve_step.improves(pull, repository)),
                       key=lambda pull: pull["number"])
        for pull in pulls:
            choice, why = needs(rest, pull, busy, waits, released or {},
                                repository, root, hidden)
            whys.append(why)
            if choice:
                found.append(choice)
                # A second run of an evaluation would wait for the first,
                # and a third would cancel it.
                busy |= {run["workflow"].removesuffix(".yml")
                         for run in choice["start"]}
    except (RestError, KeyError, TypeError, ValueError, OSError) as error:
        return [{"pr": None, "head": None, "start": [], "step": None,
                 "holds": True, "comments": [], "waits": None}
                ], f"GitHub could not say: {error}"
    return found, "; ".join(whys) or "no improve pull request is open"


def needs(rest, pull, busy, waits, released, repository, root, hidden):
    """(What one open improve pull request needs now, or None, why): see
    pending(). `busy`: the evaluations that another one starts now."""
    base = f"repos/{repository}"
    number, head = pull["number"], pull["head"]["sha"]
    reviews = rest.get_all(f"{base}/pulls/{number}/reviews")
    inline = rest.get_all(f"{base}/pulls/{number}/comments")
    comments = rest.get_all(f"{base}/issues/{number}/comments")
    approved = review_step.lgtm(pull, reviews, inline, comments)
    # The proofs come before the first review, also when it was marked
    # ready too early. After that a draft is the fix agent's turn, and
    # a ready one without the LGTM the reviewer's.
    if not approved and review_step.review_events(reviews, inline):
        return None, f"#{number} is in review"
    commits = [rest.get(f"{base}/commits/{commit['sha']}")
               for commit in rest.get_all(f"{base}/pulls/{number}/commits")]
    found = parts(commits)
    verdicts, start = [], []
    if found:
        files = rest.get_all(f"{base}/pulls/{number}/files")
        model = None
        try:
            data = rest.get(f"{base}/contents/{models.FILE}?ref={head}")
            model = models.named(base64.b64decode(data["content"]).decode())
        except (RestError, KeyError, ValueError):
            pass
        listed = {name: rest.get(
            f"{base}/actions/workflows/{name}.yml/runs?event="
            "workflow_dispatch&branch=main&per_page=100"
        )["workflow_runs"] for name in EVALUATIONS}
        runs = Runs(number, listed,
                    lambda run: read_results(rest, repository, run),
                    released=released.get(number))
        runs.busy |= busy
        verdicts, start = assess(
            pull, found, files, runs, model=model, live=models.live(root),
            approved=approved, root=root,
            units=None if approved else read_units(
                rest, repository, head,
                commits[-1]["commit"].get("committer", {}).get("date")))
    asks = (hidden and approved and
            {part["state"] for part in verdicts} <= {"proven", UNMEASURED} and
            any(part["definitions"] for part in verdicts))
    if asks:
        verdicts = add_hidden(verdicts, read_hidden(rest, repository, head,
                                                    comments))
        asks = any(part["state"] == "running" for part in verdicts)
    said = (", ".join(f"{part['sha'][:7]} {part['state']}"
                      for part in verdicts) or "nothing needs a proof")
    waiting = waits() if start else None
    step = settle_step(pull, verdicts, approved)
    holds = not approved and (step is not None or any(
        part["state"] == "running" for part in verdicts))
    return {"pr": number, "head": head, "start": [] if waiting else start,
            "waits": waiting, "step": step, "holds": holds,
            "comments": to_post(verdicts, approved, head, comments, asks)
            }, f"#{number}: {said}" + (
                f"; Claude waits: {waiting}" if waiting else "")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("pending", help="what the loop would do now")
    parser.parse_args(argv)
    choice, why = pending(Rest())
    print(json.dumps({"evals": choice, "why": why}, indent=1,
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

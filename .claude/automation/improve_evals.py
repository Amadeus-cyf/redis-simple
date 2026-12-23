#!/usr/bin/env python3
"""Proves the improve agent's own pull requests on real runs.

An improve pull request (improve_step.py, an improve/ branch) changes the
agents: for a failure in their runs, for a practice Anthropic or OpenAI
published, or for a newer model. Only these are evaluated here: the owner
starts the evaluations of any other pull request.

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

Briefs, skills and docs need no proof: the review loop checks them.

The order:

  1. The pull request is a draft, and the loop's other steps on it wait,
     also when it was marked ready too early. Each proof runs. Then the
     `settle` step has the fix agent revert every commit that is not proven
     and mark the pull request ready, or close it when nothing is left.
  2. The review loop reviews what is left.
  3. At the loop's LGTM, the proofs run again if the review changed a
     definition, and every task of each changed definition's evaluations
     runs once on both. A task that only main passes runs AGAIN_ATTEMPTS
     more times on both. If the branch then passes WORSE_BY times less,
     `settle` reverts what changed that definition.

An attempt that left no result (a usage limit, a lost job) says nothing
about the agent: only its tasks run again, RETRY_AFTER later, TRIES runs in
all. Then the coordinator tells the owner, whose retry label starts the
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
import hashlib
import io
import json
import os
import re
import sys
import zipfile

import eval_tasks
import improve_step
import models
from gh_rest import Rest, RestError
import loop_paths

loop_paths.include(loop_paths.REVIEW)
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
SCRIPT = re.compile(r"\.claude/(?:automation|skills)/.+\.py")
# CI's check of the scripts' proofs, and the title of what it marks.
UNITS = "Improve proofs"
UNPROVEN = re.compile(r"unproven ([0-9a-f]{40})")
REVERTS = re.compile(r"^This reverts commit ([0-9a-f]{40})\b", re.MULTILINE)
CHANGES = 3           # that need a proof, in one pull request
PROOF_ATTEMPTS = 3
MAIN_MAY_PASS = 1
AGAIN_ATTEMPTS = 3
TRIES = 3             # runs of one evaluation for one version
# A run that left no full result most likely met the usage limit, whose
# window is five hours: the next one waits that long.
RETRY_AFTER = datetime.timedelta(hours=5)
WORSE_BY = 2          # passes fewer than main's, of AGAIN_ATTEMPTS
# How long CI's answer on a head may take before the owner is told.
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
BOT = "github-actions[bot]"
MARKS = {"proven": "✅", "unproven": "❌", "worse": "❌", "running": "⏳",
         "owner": "❔"}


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
    """What needs a proof, oldest first: one part for each commit that
    changes a definition, the model or a script."""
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
                "proofs": sorted(set(PROOF.findall(message)))}
        if part["definitions"] or part["model"] or part["script"]:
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
    those the pull request adds."""
    names = set()
    for folder in eval_tasks.FOLDERS[workflow]:
        # edit-eval scores two agents, each on its own loop's tasks.
        agent = FIX if folder.startswith("review-fix/") else RESEARCH
        if workflow == "edit-eval" and agent not in definitions:
            continue
        end = ".json" if workflow == "edit-eval" else "/task.json"
        task = re.compile(re.escape(AUTOMATION + folder) + "([a-z0-9-]+)" +
                          re.escape(end))
        there = os.path.join(root, AUTOMATION, folder)
        paths = [AUTOMATION + folder + name.removesuffix(".json") + end
                 for name in os.listdir(there)]
        paths = [path for path in paths
                 if os.path.isfile(os.path.join(root, path))]
        paths += [entry["filename"] for entry in files
                  if entry.get("status") == "added"]
        names |= {match[1] for path in paths
                  if (match := task.fullmatch(path))}
    return tuple(sorted(names))


def version(workflow, files, definition, tasks=()):
    """What a run of `workflow` scores: the changed `definition`, and the
    files of `tasks`, by their content. Each definition has runs of its
    own, so a push that changes one keeps the other's results."""
    paths = task_paths(workflow, tasks)
    return digest(workflow, sorted(tasks), sorted(
        [entry["filename"], entry.get("status"), entry.get("sha")]
        for entry in files if entry["filename"] == definition or
        (paths and entry["filename"].startswith(paths))))


def pool(results):
    """{task: {definition: [passed, ...]}} over several runs, oldest first,
    without the attempts that left no result."""
    pooled = {}
    for tasks in results:
        for task, rows in (tasks or {}).items():
            into = pooled.setdefault(task, {label: [] for label in LABELS})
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
        ("start", the tasks to run), or ("owner", why). A task keeps its
        first `attempts` results: one attempt lost on one side runs the
        task again on both, which must not make a proof harder."""
        runs = [run for found, run in self.mine[name] if found == key]
        if any(run.get("status") != "completed" for run in runs):
            return "running", None
        results = pool(self.read(run) for run in reversed(runs))
        short = [task for task in tasks
                 if any(len(results.get(task, {}).get(label, ())) < attempts
                        for label in LABELS)]
        if not short:
            return "done", {task: {label: results[task][label][:attempts]
                                   for label in LABELS} for task in tasks}
        tried = self.tried(runs)
        if len(tried) >= TRIES:
            return "owner", (f"{name} left no full result in {len(tried)} "
                             "runs")
        if len(self.tried(run for _, run in self.mine[name])) >= PER_PULL:
            return "owner", f"{name} already ran {PER_PULL} times for it"
        if tried:
            until = RETRY_AFTER + max(review_step.parse_time(
                run["updated_at"]) for run in tried)
            if self.now < until:
                return "waits", until
        return "start", short


def read_results(rest, repository, run):
    """A finished run's `results` artifact, {task: {definition: [passed,
    or None, ...]}}, or None when it has none that reads. RestError when
    GitHub cannot say, which is no reason to run it again."""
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
            tasks = json.loads(archive.read(info))["tasks"]
        return tasks if all(isinstance(rows, dict)
                            for rows in tasks.values()) else None
    except (AttributeError, KeyError, TypeError, ValueError,
            zipfile.BadZipFile):
        return None


def judge_proof(rows):
    """(Whether the runs prove the change, what they show)."""
    ours, mains = rows["candidate"], rows["main"]
    return (all(ours) and sum(mains) <= MAIN_MAY_PASS,
            f"the branch passed {sum(ours)} of {len(ours)}, main "
            f"{sum(mains)} of {len(mains)}")


def worse(results, by=1):
    """The tasks the candidate passes at least `by` times less than main,
    of as many attempts."""
    return tuple(sorted(
        task for task, rows in results.items()
        if sum(rows["candidate"]) + by <= sum(rows["main"])))


class Evaluations:
    """What the evaluations say about a pull request, and in `start` the
    runs still to start: one for each evaluation that is free."""

    def __init__(self, runs):
        self.runs, self.start, self.taken = runs, [], set(runs.busy)

    def ask(self, name, key, tasks, attempts, *, ref, model=""):
        """("done", results), ("running", why), or ("owner", why)."""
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
        a task is worse only WORSE_BY passes below main's."""
        state, found = self.ask(name, f"{purpose}-{version_}", tasks, 1,
                                **where)
        if state != "done":
            return state, found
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
                                      for task in tasks)
        return "proven", f"{name}: no task worse than main's"


def combine(verdicts):
    """One verdict from several: the first of these any of them has."""
    for state in ("worse", "unproven", "owner", "running"):
        found = [why for name, why in verdicts if name == state]
        if found:
            return state, "; ".join(found)
    return "proven", "; ".join(why for _, why in verdicts)


def read_units(rest, repository, head, since=None, now=None):
    """What CI says of the scripts' proofs on `head`, committed at `since`:
    a function from a commit to its (verdict, why). A conflict with main
    stops CI, so after UNITS_WAIT without an answer the owner is told."""
    base = f"repos/{repository}"
    checks = rest.get(f"{base}/commits/{head}/check-runs?check_name="
                      f"{UNITS.replace(' ', '%20')}&filter=latest"
                      )["check_runs"]
    if not checks or checks[0]["status"] != "completed":
        now = now or datetime.datetime.now(datetime.timezone.utc)
        if since and now - review_step.parse_time(since) > UNITS_WAIT:
            return lambda sha: ("owner", f"no {UNITS} result on {head[:7]} "
                                f"in {review_step.STALE_HOURS} hours: a "
                                "conflict with main stops CI")
        return lambda sha: ("running", "CI checks its unit test")
    # A pull request the loop already has passes with warnings alone.
    marked = {match[1]: entry.get("message") for entry in rest.get_all(
        f"{base}/check-runs/{checks[0]['id']}/annotations")
        if (match := UNPROVEN.fullmatch(entry.get("title") or ""))}
    if checks[0]["conclusion"] != "success" and not marked:
        return lambda sha: ("owner", f"CI's {UNITS} job broke off")
    return lambda sha: (("unproven", marked[sha]) if sha in marked else
                        ("proven", "CI: its unit test fails on main, or it "
                         "only changes text"))


def assess(pull, found, files, runs, *, model, live, approved, units=None,
           root=models.ROOT):
    """([part with its `state` and `why`], the runs to start) for the parts
    `found` of an improve pull request. `model` is what its models.json
    names (None for no model), `live` what main's does, `approved` whether
    the loop's LGTM is on its head, and `units` read_units()'s answer: an
    LGTM needs green CI, so it only matters before."""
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
                    name, "model", digest(name, model, live),
                    tasks_of(name, DEFINITIONS, (), root), ref="main",
                    model=model)

    verdicts = []
    for index, part in enumerate(found):
        if not approved and index >= CHANGES:
            said = [("unproven", f"more than {CHANGES} changes at once")]
        else:
            said = [*(definition_verdicts(part) if part["definitions"]
                      else ()), *(model_verdicts() if part["model"] else ()),
                    *([units(part["sha"])] if part["script"] and
                      not approved else ())]
        state, why = combine(said)
        verdicts.append(dict(part, state=state, why=why))
    return verdicts, evaluations.start


def lgtm(pull, reviews, review_comments, issue_comments):
    """Whether the review loop's LGTM is on the pull request's head: the
    review agent's last tagged review is an LGTM on it, and its LGTM
    comment names it, as when review_step.decide_pr leaves it to the
    owner to merge."""
    head = pull["head"]["sha"]
    events = review_step.review_events(reviews, review_comments)
    if (not events or events[-1]["kind"] != "lgtm" or
            not review_step.same_commit(events[-1]["head"], head)):
        return False
    return any((entry.get("body") or "").startswith(
        review_step.LGTM_COMMENT) and head in entry["body"]
        for entry in issue_comments)


def settle_step(pull, verdicts, approved):
    """The `settle` step once every verdict is in, or None. Without
    verdicts, nothing needs a proof, and a draft only becomes ready. With a
    result nobody could get, the step's `owner` says why it is the owner's:
    the coordinator starts no agent for it and tells them."""
    states = {part["state"] for part in verdicts}
    step = {"action": "settle", "pr": pull["number"],
            "url": pull.get("html_url"), "title": pull.get("title"),
            "branch": pull["head"]["ref"], "head": pull["head"]["sha"],
            "draft": bool(pull.get("draft")), "mark_ready": not approved}
    if "running" in states:
        return None
    if "owner" in states:
        why = "; ".join(sorted({part["why"] for part in verdicts
                                if part["state"] == "owner"}))
        return dict(step, owner=why, reason=f"no result to settle by: {why}")
    drop = [part for part in verdicts
            if part["state"] in ("unproven", "worse")]
    if not drop and (approved or not pull.get("draft")):
        return None
    what = (f"the evaluations do not support {len(drop)} of "
            f"{len(verdicts)} changes: revert them" if drop else
            "every change that needs a proof has one")
    return dict(
        step, reason=what + ("" if approved else ", then mark it ready"),
        drop=[{key: part[key] for key in ("sha", "subject", "why")}
              for part in reversed(drop)])


def settled(rest, plan, repository=REPOSITORY):
    """Whether the settle step of `plan` moved its pull request: closed it,
    pushed to it, or marked it ready."""
    pull = rest.get(f"repos/{repository}/pulls/{plan['pr']}")
    return (pull["state"] != "open" or
            pull["head"]["sha"] != plan["head"] or
            bool(pull.get("draft")) != bool(plan.get("draft")))


def report(verdicts, approved):
    """The pull request's one comment: each change and its proof."""
    def cell(text):
        return " ".join(str(text).split()).replace("|", "\\|")

    states = {part["state"] for part in verdicts}
    if "owner" in states:
        now = "Not ready to merge: a result is missing, so the owner decides."
    elif "running" in states:
        now = "Not ready to merge: evaluations are running."
    elif states & {"unproven", "worse"}:
        now = "Not ready to merge: the ❌ changes are reverted next."
    else:
        now = ("Every change is proven" if verdicts else
               "No change left needs a proof")
        if approved:
            now = f"Ready to merge: {now[0].lower()}{now[1:]}" + (
                ", and no task did clearly worse." if verdicts else ".")
        else:
            now += ". The review comes next."
    if not verdicts:
        return f"{MARKER}\n**Evaluations of this improvement.** {now}\n"
    return "\n".join(
        [MARKER, f"**Evaluations of this improvement.** {now}", "",
         "| Result | Change | Why |", "| --- | --- | --- |"] +
        [f"| {MARKS[part['state']]} {part['state']} | {part['sha'][:7]} "
         f"{cell(part['subject'])} | {cell(part['why'])} |"
         for part in verdicts]) + "\n"


def to_post(verdicts, approved, head, issue_comments):
    """The comments to post, [{"id", "body"}] (id None: a new one): the
    one with every verdict, edited in place, and once a head has the LGTM
    and every result, a new one that says so, since an edit tells nobody.
    The LGTM announces that one, so it also comes when nothing needed a
    proof, or what did was reverted."""
    mine = [entry for entry in issue_comments
            if (entry.get("user") or {}).get("login") == BOT]

    def find(marker):
        return next((entry for entry in mine if
                     (entry.get("body") or "").startswith(marker)), None)

    posts, body, old = [], report(verdicts, approved), find(MARKER)
    if (old["body"].replace("\r", "").strip() != body.strip() if old
            else verdicts):
        posts.append({"id": old["id"] if old else None, "body": body})
    done = DONE.format(head[:12])
    if (approved and {part["state"] for part in verdicts} <= {"proven"} and
            not find(done)):
        why = ("every change is proven, and no task did clearly worse than "
               "on main" if verdicts else "no change needs a proof")
        posts.append({"id": None, "body": (
            f"{done}\n**Evaluations: ready to merge.** At {head[:7]} "
            f"{why}.\n")})
    return posts


def pending(rest, waits=None, released=None, repository=REPOSITORY,
            root=models.ROOT):
    """(What the open improve pull request needs now, why): {"pr", "head",
    "start", "step", "comments", "holds"}, or None. `waits()` says why
    Claude waits, or None: reading the week's quota downloads a transcript,
    so it is asked only when a run would start. `released` maps a pull
    request to when the owner last released it. `holds`: its proofs come
    before its review,
    so the loop's other steps on it wait. On an error "pr" is None and
    nothing starts: an evaluation never fails a run of the loop, and one
    unread page does not let a review come before the proofs."""
    base = f"repos/{repository}"
    try:
        pulls = [pull for pull in rest.get_all(f"{base}/pulls?state=open")
                 if improve_step.improves(pull, repository)]
        if not pulls:
            return None, "no improve pull request is open"
        # One is open at a time (improve_step.pending).
        pull = min(pulls, key=lambda pull: pull["number"])
        number, head = pull["number"], pull["head"]["sha"]
        reviews = rest.get_all(f"{base}/pulls/{number}/reviews")
        inline = rest.get_all(f"{base}/pulls/{number}/comments")
        comments = rest.get_all(f"{base}/issues/{number}/comments")
        approved = lgtm(pull, reviews, inline, comments)
        # The proofs come before the first review, also when it was marked
        # ready too early. After that a draft is the fix agent's turn, and
        # a ready one without the LGTM the reviewer's.
        if not approved and review_step.review_events(reviews, inline):
            return None, f"#{number} is in review"
        commits = [rest.get(f"{base}/commits/{commit['sha']}")
                   for commit in rest.get_all(
                       f"{base}/pulls/{number}/commits")]
        found = parts(commits)
        verdicts, start = [], []
        if found:
            files = rest.get_all(f"{base}/pulls/{number}/files")
            model = None
            try:
                data = rest.get(f"{base}/contents/{models.FILE}?ref={head}")
                model = models.named(base64.b64decode(data["content"])
                                     .decode())
            except (RestError, KeyError, ValueError):
                pass
            listed = {name: rest.get(
                f"{base}/actions/workflows/{name}.yml/runs?event="
                "workflow_dispatch&branch=main&per_page=100"
            )["workflow_runs"] for name in EVALUATIONS}
            runs = Runs(number, listed,
                        lambda run: read_results(rest, repository, run),
                        released=(released or {}).get(number))
            verdicts, start = assess(pull, found, files, runs, model=model,
                                     live=models.live(root),
                                     approved=approved, root=root,
                                     units=None if approved else
                                     read_units(
                                         rest, repository, head,
                                         commits[-1]["commit"].get(
                                             "committer", {}).get("date")))
        said = (", ".join(f"{part['sha'][:7]} {part['state']}"
                          for part in verdicts) or "nothing needs a proof")
        waiting = waits() if start and waits else None
        step = settle_step(pull, verdicts, approved)
        holds = not approved and (step is not None or any(
            part["state"] == "running" for part in verdicts))
        return {"pr": number, "head": head, "start": [] if waiting else start,
                "step": step, "holds": holds,
                "comments": to_post(verdicts, approved, head, comments)
                }, f"#{number}: {said}" + (
                    f"; Claude waits: {waiting}" if waiting else "")
    except (RestError, KeyError, TypeError, ValueError, OSError) as error:
        return {"pr": None, "head": None, "start": [], "step": None,
                "holds": True, "comments": []
                }, f"GitHub could not say: {error}"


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

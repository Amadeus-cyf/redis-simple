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

  1. The pull request is a draft. Each proof runs. Then the `settle` step
     has the fix agent revert every commit that is not proven and mark the
     pull request ready, or close it when nothing is left.
  2. The review loop reviews what is left.
  3. At the loop's LGTM, the proofs run again if the review changed a
     definition, and every task of each changed definition's evaluations
     runs once on both. A task that only main passes runs AGAIN_ATTEMPTS
     more times on both. If the branch still passes less often, `settle`
     reverts what changed that definition.

An attempt that left no result (a usage limit, a lost job) says nothing
about the agent: only its tasks run again, TRIES runs in all, and then the
owner decides. No run starts while Claude waits for a usage limit or the
week's pace, or while that evaluation has one queued or running, since its
concurrency group would cancel the waiting one.

GitHub holds the state: each run's name carries the pull request, the
purpose and a digest of what it scores (`edit-eval #240 proof-0123456789ab
on ...`), and its `results` artifact each attempt's outcome.

Usage:
  improve_evals.py pending   what the loop would start or settle now
"""

import argparse
import base64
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
PER_PULL = 10         # and for one pull request in all
LABELS = ("candidate", "main")
MARKER = "<!-- improve-evals -->"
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


def task_paths(workflow, task):
    """Where the task's file, or its folder, would be."""
    end = ".json" if workflow == "edit-eval" else "/"
    return tuple(f"{AUTOMATION}{folder}{task}{end}"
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


def version(workflow, files, tasks=()):
    """What a run of `workflow` scores: the changed definitions, and the
    files of `tasks`, by their content."""
    paths = tuple(path for task in tasks
                  for path in task_paths(workflow, task))
    return digest(workflow, sorted(tasks), sorted(
        [entry["filename"], entry.get("status"), entry.get("sha")]
        for entry in files if entry["filename"] in EVALUATIONS[workflow] or
        (paths and entry["filename"].startswith(paths))))


def pool(results):
    """{task: {definition: [passed, ...]}} over several runs, without the
    attempts that left no result."""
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
    and `read` gives a finished run's results, or None."""

    def __init__(self, number, listed, read):
        self.busy = {name for name, runs in listed.items()
                     if any(run.get("status") != "completed" for run in runs)}
        self.mine = {name: [] for name in listed}
        self.read = read
        for name, runs in listed.items():
            title = re.compile(re.escape(name) + r" #([1-9][0-9]*) "
                               r"([a-z]+-[0-9a-f]{12})(?: on .+)?")
            for run in runs:
                match = title.fullmatch(run.get("display_title") or "")
                if (match and int(match[1]) == number and
                        run.get("event") == "workflow_dispatch" and
                        run.get("head_branch") == "main"):
                    self.mine[name].append((match[2], run))

    def state(self, name, key, tasks, attempts):
        """(state, value) of what `key` names, from all of its runs:
        ("done", results), ("running", None), ("start", the tasks to run),
        or ("owner", why)."""
        runs = [run for found, run in self.mine[name] if found == key]
        if any(run.get("status") != "completed" for run in runs):
            return "running", None
        results = pool(self.read(run) for run in runs)
        short = [task for task in tasks
                 if any(len(results.get(task, {}).get(label, ())) < attempts
                        for label in LABELS)]
        if not short:
            return "done", {task: results[task] for task in tasks}
        if len(runs) >= TRIES:
            return "owner", (f"{name} left no full result in {len(runs)} "
                             "runs")
        if len(self.mine[name]) >= PER_PULL:
            return "owner", f"{name} already ran {PER_PULL} times for it"
        return "start", short


def read_results(rest, repository, run):
    """A finished run's `results` artifact, {task: {definition: [passed,
    or None, ...]}}, or None when it has none that reads."""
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
    except (RestError, AttributeError, KeyError, TypeError, ValueError,
            zipfile.BadZipFile):
        return None


def judge_proof(rows):
    """(Whether the runs prove the change, what they show)."""
    ours, mains = rows["candidate"], rows["main"]
    return (all(ours) and sum(mains) <= MAIN_MAY_PASS,
            f"the branch passed {sum(ours)} of {len(ours)}, main "
            f"{sum(mains)} of {len(mains)}")


def worse(results):
    """The tasks the candidate passes less often than main."""
    return tuple(sorted(
        task for task, rows in results.items()
        if sum(rows["candidate"]) * len(rows["main"]) <
        sum(rows["main"]) * len(rows["candidate"])))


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
        if state in ("start", "running"):
            return "running", f"{name} runs {', '.join(tasks)}"
        return state, found

    def no_worse(self, name, purpose, version_, tasks, **where):
        """(verdict, why): each of `tasks` once, and again what only main
        passes."""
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
            tasks = worse(found)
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


def read_units(rest, repository, head):
    """What CI says of the scripts' proofs on `head`: a function from a
    commit to its (verdict, why)."""
    base = f"repos/{repository}"
    checks = rest.get(f"{base}/commits/{head}/check-runs?check_name="
                      f"{UNITS.replace(' ', '%20')}&filter=latest"
                      )["check_runs"]
    if not checks or checks[0]["status"] != "completed":
        return lambda sha: ("running", "CI checks its unit test")
    if checks[0]["conclusion"] == "success":
        marked = {}
    else:
        marked = {match[1]: entry.get("message") for entry in rest.get_all(
            f"{base}/check-runs/{checks[0]['id']}/annotations")
            if (match := UNPROVEN.fullmatch(entry.get("title") or ""))}
        if not marked:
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
        """The proofs it names that can prove it."""
        return [(name, task) for name, task in part["proofs"]
                if task in tasks_of(name, part["definitions"], files, root)
                and set(EVALUATIONS[name]) & set(part["definitions"])]

    named = {}
    for part in found:
        for name, task in proofs_of(part):
            named.setdefault(name, set()).add(task)
    proofs = {name: evaluations.ask(
        name, f"proof-{version(name, files, tasks)}", tuple(sorted(tasks)),
        PROOF_ATTEMPTS, ref=head) for name, tasks in sorted(named.items())}
    changed = {path for part in found for path in part["definitions"]}
    harm = {name: evaluations.no_worse(
        name, "harm", version(name, files),
        tasks_of(name, changed, files, root), ref=head,
        model=model if model and model != live else "")
        for name, scored in EVALUATIONS.items()
        if approved and changed & set(scored)}

    def definition_verdicts(part):
        mine = proofs_of(part)
        covered = {path for path in part["definitions"]
                   if any(task in tasks_of(name, {path}, files, root) and
                          path in EVALUATIONS[name] for name, task in mine)}
        # After the review, a commit without a proof is an answer to it:
        # the ones the agent proposed were settled before.
        if not approved and not set(part["definitions"]) <= covered:
            yield "unproven", ("no `Proof:` line names a task that scores "
                               "each definition it changes")
        for name, task in mine:
            state, found = proofs[name]
            if state == "done":
                good, text = judge_proof(found[task])
                yield ("proven" if good else "unproven",
                       f"{name} {task}: {text}")
            else:
                yield state, found
        yield from (harm[name] for name in harm
                    if set(part["definitions"]) & set(EVALUATIONS[name]))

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
    verdicts, nothing needs a proof, and a draft only becomes ready."""
    states = {part["state"] for part in verdicts}
    drop = [part for part in verdicts
            if part["state"] in ("unproven", "worse")]
    # A result nobody could get is the owner's to weigh: the pull request
    # stays as it is, and its comment says why.
    if states & {"running", "owner"} or approved and not drop:
        return None
    what = (f"the evaluations do not support {len(drop)} of "
            f"{len(verdicts)} changes: revert them" if drop else
            "every change that needs a proof has one")
    return {"action": "settle", "pr": pull["number"],
            "reason": what + ("" if approved else ", then mark it ready"),
            "url": pull.get("html_url"), "title": pull.get("title"),
            "branch": pull["head"]["ref"], "head": pull["head"]["sha"],
            "draft": bool(pull.get("draft")), "mark_ready": not approved,
            "drop": [{key: part[key] for key in ("sha", "subject", "why")}
                     for part in reversed(drop)]}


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
        now = "An evaluation left no full result, so the owner decides."
    elif "running" in states:
        now = "Not ready to merge: evaluations are running."
    elif states & {"unproven", "worse"}:
        now = "Not ready to merge: the ❌ changes are reverted next."
    elif approved:
        now = "Every change is proven, and no task got worse."
    else:
        now = "Every change is proven. The review comes next."
    return "\n".join(
        [MARKER, f"**Evaluations of this improvement.** {now}", "",
         "| Result | Change | Why |", "| --- | --- | --- |"] +
        [f"| {MARKS[part['state']]} {part['state']} | {part['sha'][:7]} "
         f"{cell(part['subject'])} | {cell(part['why'])} |"
         for part in verdicts]) + "\n"


def to_post(body, issue_comments):
    """{"id", "body"} of the comment to edit (id None: a new one), or None
    when it already says this."""
    mine = next((entry for entry in issue_comments
                 if (entry.get("user") or {}).get("login") == BOT and
                 (entry.get("body") or "").startswith(MARKER)), None)
    if mine and mine["body"].replace("\r", "").strip() == body.strip():
        return None
    return {"id": mine["id"] if mine else None, "body": body}


def pending(rest, waits=None, repository=REPOSITORY, root=models.ROOT):
    """(What the open improve pull request needs now, why): {"pr", "head",
    "start", "step", "comment"}, or None. `waits` says why Claude waits,
    which starts no run. None on any error: an evaluation never fails a
    run of the loop."""
    base = f"repos/{repository}"
    try:
        pulls = [pull for pull in rest.get_all(f"{base}/pulls?state=open")
                 if pull["head"]["ref"].startswith(improve_step.BRANCH_PREFIX)
                 and (pull["head"].get("repo") or {}).get("full_name") ==
                 repository]
        if not pulls:
            return None, "no improve pull request is open"
        # One is open at a time (improve_step.pending).
        pull = min(pulls, key=lambda pull: pull["number"])
        number, head = pull["number"], pull["head"]["sha"]
        reviews = rest.get_all(f"{base}/pulls/{number}/reviews")
        inline = rest.get_all(f"{base}/pulls/{number}/comments")
        comments = rest.get_all(f"{base}/issues/{number}/comments")
        approved = lgtm(pull, reviews, inline, comments)
        # A draft the review agent made is the fix agent's turn, and a
        # ready one without the LGTM the reviewer's.
        if not approved and (not pull.get("draft") or
                             review_step.review_events(reviews, inline)):
            return None, f"#{number} is in review"
        found = parts([rest.get(f"{base}/commits/{commit['sha']}")
                       for commit in rest.get_all(
                           f"{base}/pulls/{number}/commits")])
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
                        lambda run: read_results(rest, repository, run))
            verdicts, start = assess(pull, found, files, runs, model=model,
                                     live=models.live(root),
                                     approved=approved, root=root,
                                     units=None if approved else
                                     read_units(rest, repository, head))
        said = (", ".join(f"{part['sha'][:7]} {part['state']}"
                          for part in verdicts) or "nothing needs a proof")
        return {"pr": number, "head": head, "start": [] if waits else start,
                "step": settle_step(pull, verdicts, approved),
                "comment": to_post(report(verdicts, approved), comments)
                if verdicts else None}, f"#{number}: {said}" + (
                    f"; Claude waits: {waits}" if waits and start else "")
    except (RestError, KeyError, TypeError, ValueError, OSError) as error:
        return None, f"GitHub could not say: {error}"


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

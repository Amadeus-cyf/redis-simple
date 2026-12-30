#!/usr/bin/env python3
"""The cases of the design review agent's evaluation (eval_design_review.py): what
one is, and how the weekly collection (eval_cases.py) gets new ones from
this repository's own designs.

A case (eval/design-tasks/<name>/task.json) is a document on the commit
`base`: design.md beside it, or, in one made by hand, `path` at the commit
`document` of main.
`flaws` says what is wrong with it, and a flaw may bring its own `plant`,
edits of the document. A sound design has none.

From a design that was merged:

  reviewed   the version that its first review read, with the points of that
             review which its author fixed and the reviewer verified. A point
             that was only declined or accepted is no known flaw
  corrected  the version that was merged, with what a later commit that
             changes only designs corrected in it
  agreed     the version that was merged, when nothing had corrected it for
             a while

Scripts give the document, the points and their severities. An agent writes
each flaw for the judge, and another tries to prove the case wrong.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import designs as design_files
import eval_hidden as hidden
import loop_paths

loop_paths.include(loop_paths.REVIEW)
import review_step  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TASKS = Path(loop_paths.PROJECT) / "eval" / "design-tasks"
SEVERITIES = ("nit", "should-fix", "must-fix")
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
TEXT = "design.md"
EVIDENCE = 60_000                       # characters of what changed later


def git(*arguments):
    return subprocess.run(["git", *arguments], cwd=ROOT, check=True,
                          capture_output=True).stdout.decode(
                              errors="replace")


# What a case is.

def designs(folder=TASKS):
    """{name: task}, in order."""
    return {path.parent.name: json.loads(path.read_text())
            for path in sorted(Path(folder).glob("*/task.json"))}


def document(name, task, folder=TASKS):
    """The design's text, with its flaws planted."""
    if "document" in task:
        text = subprocess.run(
            ["git", "show", f"{task['document']}:{task['path']}"], cwd=ROOT,
            check=True, capture_output=True, text=True).stdout
    else:
        text = (Path(folder) / name / TEXT).read_text()
    for flaw in task["flaws"]:
        for edit in flaw.get("plant", ()):
            if text.count(edit["before"]) != 1:
                raise ValueError(f"{flaw['name']}: {edit['before'][:40]!r} "
                                 "is not there once")
            text = text.replace(edit["before"], edit["after"])
    return text


def commits(task):
    return [task[key] for key in ("base", "document") if key in task]


def misshapen(task):
    """What is wrong with a case's fields, as text."""
    found = [f"no {field}" for field in ("title", "body", "about", "path")
             if not str(task.get(field) or "").strip()]
    for flaw in task["flaws"]:
        if (not NAME.fullmatch(flaw.get("name", "")) or
                flaw.get("severity") not in SEVERITIES[1:] or
                not all(str(flaw.get(key) or "").strip()
                        for key in ("about", "same", "other"))):
            found.append(f"the flaw {flaw.get('name')!r} needs a name, a "
                         "severity, about, same and other")
    names = [flaw.get("name") for flaw in task["flaws"]]
    if len(names) != len(set(names)):
        found.append("two flaws have one name")
    return found


def faults(name, task, folder=TASKS):
    """What is wrong with a case, as text."""
    found = misshapen(task)
    if "base" not in task or not all(map(hidden.of_main, commits(task))):
        found.append("its commits are not main's")
    if not found:
        try:
            document(name, task, folder)
        except (OSError, subprocess.CalledProcessError, ValueError) as error:
            found.append(str(error))
    return found


def alike(task, other):
    """Whether both are of the same version of one real design."""
    mine, public = task.get("source") or {}, other.get("source") or {}
    return bool(mine) and all(mine.get(key) == public.get(key)
                              for key in ("pr", "kind"))


# Where new ones come from.

def names_of(pull):
    """The files that a merged pull request changed."""
    commit = pull["merge_commit_sha"]
    return git("diff", "--name-only", f"{commit}^", commit).splitlines()


def is_design(pull):
    branch = pull["head"]["ref"]
    return branch.startswith(design_files.BRANCHES) and (
        design_files.is_design(branch, names_of(pull)))


def corrections(path, commit):
    """The commits on main that corrected a design merged at `commit`: those
    that change nothing but designs. One that builds a phase changes the
    phase's status beside its code."""
    return [one for one in git(
        "log", "--first-parent", "--format=%H", f"{commit}..HEAD", "--",
        path).split() if all(
            name.startswith(design_files.FOLDER + "/") for name in git(
                "diff", "--name-only", f"{one}^", one).splitlines())]


def outdated(task):
    """The commits on main that corrected a design which its case calls
    sound: the case would count a review that finds what they corrected as a
    false alarm."""
    merged = task.get("document") or task.get("source", {}).get("head")
    return corrections(task["path"], merged) if (
        merged and not task["flaws"]) else []


def reviewed(loop, data, path):
    """The version that the first review read, with its confirmed points, or
    None without a must-fix among them."""
    first, comments = loop.events[0], {
        one["id"]: one for one in data["review_comments"]}
    said = loop.fix(0) or {}
    verified = {label for event in loop.events for label, state in
                event["checked"].items() if state == "verified"}
    points = [point for point in first["points"]
              if point["severity"] in SEVERITIES[1:] and
              point["comment"] in comments and point["label"] in verified and
              said.get("statuses", {}).get(point["label"]) == "fixed"]
    if first["kind"] != "round" or not any(
            point["severity"] == "must-fix" for point in points):
        return None
    head = comments[points[0]["comment"]]["original_commit_id"]
    git("fetch", "--quiet", "origin", head)
    merged = data["pull"]["merge_commit_sha"]
    answers = {item.get("in_reply_to_id"): item["body"]
               for _, _, kind, item in said["answers"] if kind == "inline"}
    evidence = "\n\n".join(
        f"## Point {point['label']} ({point['severity']}), at line "
        f"{comment.get('original_line') or comment.get('line')}\n\n"
        f"{comment['body']}\n\nThe author's answer:\n\n"
        f"{answers.get(comment['id'], '(none in its thread)')}"
        for point in points for comment in [comments[point["comment"]]])
    return {"kind": "reviewed", "head": head,
            "base": git("merge-base", "HEAD", head).strip(),
            "diff": git("show", f"{head}:{path}"), "more": {
                "path": path, "points": {point["label"]: point["severity"]
                                         for point in points}}}, (
        "The first review of this version found these points. The author "
        "corrected each, and the reviewer verified it.\n\n" + evidence +
        "\n\n## What changed in the document until it was merged\n\n" + git(
            "diff", "--no-color", f"{head}:{path}",
            f"{merged}:{path}")[:EVIDENCE])


def as_merged(kind, commit, path, points, evidence):
    return {"kind": kind, "head": commit,
            "base": git("rev-parse", f"{commit}^").strip(),
            "diff": git("show", f"{commit}:{path}"), "more": {
                "path": path, "points": points}}, evidence


def cases(pull, since, now, settled, rounds):
    """The cases of one merged design that are new since a time. `rounds()`
    gives its reviews, or None."""
    commit = pull["merge_commit_sha"]
    paths = [name for name in names_of(pull) if name.endswith(".md")]
    if len(paths) != 1:
        return
    path, at = paths[0], review_step.parse_time(pull["merged_at"])
    later = corrections(path, commit)
    new = [one for one in later if review_step.parse_time(git(
        "show", "--no-patch", "--format=%cI", one).strip()) >= since]
    if at >= since and (read := rounds()) and (found := reviewed(
            *read, path)):
        yield found
    if new:
        # Only the writer can say how serious each is.
        yield as_merged("corrected", commit, path, {
            one[:7]: None for one in new}, (
            "It was merged. Later, these commits corrected it, each under "
            "its label. One of them may correct what was no flaw of this "
            "version.\n\n" + "\n\n".join(
                f"## {one[:7]}\n\n" + git("show", "--no-color", one)
                for one in new)[:EVIDENCE]))
    elif not later and since - settled <= at < now - settled and (
            read := rounds()) and read[0].events[-1]["kind"] == "lgtm":
        yield as_merged("agreed", commit, path, {}, (
            "Its reviewers and its author agreed on this version, the owner "
            "merged it, and no commit has corrected it since."))


def real(name, task, folder=TASKS):
    """Whether a case still has the document of its pull request."""
    return (Path(folder) / name / TEXT).read_bytes() == git(
        "show", f"{task['source']['head']}:{task['path']}").encode()


def restored(path, candidate):
    """Puts back what was not the writer's in one case. Returns why it cannot
    count, or ""."""
    known = hidden.read(candidate / "candidate.json")
    task = hidden.read(path / "task.json")
    if not known or not isinstance(task, dict):
        return "not a candidate, or no task"
    flaws = task.get("flaws")
    if not isinstance(flaws, list) or bool(flaws) != bool(known["points"]):
        return "another answer than its own"
    for flaw in flaws:
        if (not isinstance(flaw, dict) or
                not isinstance(flaw.get("point"), str) or
                flaw["point"] not in known["points"]):
            return "a flaw that nobody found"
        flaw["severity"] = (known["points"][flaw["point"]] or
                            flaw.get("severity"))
        flaw.pop("plant", None)
    if flaws and all(flaw["severity"] != "must-fix" for flaw in flaws):
        return "no must-fix flaw"
    for extra in path.iterdir():
        if extra.is_dir() and not extra.is_symlink():
            shutil.rmtree(extra)
        elif extra.name != "task.json":
            extra.unlink()
    # The agent that checks the case reads the document beside it.
    task.pop("document", None)
    task.update({key: known[key] for key in ("base", "path", "source")})
    shutil.copyfile(candidate / TEXT, path / TEXT)
    (path / "task.json").write_text(
        json.dumps(task, indent=1, ensure_ascii=False) + "\n")
    return ""

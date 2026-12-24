#!/usr/bin/env python3
"""Keeps the work of an agent that a usage limit stopped, for the next run
of the same step to go on from.

An agent's runner is gone once its job ends, and with it what the agent had
not pushed. So automation.yml runs this around the agents in AGENTS:

  save     after a usage limit: a branch `unfinished/<n>` for each worktree
           with something that main and the pushed branches lack, its last
           commit holding what was not committed, and a record of what the
           agent said, ran and saw. They are one artifact, `unfinished`.
  restore  before the agent, when coordinator.unfinished finds such a run
           of its step: brings the branches back and adds to the brief how
           to go on. When that fails, the agent starts over.

What an earlier save held is kept beside the new, so a second limit loses
nothing either. The review agents are not here: a review is read and posted
in one go, and it has to judge the change as it is now.

`save` runs from main's copy on its own (`python3 -I`), where no module
beside it is found.

Usage:
  unfinished.py save --plan FILE --transcript FILE --into DIR
  unfinished.py restore --plan FILE --from DIR --brief FILE
"""

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

AGENTS = ("auto-fix", "auto-design", "auto-research")
PREFIX = "refs/heads/unfinished/"
MAIN = "refs/remotes/origin/main"
MOST_BYTES = 1 << 20        # of a file that git does not know yet
RECORD = 500_000            # characters of a run's record, from its end
IDENTITY = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
            for what, value in (("NAME", "unfinished.py"),
                                ("EMAIL", "unfinished@example.invalid"))}


def git(folder, *arguments, index=None):
    env = dict(os.environ, **IDENTITY)
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(
        ["git", "-C", str(folder), "-c", "core.hooksPath=/dev/null",
         "-c", "commit.gpgsign=false", *arguments], env=env, check=True,
        capture_output=True, text=True).stdout.strip("\n")


def worktrees(repo):
    """[(folder, its branch or "")] of a repository, itself included."""
    found = []
    for block in git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        said = dict(line.partition(" ")[::2] for line in block.split("\n"))
        if Path(said["worktree"]).is_dir() and "bare" not in said:
            found.append((Path(said["worktree"]), said.get(
                "branch", "").removeprefix("refs/heads/")))
    return found


def snapshot(folder):
    """What a worktree holds: {"commit", "head", "uncommitted", "merging",
    "left_out"}. A commit on top of its head has what is not committed.
    Neither its index nor its files change."""
    head, left_out = git(folder, "rev-parse", "HEAD"), []
    for name in git(folder, "ls-files", "--others", "--exclude-standard",
                    "-z").split("\0"):
        path = folder / name
        if name and path.is_file() and path.stat().st_size > MOST_BYTES:
            left_out.append(name)
    with tempfile.TemporaryDirectory() as temporary:
        index = Path(temporary) / "index"
        shutil.copyfile(folder / git(folder, "rev-parse", "--git-path",
                                     "index"), index)
        git(folder, "add", "--all", "--", ".",
            *(f":(exclude,top,literal){name}" for name in left_out),
            index=index)
        tree = git(folder, "write-tree", index=index)
    uncommitted = tree != git(folder, "rev-parse", "HEAD^{tree}")
    merging = folder / git(folder, "rev-parse", "--git-path", "MERGE_HEAD")
    return {"commit": git(folder, "commit-tree", tree, "-p", head, "-m",
                          "Unfinished: what was not committed yet")
            if uncommitted else head,
            "head": head, "uncommitted": uncommitted, "left_out": left_out,
            "merging": merging.read_text().split()[0]
            if merging.is_file() else None}


def branches(repo):
    """{number: commit} of the branches that save() made."""
    return {int(name): commit for commit, name in (
        line.split(" ") for line in git(
            repo, "for-each-ref", PREFIX,
            "--format=%(objectname) %(refname:lstrip=3)").split("\n")
        if line) if name.isdigit()}


def cut(text, first, last=0):
    """A long text's first and last characters."""
    if len(text) <= first + last:
        return text
    return (f"{text[:first]}\n[… {len(text) - first - last} characters …]\n"
            f"{text[-last:] if last else ''}")


def record(events):
    """A transcript as text: what the agent said, ran and saw. What it only
    read is left out, since the next one can read it again."""
    lines, asked = [], {}
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict) or event.get("parent_tool_use_id"):
            continue            # a subagent's own: its answer comes below
        content = (event.get("message") or {}).get("content")
        for part in content if isinstance(content, list) else []:
            kind, given = part.get("type"), part.get("input") or {}
            if kind == "text" and event.get("type") == "assistant":
                lines.append(part["text"])
            elif kind == "tool_use":
                name = asked[part["id"]] = part["name"]
                if name == "Bash":
                    lines.append("$ " + cut(str(given.get("command")), 4000))
                elif name == "Write":
                    lines.append(f"[wrote {given.get('file_path')}]\n" +
                                 cut(str(given.get("content")), 20000))
                else:
                    lines.append(f"[{name}] " + cut(json.dumps(
                        given, ensure_ascii=False), 400))
            elif kind == "tool_result":
                said = part.get("content")
                if isinstance(said, list):
                    said = "\n".join(str(one.get("text", "")) for one in said)
                name = asked.get(part.get("tool_use_id"))
                if name in ("Bash", "Agent", "Task") and said:
                    lines.append("> " + cut(str(said), 1500, 1500).replace(
                        "\n", "\n> "))
    return "\n\n".join(lines)[-RECORD:]


def save(arguments):
    plan = json.loads(Path(arguments.plan).read_text())
    if plan.get("agent") not in AGENTS:
        return
    into, repo = Path(arguments.into), Path.cwd()
    into.mkdir(parents=True, exist_ok=True)
    listed = into / "work.json"
    work = json.loads(listed.read_text()) if listed.is_file() else {
        "runs": [], "branches": []}
    number = len(work["runs"]) + 1
    known = branches(repo)
    for folder, branch in worktrees(repo):
        found = snapshot(folder)
        if found["commit"] in known.values() or git(
                repo, "branch", "--remotes", "--contains", found["commit"]):
            continue
        name = max(known, default=0) + 1
        git(repo, "update-ref", f"{PREFIX}{name}", found["commit"])
        known[name] = found["commit"]
        work["branches"].append(dict(found, name=f"unfinished/{name}",
                                     run=number, branch=branch))
    if known:
        git(repo, "bundle", "create", str(into.resolve() / "work.bundle"),
            *(f"{PREFIX}{name}" for name in sorted(known)), "--not", MAIN)
    events = json.loads(Path(arguments.transcript).read_text())
    (into / f"{number}.md").write_text(record(events) + "\n")
    work["runs"].append({key: plan.get(key) for key in (
        "time", "action", "pr", "head", "branch")} | {
            "record": f"{number}.md", "run": os.environ.get("GITHUB_RUN_ID")})
    listed.write_text(json.dumps(work, indent=1) + "\n")
    print("saved=true")


GO_ON = """
## Go on from an earlier run

A usage limit stopped an earlier run of this step. Its work is here. Go on
from it instead of starting over:

{work}

- **Check that it still fits.** The decision above is newer than this work.
  {moved}Drop what no longer fits, and say so in your report.
- **What it pushed, posted or opened is still there.** Look at `{branch}`
  and at GitHub before you do any of it again. When it had opened the pull
  request of this step, do not open a second one: report that one.
- **This is a new runner.** Builds, other files outside the repository and
  running programs are gone. Two numbers that are compared have to come from
  one machine, so measure both again when you need a new one.
- Never push an `unfinished/` branch, or a commit named "Unfinished".
"""


def restore(arguments):
    folder, plan = Path(arguments.source), json.loads(
        Path(arguments.plan).read_text())
    work = json.loads((folder / "work.json").read_text())
    if (folder / "work.bundle").is_file():
        git(Path.cwd(), "fetch", "--quiet",
            str((folder / "work.bundle").resolve()), f"{PREFIX}*:{PREFIX}*")
    lines = []
    for one in reversed(work["branches"]):
        text = (f"- Branch `{one['name']}`, from run {one['run']}"
                + (f", which had it as `{one['branch']}`" if one["branch"]
                   else "") + f". Its head was {one['head'][:12]}.")
        if one["uncommitted"]:
            text += (" The commit on top holds what was not committed: `git "
                     "reset HEAD^` in your worktree gives the files back "
                     "without it.")
        if one["merging"]:
            text += (f" A merge of {one['merging'][:12]} was under way, so "
                     "that commit may hold conflict markers: do the merge "
                     "again, and take what was solved from it.")
        if one["left_out"]:
            text += (" Too large to keep: " + ", ".join(
                f"`{name}`" for name in one["left_out"][:10]) + ".")
        lines.append(text)
    if not lines:
        lines.append("- It had changed no file that is not pushed.")
    for number, run in reversed(list(enumerate(work["runs"], 1))):
        lines.append(f"- `{(folder / run['record']).resolve()}`: what run "
                     f"{number} said, ran and saw, planned at {run['time']}. "
                     "Read its end first.")
    last = work["runs"][-1]
    moved = ("" if last["head"] == plan.get("head") else
             f"The pull request's head was {(last['head'] or '')[:12]} then "
             f"and is {(plan.get('head') or '')[:12]} now: put the work on "
             "the new head. ")
    with open(arguments.brief, "a", encoding="utf-8") as file:
        file.write(GO_ON.format(work="\n".join(lines), moved=moved,
                                branch=last["branch"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, wanted in ((save, ("transcript", "into")),
                         (restore, ("from", "brief"))):
        command = commands.add_parser(name.__name__)
        for option in ("plan", *wanted):
            command.add_argument(f"--{option}", required=True, dest="source"
                                 if option == "from" else option)
        command.set_defaults(run=name)
    arguments = parser.parse_args(argv)
    arguments.run(arguments)


if __name__ == "__main__":
    main()

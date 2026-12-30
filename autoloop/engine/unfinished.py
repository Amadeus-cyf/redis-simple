#!/usr/bin/env python3
"""Keeps the work of an agent that was not done when it stopped, for the
next run of the same step to go on from.

An agent stops early at a usage limit, when GitHub refuses its token (which
expires after an hour) or its push, when the time for pushing is over, or
when its step is cut off: by its time limit, a cancel or a lost runner. Its
runner is gone once its job ends, and with it what it had not pushed. So
automation.yml runs this around the agents in AGENTS:

  save     after an agent that did not report `done`: a branch
           `unfinished/<n>` for each worktree and each other local branch
           with something that main and the pushed branches lack, a
           worktree's last commit holding what was not committed, and a
           record of what the agent said, ran and saw. They are one
           artifact, `unfinished`. It also says whether GitHub
           had refused the last thing the agent sent (refused): then
           the next run starts at once, with a new token.
  checkpoint  while the agent works, since nothing runs after it on a lost
           runner: a hook calls it after the agent's commands, and every
           EVERY seconds it pushes what `save` would keep to the ref
           `refs/checkpoints/<run>/<artifact>`. That is no branch, so it
           starts no workflow. Record looks for it when a job failed and
           saved nothing. It needs the agent's token, so it ends with it.
  restore  before the agent, when coordinator.unfinished finds such a run
           of its step: brings the branches back, from the artifact or else
           the checkpoint, and adds to the brief how to go on. When that
           fails, the agent starts over.
  prune    in Record: deletes the checkpoints that no run needs.

What an earlier save held is kept beside the new, so a second stop loses
nothing either, apart from a branch that the agent has since pushed or
deleted. The review agents are not here: a review is read and posted in one
go, and it has to judge the change as it is now. Nor is auto-improve, which
starts over: it has one turn a week, and no limit has stopped one yet.

`save` and `checkpoint` run from main's copy on its own (`python3 -I`), where
no module beside it is found.

Usage:
  unfinished.py save --plan FILE --transcript FILE --into DIR
  unfinished.py checkpoint --plan FILE --from DIR --ref REF --state DIR
  unfinished.py restore --plan FILE --from DIR --ref REF --brief FILE
  unfinished.py prune --log FILE
"""

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

AGENTS = ("auto-fix", "auto-design", "auto-research")
SAVED = re.compile(r"unfinished/([0-9]+)")      # a branch that save() made
MAIN = "refs/remotes/origin/main"
MOST_BYTES = 1 << 20        # of a file that git does not know yet
RECORD = 500_000            # characters of a run's record, from its end
CHECKPOINTS = "refs/checkpoints/"
EVERY = 300                 # seconds from one checkpoint to the next
KEPT = datetime.timedelta(days=14)      # as the artifact `unfinished`
# Claude Code's own log of each session, which it writes as it goes.
SESSIONS = Path.home() / ".claude" / "projects"
IDENTITY = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
            for what, value in (("NAME", "unfinished.py"),
                                ("EMAIL", "unfinished@example.invalid"))}


def git(folder, *arguments, index=None, given=None):
    env = dict(os.environ, **IDENTITY, GIT_TERMINAL_PROMPT="0")
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(
        ["git", "-C", str(folder), "-c", "core.hooksPath=/dev/null",
         "-c", "commit.gpgsign=false",
         # The agent's action has git refuse a bare repository, as
         # names_of() makes one, while the agent works.
         "-c", "safe.bareRepository=all", *arguments], env=env, check=True,
        capture_output=True, text=True, input=given).stdout.strip("\n")


# What git and gh say when GitHub does not take the token or the push. A push
# that is only behind (a "[rejected]" one) is the agent's to solve.
REFUSAL = re.compile(
    r"Bad credentials|Invalid username or token|\[remote rejected\]|"
    r"Authentication failed for|refusing to allow|"
    r"The requested URL returned error: 40[13]")
# Text in a command: a heredoc's lines, and a quoted string, with the
# `bash -c` that would run it. A comment or a `\'` opens no string.
HEREDOC = re.compile(r"<<-?[ \t]*([\"']?)([A-Za-z_]\w*)\1([^\n]*)\n"
                     r"(?:.*?\n)??[ \t]*\2[ \t]*(?=\n|$)", re.DOTALL)
QUOTED = re.compile(r"""\\.|(?<!\S)#[^\n]*|(\b(?:ba)?sh\s+-\w*c\s+)?"""
                    r"""('[^']*'|"(?:\\.|[^"\\])*")""", re.DOTALL)
# A command that sends, not text that names one: nothing quoted comes before
# it, and `push` is git's own subcommand.
STARTS = r"(?:^|[;&|(])[^\n;&|(\"']*"
PUSHES = re.compile(STARTS + r"\bgit(?:\s+-(?:[Cc]\s+)?\S+)*\s+push\b",
                    re.MULTILINE)
ASKS = re.compile(STARTS + r"\bgh\s+(?:api|pr|issue)\b", re.MULTILINE)


def without_text(command):
    """A shell command without the text in it, so that a message or a file
    that names a push is not taken for one. What the shell runs inside a
    string stays: a substitution, and what `bash -c` gets."""
    def shown(found):
        shell, text = found.groups()
        if text is None:
            return " "
        if shell:
            return f"({text[1:-1]})"
        runs = text[0] == '"' and re.search(r"\$\(.*\)|\$\(.*", text,
                                            re.DOTALL)
        return runs[0] if runs else "_"
    return QUOTED.sub(shown, HEREDOC.sub(r"\3", command))


def parts(event):
    """What a transcript's event says, calls and got back: nothing for one
    whose message is only a text, such as a denied permission's."""
    message = event.get("message") if isinstance(event, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, list) else []


def refused(events):
    """Whether GitHub had refused the agent when it stopped: a later push
    that went through got over any refusal, and an answer to `gh` only over
    one of `gh`, since a token that may read may still not push."""
    asked, last = {}, None      # last: what was refused, "push" or "ask"
    for event in events if isinstance(events, list) else []:
        for part in parts(event):
            if part.get("type") == "tool_use" and part.get("name") == "Bash":
                command = without_text(
                    str((part.get("input") or {}).get("command")))
                if PUSHES.search(command):
                    asked[part["id"]] = "push"
                elif ASKS.search(command):
                    asked[part["id"]] = "ask"
            elif (part.get("type") == "tool_result" and
                  part.get("tool_use_id") in asked):
                kind = asked[part["tool_use_id"]]
                if REFUSAL.search(result_text(part)):
                    last = "push" if "push" in (kind, last) else "ask"
                elif kind == "push" or last == "ask":
                    last = None
    return last is not None


def result_text(part):
    """A tool result's text."""
    text = part.get("content")
    if isinstance(text, list):
        return "\n".join(str(one.get("text", "")) for one in text)
    return str(text or "")


def worktrees(repo):
    """[(folder, its branch or "")] of a repository, itself included."""
    found = []
    for block in git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        said = dict(line.partition(" ")[::2] for line in block.split("\n"))
        if Path(said["worktree"]).is_dir() and "bare" not in said:
            found.append((Path(said["worktree"]), said.get(
                "branch", "").removeprefix("refs/heads/")))
    return found


def snapshot(folder, others=()):
    """What a worktree holds: {"commit", "head", "uncommitted", "merging",
    "left_out"}. A commit on top of its head has what is not committed,
    but for large files and other repositories inside it, of which git
    would keep only a commit's name. `others` are the worktrees, which are
    saved on their own. Neither its index nor its files change."""
    head, left_out, inside = git(folder, "rev-parse", "HEAD"), [], []
    for name in git(folder, "ls-files", "--others", "--exclude-standard",
                    "-z").split("\0"):
        path = folder / name
        if name.endswith("/") and path.resolve() in others:
            inside.append(name)
        elif name.endswith("/") or (name and path.is_file() and
                                    path.stat().st_size > MOST_BYTES):
            left_out.append(name)
    with tempfile.TemporaryDirectory() as temporary:
        index = Path(temporary) / "index"
        # With its time: git takes an edit of the same size, made in the
        # second of the last checkout, for none when the index is newer.
        shutil.copy2(folder / git(folder, "rev-parse", "--git-path",
                                  "index"), index)
        git(folder, "add", "--all", "--", ".",
            *(f":(exclude,top,literal){name}" for name in left_out + inside),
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
    """{name: commit} of the local branches."""
    return {name: commit for commit, name in (
        line.split(" ") for line in git(
            repo, "for-each-ref", "refs/heads/",
            "--format=%(objectname) %(refname:lstrip=2)").split("\n")
        if line)}


def lacking(repo, commit, kept=()):
    """Whether a commit has something that neither a pushed branch nor one
    of the commits `kept` has."""
    return bool(git(repo, "rev-list", "--max-count=1", commit, "--not",
                    "--remotes", *kept))


def holds(repo, branch, commit):
    """Whether a branch has a commit. It has none that the clone lacks:
    those that main lacks came with the branch."""
    try:
        git(repo, "merge-base", "--is-ancestor", commit, branch)
    except subprocess.CalledProcessError:
        return False
    return True


def of_commit(commit):
    """What a branch holds that no worktree has open, as snapshot() says
    it."""
    return {"commit": commit, "head": commit, "uncommitted": False,
            "merging": None}


def cut(text, first, last=0):
    """A long text's first and last characters."""
    if len(text) <= first + last:
        return text
    return (f"{text[:first]}\n[… {len(text) - first - last} characters …]\n"
            f"{text[-last:] if last else ''}")


# What a credential looks like (GitHub's, Anthropic's, and the runner's own,
# a JWT), and the variables that hold one. A short value is a setting.
CREDENTIAL = (r"gh[oprsu]_[\w.-]{30,}|github_pat_\w{30,}|"
              r"sk-ant-[\w-]{20,}|eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+")
HOLDS_ONE = re.compile(r"TOKEN|SECRET|PASSWORD|KEY$")
SETTING = 15                # characters


def without_credentials(said):
    """What an event holds, without the credentials in it: anyone can read
    a checkpoint, and one that the agent printed may still work."""
    held = sorted((value for name, value in os.environ.items()
                   if HOLDS_ONE.search(name) and len(value) > SETTING),
                  key=len, reverse=True)
    pattern = re.compile("|".join([*map(re.escape, held), CREDENTIAL]))

    def hide(part):
        if isinstance(part, str):
            return pattern.sub("[a credential]", part)
        if isinstance(part, list):
            return [hide(one) for one in part]
        if isinstance(part, dict):
            return {key: hide(value) for key, value in part.items()}
        return part
    return hide(said)


def record(events):
    """A transcript as text: what the agent said, ran and saw. What it only
    read is left out, since the next one can read it again, and so are
    credentials, before a cut can leave half of one."""
    lines, asked = [], {}
    for event in without_credentials(events) if isinstance(
            events, list) else []:
        if (not isinstance(event, dict) or event.get("parent_tool_use_id") or
                event.get("isSidechain")):
            continue            # a subagent's own: its answer comes below
        for part in parts(event):
            kind, given = part.get("type"), part.get("input") or {}
            if kind == "text" and event.get("type") == "assistant":
                lines.append(part["text"])
            elif kind == "tool_use":
                name = asked[part["id"]] = part["name"]
                if name == "Bash":
                    lines.append("$ " + cut(str(given.get("command")), 4000))
                elif name == "StructuredOutput":
                    lines.append("[its report] " + cut(json.dumps(
                        given, ensure_ascii=False, indent=1), 20000))
                elif name == "Write":
                    lines.append(f"[wrote {given.get('file_path')}]\n" +
                                 cut(str(given.get("content")), 20000))
                else:
                    lines.append(f"[{name}] " + cut(json.dumps(
                        given, ensure_ascii=False), 400))
            elif kind == "tool_result":
                text = result_text(part)
                name = asked.get(part.get("tool_use_id"))
                if name in ("Bash", "Agent", "Task") and text:
                    lines.append("> " + cut(text, 1500, 1500).replace(
                        "\n", "\n> "))
    return "\n\n".join(lines)[-RECORD:]


def happened(transcript):
    """What the agent did, as events, or None when it never started: from
    the transcript that its action writes at the end or, when it was cut off
    before that, from Claude Code's own log of the last session."""
    if transcript and Path(transcript).is_file():
        return json.loads(Path(transcript).read_text())
    logs = [file for file in SESSIONS.glob("*/*.jsonl")
            if not file.name.startswith("agent-")]      # a subagent's
    if not logs:
        return None
    events = []
    for line in max(logs, key=lambda file: file.stat().st_mtime).read_text(
            errors="replace").splitlines():
        with contextlib.suppress(ValueError):       # half a line at its end
            events.append(json.loads(line))
    return events


@contextlib.contextmanager
def names_of(repo):
    """An empty repository with the objects of `repo`, for the names of the
    branches to keep: the agent, which may still work, never sees them."""
    with tempfile.TemporaryDirectory() as folder:
        git(folder, "init", "--quiet", "--bare")
        objects = (repo / git(repo, "rev-parse", "--git-path",
                              "objects")).resolve()
        (Path(folder) / "objects/info/alternates").write_text(f"{objects}\n")
        yield Path(folder)


def save(arguments):
    plan = json.loads(Path(arguments.plan).read_text())
    if plan.get("agent") not in AGENTS:
        return
    events = happened(arguments.transcript)
    if events is None:
        return
    limit, no_entry = os.environ.get("LIMIT") == "true", refused(events)
    keep_in(Path(arguments.into), plan, events,
            "limit" if limit else "refused" if no_entry else
            "" if arguments.transcript else "cut")
    print("saved=true")
    if no_entry:
        print("refused=true")


def keep_in(into, plan, events, why):
    """Adds what the agent has now to the folder `into`, which may hold what
    earlier runs of the step had."""
    with names_of(Path.cwd()) as names:
        collect(into, plan, events, why, Path.cwd(), names)


def collect(into, plan, events, why, repo, names):
    into.mkdir(parents=True, exist_ok=True)
    listed = into / "work.json"
    work = json.loads(listed.read_text()) if listed.is_file() else {
        "runs": [], "branches": []}
    number = len(work["runs"]) + 1
    here, bundle = branches(repo), into.resolve() / "work.bundle"
    # Counted before any is dropped, so that no name comes to mean two.
    last = max((int(SAVED.fullmatch(name)[1]) for name in (
        *here, *(one["name"] for one in work["branches"]))
                if SAVED.fullmatch(name)), default=0)
    # The agent may have pushed or deleted an earlier branch, which is then
    # done with, or gone on in it, so that its entry is no longer true.
    known = {name: commit for name, commit in here.items()
             if SAVED.fullmatch(name) and lacking(repo, commit)}
    for name, commit in known.items():
        git(names, "update-ref", f"refs/heads/{name}", commit)
    work["branches"] = [one for one in work["branches"]
                        if known.get(one["name"]) == one["commit"]]
    still = {one["name"] for one in work["branches"]}
    work["branches"] += [
        dict(of_commit(commit), name=name, run=number, branch="")
        for name, commit in known.items() if name not in still]

    def keep(found, branch):
        nonlocal last
        last += 1
        name = f"unfinished/{last}"
        git(names, "update-ref", f"refs/heads/{name}", found["commit"])
        known[name] = found["commit"]
        work["branches"].append(dict(found, name=name, run=number,
                                     branch=branch))

    def lose(folder, what):
        work.setdefault("lost", []).append(
            {"run": number, "folder": str(folder), "what": what})

    folders = worktrees(repo)
    for folder, branch in folders:
        try:
            found = snapshot(folder, {one.resolve() for one, _ in folders})
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            # Its branch is still saved below, and so are the others.
            said = getattr(error, "stderr", None) or str(error)
            lose(folder, "what was not committed, since git could not read "
                 f"it ({' '.join(said.split())[:300]})")
            continue
        left_out = found.pop("left_out")
        if left_out:
            lose(folder, ", ".join(f"`{name}`" for name in left_out[:10]) +
                 " (too large, or a repository of its own)")
        if (found["commit"] not in known.values() and
                lacking(repo, found["commit"])):
            keep(found, branch)
    for branch, commit in here.items():
        if (not SAVED.fullmatch(branch) and
                lacking(repo, commit, known.values())):
            keep(of_commit(commit), branch)
    if known:
        git(names, "bundle", "create", str(bundle),
            *(f"refs/heads/{name}" for name in known), "--not",
            git(repo, "rev-parse", MAIN))
    else:
        bundle.unlink(missing_ok=True)      # an earlier save's
    (into / f"{number}.md").write_text(record(events) + "\n")
    work["runs"].append({key: plan.get(key) for key in (
        "time", "action", "pr", "head", "branch")} | {
            "record": f"{number}.md", "run": os.environ.get("GITHUB_RUN_ID"),
            "why": why})
    listed.write_text(json.dumps(work, indent=1) + "\n")


def checkpoint(arguments):
    """Called after each of the agent's commands, in the background. It says
    nothing to the agent, whose work does not depend on it: `log` in the
    state folder has what became of each, for the job's own log."""
    plan = json.loads(Path(arguments.plan).read_text())
    if plan.get("agent") not in AGENTS:
        return
    state = Path(arguments.state)
    state.mkdir(parents=True, exist_ok=True)
    with open(state / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return                      # one is under way
        last = state / "last"
        due = last.is_file() and (
            time.time() - last.stat().st_mtime >= EVERY)
        if last.is_file() and not due:
            return
        last.touch()
        if not due:
            return                      # the agent has only begun
        try:
            # A hook runs in the agent's folder, which may be a submodule's.
            os.chdir(os.environ.get("GITHUB_WORKSPACE") or ".")
            with tempfile.TemporaryDirectory() as folder:
                into = Path(folder) / "unfinished"
                if Path(arguments.source).is_dir():
                    shutil.copytree(arguments.source, into)
                keep_in(into, plan, happened(None), "cut")
                send(Path.cwd(), into, arguments.ref)
            said = "kept"
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            said = " ".join(str(getattr(error, "stderr", None) or error
                                ).split())[:300]
        with open(state / "log", "a") as log:
            log.write(f"{time.strftime('%H:%M:%S')} checkpoint: {said}\n")


def send(repo, folder, ref):
    """Pushes a folder's files as the one commit of a ref."""
    entries = [(git(repo, "hash-object", "-w", "--no-filters",
                    str(file.resolve())), file.name)
               for file in sorted(folder.iterdir())]
    tree = git(repo, "mktree", given="".join(
        f"100644 blob {blob}\t{name}\n" for blob, name in entries))
    commit = git(repo, "commit-tree", tree, "-m", "Checkpoint")
    git(repo, "push", "--quiet", "origin", f"+{commit}:{ref}")


def fetched(ref, into):
    """Puts a checkpoint's files into a folder."""
    git(Path.cwd(), "fetch", "--quiet", "origin", ref)
    into.mkdir(parents=True, exist_ok=True)
    for name in git(Path.cwd(), "ls-tree", "--name-only",
                    "FETCH_HEAD").split("\n"):
        # As bytes: a bundle is no text.
        (into / Path(name).name).write_bytes(subprocess.run(
            ["git", "show", f"FETCH_HEAD:{name}"], check=True,
            capture_output=True).stdout)


def ref_of(run, artifact="unfinished"):
    return f"{CHECKPOINTS}{run}/{artifact}"


def there(ref, repo="."):
    """Whether origin has a checkpoint. False when it cannot say."""
    try:
        return bool(git(repo, "ls-remote", "origin", ref))
    except (OSError, subprocess.CalledProcessError):
        return False


def prune(arguments):
    """Deletes the checkpoints of the runs in the log that ended with their
    work saved otherwise, or done, and those of runs older than KEPT. One of
    a run that the log does not have yet stays: it may be at work."""
    now = datetime.datetime.now(datetime.timezone.utc)
    rows = [json.loads(line) for line in Path(
        arguments.log).read_text().splitlines() if line.strip()]
    recent = [row for row in rows if row.get("run") and
              now - datetime.datetime.fromisoformat(row["time"]) < KEPT]
    needed = {row["run"] for row in recent if row.get("saved") == "checkpoint"}
    ended = {row["run"] for row in recent} - needed
    oldest = min((row["run"] for row in recent), default=0)
    done = [ref for ref in (line.split("\t")[1] for line in git(
        ".", "ls-remote", "origin", f"{CHECKPOINTS}*").split("\n") if line)
            if (run := int(ref.removeprefix(CHECKPOINTS).split("/")[0])
                ) in ended or run < oldest]
    if done:
        git(".", "push", "--quiet", "origin", *(f":{ref}" for ref in done))
    print(f"Deleted {len(done)} checkpoints that no run needs.")


STOPPED = {
    "limit": "A usage limit stopped an earlier run of this step.",
    "refused": "GitHub refused the token or the push of an earlier run of "
               "this step before it was done. Your token is new.",
    "cut": "An earlier run of this step was cut off in the middle of its "
           "work, so its last minutes may be missing here.",
    "": "An earlier run of this step stopped before it was done."}


GO_ON = """
## Go on from an earlier run

{why} Its work is here. Go on from it instead of starting over:

{work}

- **Check that it still fits.** The decision above is newer than this work.
  Drop what no longer fits, and say so in your report.
- **What it pushed, posted or opened is still there.** Look at `{branch}`
  and at GitHub before you do any of it again. When it had opened the pull
  request of this step, do not open a second one: report that one.
- **Send first what was only waiting to be sent:** finished commits, and
  posts that the earlier run wrote but could not make. Its record ends with
  its report.
- **This is a new runner.** Builds, other files outside the repository and
  running programs are gone. Two numbers that are compared have to come from
  one machine, so measure both again when you need a new one.
- Never push an `unfinished/` branch, or a commit named "Unfinished".
"""


def restore(arguments):
    folder, plan = Path(arguments.source), json.loads(
        Path(arguments.plan).read_text())
    if not (folder / "work.json").is_file():
        fetched(arguments.ref, folder)
    work = json.loads((folder / "work.json").read_text())
    if (folder / "work.bundle").is_file():
        git(Path.cwd(), "fetch", "--quiet",
            str((folder / "work.bundle").resolve()),
            "refs/heads/unfinished/*:refs/heads/unfinished/*")
    lines = []
    for one in reversed(work["branches"]):
        text = (f"- Branch `{one['name']}`, from run {one['run']}"
                + (f", which had it as `{one['branch']}`" if one["branch"]
                   else "") + f". Its head was {one['head'][:12]}.")
        # Not by the run that made it: it may have gone on in the branch of
        # a run before the head moved.
        if plan.get("head") and not holds(Path.cwd(), one["name"],
                                          plan["head"]):
            text += (" It lacks the pull request's head, which is "
                     f"{plan['head'][:12]} now: put this work on it, unless "
                     "it drops a commit on purpose.")
        if one["uncommitted"]:
            text += (" The commit on top holds what was not committed: `git "
                     "reset HEAD^` in your worktree gives the files back "
                     "without it.")
        if one["merging"]:
            text += (f" A merge of {one['merging'][:12]} was under way, so "
                     "that commit may hold conflict markers: do the merge "
                     "again, and take what was solved from it.")
        lines.append(text)
    for one in work.get("lost", []):
        lines.append(f"- Not kept from `{one['folder']}` of run "
                     f"{one['run']}: {one['what']}.")
    if not lines:
        lines.append("- It had changed no file that is not pushed.")
    for number, run in reversed(list(enumerate(work["runs"], 1))):
        lines.append(f"- `{(folder / run['record']).resolve()}`: what run "
                     f"{number} said, ran and saw, planned at {run['time']}. "
                     "Read its end first.")
    last = work["runs"][-1]
    with open(arguments.brief, "a", encoding="utf-8") as file:
        file.write(GO_ON.format(
            why=STOPPED[last.get("why") or ""], work="\n".join(lines),
            branch=last["branch"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, wanted in ((save, ("plan", "transcript", "into")),
                         (checkpoint, ("plan", "from", "ref", "state")),
                         (restore, ("plan", "from", "ref", "brief")),
                         (prune, ("log",))):
        command = commands.add_parser(name.__name__)
        for option in wanted:
            command.add_argument(f"--{option}", required=True, dest="source"
                                 if option == "from" else option)
        command.set_defaults(run=name)
    arguments = parser.parse_args(argv)
    arguments.run(arguments)


if __name__ == "__main__":
    main()

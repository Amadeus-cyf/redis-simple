"""Hand a prepared AutoLoop assignment to the owner's Codex desktop task.

GitHub runs request and wait. A scheduled desktop task runs claim, reads
the assignment and writes answer.json, then runs submit. No model SDK,
shell command from the request, login file or publisher credential crosses.
"""

import argparse
import base64
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "autoloop/engine"))
import coordinator
import codex_implement
import codex_review
import model_quota
from gh_rest import Rest

REPO = coordinator.REPOSITORY
LOOPS = {"research": "auto-research.yml", "review": "auto-review-fix.yml"}
REPLY = "codex-result.yml"
REQUEST = "desktop-request"
LIMIT = 4 * 1024 * 1024
MAX_INPUT = 64000  # Leave room for the other workflow_dispatch inputs.
WAIT = 75 * 60


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def api(path, inputs=None, *, binary=False):
    args = ["gh", "api", "--hostname", "github.com", "repos/" + REPO + "/" + path]
    payload = None
    if inputs is not None:
        args += ["--method", "POST", "--input", "-"]
        payload = json.dumps({"ref": "main", "inputs": inputs}).encode()
    out = subprocess.run(args, input=payload, capture_output=True, timeout=90)
    require(out.returncode == 0, "GitHub request failed for " + path)
    return out.stdout if binary or inputs is not None else json.loads(out.stdout)


def artifact(run, name, filename):
    rows = api(f"actions/runs/{run}/artifacts?name={name}")
    if not rows["total_count"]:
        return None
    items = rows["artifacts"]
    require(rows["total_count"] == len(items) == 1 and items[0]["name"] == name and
            not items[0]["expired"] and 0 < items[0]["size_in_bytes"] <= LIMIT,
            "ambiguous, expired or oversized artifact")
    data = api(f"actions/artifacts/{int(items[0]['id'])}/zip", binary=True)
    require(len(data) <= LIMIT, "oversized archive")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        require(archive.namelist() == [filename] and
                archive.getinfo(filename).file_size <= LIMIT, "unexpected artifact")
        return archive.read(filename)


def tokyo_day(timestamp):
    return int((timestamp + 9 * 3600) // 86400)


def request(folder):
    """Only the trusted prepare step produces the files in this public artifact."""
    plan = json.loads((folder / "plan.json").read_text())
    step = json.loads((folder / "decision.json").read_text())
    env = os.environ
    require(env["GITHUB_REPOSITORY"] == REPO and env["GITHUB_REF"] == "refs/heads/main"
            and env["GITHUB_RUN_ATTEMPT"] == "1" and plan["main"] == env["GITHUB_SHA"]
            and plan["mode"] == "live" and plan["ref"] == "main"
            and plan["loop"] in LOOPS and plan["provider"] == "codex", "invalid plan")
    target = step["failure"] if step["action"] == "fix-ci" else step
    task = dict(repo=REPO, main=plan["main"], base=plan["head"] or plan["main"],
                pr=plan["pr"], branch=target.get("branch"), draft=target.get("draft"),
                run=int(env["GITHUB_RUN_ID"]), loop=plan["loop"], key=plan["key"],
                day=tokyo_day(coordinator.parse_time(plan["time"]).timestamp()),
                skip=plan.get("skip", []),
                expires=min(int(time.time()) + WAIT, plan["claude_reset"]),
                limit=plan["codex_limit"], plan=env["PLAN_HASH"], edit=env["EDIT"] == "true",
                prompt=Path("codex-prompt.md").read_text(),
                schema=Path("codex-schema.json").read_text(),
                context=Path("review-context.json").read_text())
    task["finds"] = {p.name: p.read_text() for p in (folder / "finds").glob("*")
                     if task["edit"] and p.is_file() and not p.is_symlink()}
    raw = json.dumps(task, ensure_ascii=False).encode()
    require(len(raw) < LIMIT - 4096, "assignment too large")
    Path(REQUEST + ".json").write_bytes(raw)


def trusted(run, workflow, main):
    return (run["head_branch"] == "main" and run["head_sha"] == main and
            (run.get("head_repository") or {}).get("full_name") == REPO and run["run_attempt"] == 1 and
            run["path"] == ".github/workflows/" + workflow)


def still_due(task):
    """Repeat the expensive choice at claim, submission and final disposition."""
    step = json.loads(task["context"])["step"]
    if task["pr"] is None:
        # Match the publisher's alternatives for main CI and flake repairs.
        choices, failed = coordinator.next_decisions(
            skip=task["skip"], loop=task["loop"], count=coordinator.ALL_STEPS)
    else:
        current, failed = coordinator.next_decision(pr=task["pr"], loop=task["loop"])
        choices = [current]
    return not failed and any(
        codex_review.stable(current) == codex_review.stable(step) and
        model_quota.eligible(current, task["base"] if task["pr"] else None,
                             task["branch"], task["main"]) for current in choices)


def same_context(task, pull):
    """A trusted comment or edit can invalidate an assignment at the same SHA."""
    step = json.loads(task["context"])["step"]
    try:
        fresh = codex_review.snapshot(Rest(), pull, step)
    except ValueError:  # A blocking thread opened or was closed.
        return False
    return codex_review.digest(fresh) == codex_review.digest(task["context"])


def active(run, task, *, gates=False):
    """Do not spend a desktop attempt on an old PR, a fork or a cancelled job."""
    if not (task["repo"] == REPO and run["id"] == task["run"] and
            run["event"] in {"schedule", "workflow_dispatch", "workflow_run", "push", "issue_comment"}
            and trusted(run, LOOPS[task["loop"]], task["main"]) and
            run["status"] == "in_progress" and time.time() < task["expires"] and
            api("commits/main")["sha"] == task["main"]):
        return False
    if gates and not still_due(task):
        return False
    if task["pr"] is None:
        return task["base"] == task["main"] and time.time() < task["expires"]
    pull = api(f"pulls/{int(task['pr'])}")
    head = pull["head"]
    return (pull["state"] == "open" and pull["draft"] == task["draft"] and
            pull["base"]["ref"] == "main" and pull["base"]["sha"] == task["main"] and
            head["sha"] == task["base"] and head["ref"] == task["branch"] and
            (head["repo"] or {}).get("full_name") == REPO and
            (head["ref"].startswith("auto/") or
             any(label["name"] == "auto-loop" for label in pull["labels"])) and
            same_context(task, pull) and time.time() < task["expires"])


def reserve(state, task):
    """One desktop shares a durable start count across the two loops."""
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "starts.jsonl").open("a+") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        rows = [json.loads(line) for line in log]
        day = tokyo_day(time.time())
        today = [row for row in rows if row["day"] == day]
        limit = model_quota.daily_limit(str(task["limit"]))
        if (day != task["day"] or time.time() >= task["expires"] or len(today) >= limit or
                any(row["key"] == task["key"] for row in today) or
                any(row["run"] == task["run"] for row in rows)):
            return False
        print(json.dumps(dict(day=day, key=task["key"], run=task["run"])), file=log)
        log.flush()
        os.fsync(log.fileno())
        return True


def git(folder, *args):
    return subprocess.run(["git", "-C", folder, "-c", "core.hooksPath=/dev/null", *args],
                          check=True, timeout=300, capture_output=True).stdout


def prepare(task):
    """Run in a disposable full clone. Never check out review code."""
    require(re.fullmatch("[0-9a-f]{40}", task["base"]), "invalid base")
    git(ROOT, "cat-file", "-e", task["base"] + "^{commit}")
    if task["edit"]:
        git(ROOT, "submodule", "update", "--init")
        git(ROOT, "worktree", "add", "--detach", "candidate", task["base"])
        shutil.copytree(ROOT / "third_party", ROOT / "candidate/third_party",
                        dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
    for field, filename in (("prompt", "codex-prompt.md"), ("context", "review-context.json"),
                            ("schema", "codex-schema.json")):
        with (ROOT / filename).open("x") as out:
            out.write(task[field])
    if task["finds"]:
        folder = ROOT / "finds"
        folder.mkdir()
        for name, content in task["finds"].items():
            require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name), "invalid find")
            (folder / name).write_text(content)


def claim(state, preview=False):
    main = git(ROOT, "rev-parse", "HEAD").decode().strip()
    runs = api("actions/runs?branch=main&status=in_progress&per_page=100")["workflow_runs"]
    for run in runs:
        if not any(trusted(run, path, main) for path in LOOPS.values()):
            continue
        raw = artifact(run["id"], REQUEST, REQUEST + ".json")
        if not raw:
            continue
        task = json.loads(raw)
        if task["day"] != tokyo_day(time.time()) or not active(run, task, gates=True):
            continue
        if preview:
            print("Available", task["loop"], task["run"])
            return
        if not reserve(state, task):
            continue
        prepare(task)
        if not active(api(f"actions/runs/{task['run']}"), task):
            print("Idle")
            return
        with (ROOT / "desktop-claim.json").open("x") as out:
            json.dump({"run": task["run"], "digest": digest(raw)}, out)
        print("Claimed", task["loop"], task["run"], "edit" if task["edit"] else "read-only")
        return
    print("Idle")


def pack(key, answer, patch):
    raw = json.dumps(dict(request=key, answer=answer, patch=patch.decode()),
                     ensure_ascii=False, allow_nan=False).encode()
    require(len(raw) <= LIMIT, "oversized proposal")
    encoded = base64.b64encode(gzip.compress(raw)).decode()
    require(len(encoded) <= MAX_INPUT, "proposal exceeds dispatch limit")
    return encoded


def unpack(encoded, key, edit):
    require(len(encoded) <= MAX_INPUT, "oversized dispatch")
    with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(encoded, validate=True))) as stream:
        raw = stream.read(LIMIT + 1)
    require(len(raw) <= LIMIT, "oversized proposal")
    data = json.loads(raw)
    require(isinstance(data, dict) and set(data) == {"request", "answer", "patch"} and
            data["request"] == key and isinstance(data["answer"], dict)
            and isinstance(data["patch"], str), "invalid or unrelated proposal")
    patch = data["patch"].encode()
    require(len(patch) <= 512000 and (edit or not patch), "unexpected patch")
    answer = json.dumps(data["answer"], ensure_ascii=True, allow_nan=False)
    require(len(answer) <= 120000, "answer too large")
    return answer, patch


def submit():
    claim = json.loads((ROOT / "desktop-claim.json").read_text())
    run_id = int(claim["run"])
    raw = artifact(run_id, REQUEST, REQUEST + ".json")
    require(raw and digest(raw) == claim["digest"], "assignment changed")
    task = json.loads(raw)
    require(active(api(f"actions/runs/{run_id}"), task, gates=True), "stale request")
    path = ROOT / "answer.json"
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 120000,
            "missing or oversized answer")
    answer = json.loads(path.read_bytes())
    patch = b""
    if task["edit"] and answer.get("result") == "done":
        folder = ROOT / "candidate"
        git(folder, "add", "-A", "--", ".", ":!third_party")
        patch = git(folder, "diff", "--cached", "--no-ext-diff", "--no-textconv",
                    "--no-renames", "--binary", task["base"])
        if patch:
            # Fail locally on stray files, even though the publisher would
            # reject them too. By then the proposal would already be public.
            codex_implement.validate_index(task["base"], lambda *args: git(folder, *args))
            require(b"GIT binary patch" not in patch, "binary patch")
    proposal = pack(digest(raw), answer, patch)
    unpack(proposal, digest(raw), task["edit"])
    # Never retry an ambiguous dispatch. Only the publisher can act on a reply.
    (ROOT / "desktop-sent").touch(exist_ok=False)
    api(f"actions/workflows/{REPLY}/dispatches",
        {"source_run": str(run_id), "proposal": proposal})
    print("Submitted", run_id)


def reply(task, key):
    runs = api(f"actions/workflows/{REPLY}/runs?branch=main&event=workflow_dispatch&per_page=100")
    matches = [r for r in runs["workflow_runs"]
               if r["display_title"] == f"Codex reply to {task['run']}" and
               r["event"] == "workflow_dispatch" and trusted(r, REPLY, task["main"]) and
               r["actor"]["id"] == int(os.environ["GITHUB_REPOSITORY_OWNER_ID"]) and
               r["conclusion"] == "success"]
    require(len(matches) <= 1, "ambiguous reply")
    if not matches:
        return None
    data = artifact(matches[0]["id"], "desktop-reply", "desktop-reply.txt")
    return unpack(data, key, task["edit"]) if data else None


def wait():
    raw = Path(REQUEST + ".json").read_bytes()
    task = json.loads(raw)
    while time.time() < task["expires"]:
        current = active(api(f"actions/runs/{task['run']}"), task)
        result = reply(task, digest(raw)) if current else None
        if result is not None:
            current = active(api(f"actions/runs/{task['run']}"), task, gates=True)
        if time.time() >= task["expires"]:
            break
        if not current:
            coordinator.write_output("stale", "true")
            print("Desktop assignment changed. Skip publication.")
            return
        if result is not None:
            answer, patch = result
            if task["edit"]:
                (Path(os.environ["RUNNER_TEMP"]) / "change.patch").write_bytes(patch)
            coordinator.write_output("answer", answer)
            return
        time.sleep(max(0, min(60, task["expires"] - time.time())))
    # A gate can move without a push or comment, for example a CI rerun.
    # Do not report a desktop outage for work that can no longer be claimed.
    if task["day"] != tokyo_day(time.time()) or not still_due(task):
        coordinator.write_output("stale", "true")
        print("Desktop assignment no longer due. Skip publication.")
        return
    print("Desktop reply timed out. Skip publication.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("request", "wait", "preview", "claim", "submit"))
    parser.add_argument("--state", type=Path)
    args = parser.parse_args()
    if args.command == "request":
        request(Path(os.environ["RUNNER_TEMP"]) / "plan")
    elif args.command == "wait":
        wait()
    else:
        require(not os.environ.get("GITHUB_ACTIONS"), "desktop command only")
        if args.command == "submit":
            submit()
        else:
            require(args.command == "preview" or args.state and args.state.is_absolute()
                    and ROOT not in args.state.resolve().parents and args.state.resolve() != ROOT,
                    "use one absolute state directory outside the checkout")
            claim(args.state, preview=args.command == "preview")


if __name__ == "__main__":
    main()

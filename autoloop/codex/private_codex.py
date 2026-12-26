"""Exchange one assignment between main's coordinator and a private worker.

Copy this file and the adjacent workflow template into the trusted private
repository. Its runner only executes the private copy. No shared login file,
public runner registration, or write credential for the source repo.
"""

import argparse
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import zipfile


WORKFLOW = "private-codex.yml"
LOOPS = {"research": "auto-research.yml", "review": "auto-review-fix.yml"}
REQUEST = "codex-request"
RESULT = "codex-result"
LIMIT = 4 * 1024 * 1024
PATCH = 512000


class Stale(ValueError):
    """A verified request that no longer needs a model start."""


def current(condition):
    if not condition:
        raise Stale("assignment no longer due")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def repo(name):
    require(re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_][A-Za-z0-9_.-]*", name),
            "invalid repository")
    return name


def sha(value):
    require(re.fullmatch("[a-f0-9]{40}", value), "invalid revision")
    return value


def number(value):
    require(re.fullmatch("[1-9][0-9]*", str(value)), "invalid run ID")
    return int(value)


def api(path, data=None, *, binary=False):
    # POST exactly once. Never guess which run answered an ambiguous dispatch.
    args = ["gh", "api", "--hostname", "github.com",
            "-H", "X-GitHub-Api-Version: 2026-03-10", "repos/" + path]
    if data is not None:
        args.extend(["--method", "POST", "--input", "-"])
    out = subprocess.run(args, input=json.dumps(data).encode() if data else None,
                         capture_output=True, timeout=90)
    require(out.returncode == 0, "worker API request failed")
    return out.stdout if binary else json.loads(out.stdout)


def download(repository, run, name):
    prefix = repository + "/actions"
    rows = api(f"{prefix}/runs/{run}/artifacts?name={name}")
    files = rows["artifacts"]
    require(rows["total_count"] == len(files) == 1 and
            files[0]["name"] == name and not files[0]["expired"] and
            0 < files[0]["size_in_bytes"] <= LIMIT, "missing or ambiguous artifact")
    artifact = number(files[0]["id"])
    raw = api(f"{prefix}/artifacts/{artifact}/zip", binary=True)
    require(len(raw) <= LIMIT, "artifact too large")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        require(archive.namelist() == [name + ".json"], "unexpected artifact files")
        entry = archive.infolist()[0]
        require(entry.file_size <= LIMIT, "payload too large")
        return archive.read(entry)


def encode(data):
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    require(len(raw) <= LIMIT - 4096, "payload too large")
    return raw


def request(folder):
    plan = json.loads((folder / "plan.json").read_text())
    step = json.loads((folder / "decision.json").read_text())
    env = os.environ
    require(plan["provider"] == "codex" and plan["mode"] == "live" and
            plan["ref"] == "main" and plan["main"] == env["GITHUB_SHA"] and
            plan["loop"] in LOOPS and env["GITHUB_RUN_ATTEMPT"] == "1" and
            env["GITHUB_REF"] == "refs/heads/main", "invalid source plan")
    target = step["failure"] if step.get("action") == "fix-ci" else step
    payload = dict(source=repo(env["GITHUB_REPOSITORY"]), run=number(env["GITHUB_RUN_ID"]),
                   pr=plan["pr"], branch=target.get("branch"), draft=target.get("draft"),
                   key=plan["key"], limit=plan["codex_limit"],
                   main=sha(plan["main"]), base=sha(plan["head"] or plan["main"]),
                   loop=plan["loop"], edit=env["EDIT"] == "true",
                   expires=plan["claude_reset"], plan=env["PLAN_HASH"],
                   worker=sha(env["CODEX_WORKER_SHA"]),
                   prompt=Path("codex-prompt.md").read_text(),
                   schema=Path("codex-schema.json").read_text(),
                   context=Path("review-context.json").read_text())
    # Only the trusted main-side preparation creates these supporting files.
    payload["finds"] = {p.name: p.read_text() for p in (folder / "finds").glob("*")
                        if payload["edit"] and p.is_file() and not p.is_symlink()}
    Path(REQUEST + ".json").write_bytes(encode(payload))


def check_result(raw, digest, edit):
    result = json.loads(raw)
    if result == {"request": digest, "stale": True}:
        raise Stale("worker skipped the assignment")
    require(set(result) == {"request", "answer", "patch"} and
            result["request"] == digest and isinstance(result["answer"], dict)
            and isinstance(result["patch"], str), "wrong worker result")
    patch = result["patch"].encode()
    require(len(patch) <= PATCH and (edit or not patch), "unexpected patch")
    answer = json.dumps(result["answer"], ensure_ascii=True, allow_nan=False)
    require(len(answer) <= 120000, "answer too large for the publisher")
    return answer, patch


def dispatch(raw, worker, sleep=time.sleep):
    data = json.loads(raw)
    target = repo(worker)
    require(target.lower() != data["source"].lower() and
            target.split("/")[0].lower() == data["source"].split("/")[0].lower()
            and api(target)["private"] is True, "expected a dedicated private repository")
    pin = sha(data["worker"])
    digest = hashlib.sha256(raw).hexdigest()
    current(time.time() < data["expires"])
    response = api(f"{target}/actions/workflows/{WORKFLOW}/dispatches", {
        "ref": "main", "inputs": {"source_run": str(data["run"]),
                                   "request_hash": digest, "worker": pin}})
    run = number(response["workflow_run_id"])
    for _ in range(300):
        status = api(f"{target}/actions/runs/{run}")
        require(status["head_sha"] == pin and status["head_branch"] == "main" and
                status["path"] == ".github/workflows/" + WORKFLOW and
                status["run_attempt"] == 1 and status["event"] == "workflow_dispatch",
                "unexpected private run")
        if status["status"] == "completed":
            require(status["conclusion"] == "success", "private worker failed")
            return check_result(download(target, run, RESULT), digest, data["edit"])
        sleep(20)
    raise TimeoutError("private worker did not finish")


def check_source(task):
    """Recheck after queueing and again after checkout, just before the CLI."""
    source, run = repo(task["source"]), number(task["run"])
    state = api(f"{source}/actions/runs/{run}")
    require(state["head_branch"] == "main" and state["head_sha"] == sha(task["main"]) and
            state["path"] == ".github/workflows/" + LOOPS[task["loop"]] and
            state["head_repository"]["full_name"] == source and
            state["run_attempt"] == 1 and state["event"] in {
                "schedule", "workflow_dispatch", "workflow_run", "push", "issue_comment"},
            "source run is no longer eligible")
    current(state["status"] == "in_progress" and time.time() < task["expires"])
    current(task["main"] == api(source + "/commits/main")["sha"])
    if task["pr"] is not None:
        pull = api(f"{source}/pulls/{number(task['pr'])}")
        head = pull["head"]
        current(pull["state"] == "open" and pull["draft"] == task["draft"] and
                pull["base"]["ref"] == "main" and pull["base"]["sha"] == task["main"] and
                head["sha"] == task["base"] and head["ref"] == task["branch"] and
                (head["repo"] or {}).get("full_name") == source and
                (head["ref"].startswith("auto/") or
                 any(label["name"] == "auto-loop" for label in pull["labels"])))


def receive(source, run, digest, pin):
    """Accept only a current, first-attempt artifact from the designated loop."""
    number(run)
    repo(source)
    raw = download(source, run, REQUEST)
    require(hashlib.sha256(raw).hexdigest() == digest, "assignment changed")
    task = json.loads(raw)
    require(task["source"] == source and task["run"] == int(run) and
            task["worker"] == sha(pin), "assignment does not match dispatch")
    sha(task["base"])
    check_source(task)
    return task


def reserve(home, task):
    """Both loops may plan before either records. Reserve each actual start once."""
    limit = task["limit"]
    require(type(limit) is int and 1 <= limit <= 12, "invalid daily limit")
    day = int((time.time() + 9 * 3600) // 86400)  # Asia/Tokyo
    with (home / "autoloop-starts.jsonl").open("a+") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        starts = [json.loads(line) for line in log]
        today = [row for row in starts if row["day"] == day]
        current(len(today) < limit and all(row["key"] != task["key"] for row in today)
                and all(row["run"] != task["run"] for row in starts))
        current(time.time() < task["expires"])
        print(json.dumps(dict(day=day, run=task["run"], key=task["key"])), file=log)
        log.flush()
        os.fsync(log.fileno())


def git(path, *args):
    return subprocess.run(["git", "-C", path, "-c", "core.hooksPath=/dev/null", *args],
                          env={k: v for k, v in os.environ.items() if k != "GH_TOKEN"},
                          check=True, capture_output=True, timeout=300).stdout


def checkout(root, task):
    """Fetch public data anonymously. Only trusted main supplies dependencies."""
    git(root, "clone", "--quiet", "--no-checkout", "--",
        f"https://github.com/{task['source']}.git", "source")
    source = root / "source"
    git(source, "checkout", "--detach", task["main"])
    git(source, "cat-file", "-e", task["base"] + "^{commit}")
    if task["edit"]:
        git(source, "submodule", "update", "--init")
        git(source, "worktree", "add", "--detach", "candidate", task["base"])
        shutil.copytree(source / "third_party", source / "candidate/third_party",
                        dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))
    return source


def model(root, source, task, home):
    """The CLI may refresh its dedicated login. Its commands see only the
    system runtime and this disposable checkout, never the runner's home."""
    require(home.is_absolute() and home.is_dir() and not home.is_relative_to(root)
            and not root.is_relative_to(home),
            "set a dedicated persistent CODEX_HOME outside the workspace")
    env = {"HOME": str(root), "CODEX_HOME": str(home),
           "PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
    status = subprocess.run(["codex", "login", "status"], env=env, cwd=root,
                            check=True, capture_output=True, timeout=30)
    require(b"Logged in using ChatGPT" in status.stdout + status.stderr,
            "account sign-in required")
    (source / "review-context.json").write_text(task["context"])
    for name, value in task["finds"].items():
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name), "invalid find")
        (source / "finds").mkdir(exist_ok=True)
        (source / "finds" / name).write_text(value)
    schema, output = root / "schema.json", root / "answer.json"
    schema.write_text(task["schema"])
    rules = {":minimal": "read", str(source): "read", str(home): "deny"}
    if task["edit"]:
        rules[str(source / "candidate")] = "write"
        rules[str(source / "candidate/.git")] = "read"
    table = ", ".join(json.dumps(k) + "=" + json.dumps(v) for k, v in rules.items())
    cmd = ["codex", "-a", "never", "exec", "--ignore-user-config", "--ignore-rules",
           "--strict-config", "--ephemeral", "--skip-git-repo-check",
           "-c", 'forced_login_method="chatgpt"',
           "-c", "features.apps=false", "-c", "features.plugins=false",
           "-c", "features.remote_plugin=false", "-c", "features.multi_agent=false",
           "-c", "features.image_generation=false",
           "-c", 'default_permissions="worker"',
           "-c", "permissions.worker.filesystem={" + table + "}",
           "-c", "permissions.worker.network.enabled=false",
           "-c", 'shell_environment_policy.inherit="none"',
           "-c", 'web_search="disabled"',
           "--output-schema", str(schema), "--output-last-message", str(output), "-"]
    prompt = ("All project paths below are relative to source/. "
              "Read any referenced plan/finds patches in source/finds/. "
              "Only source/candidate/ may be edited when assigned code work.\n"
              + task["prompt"])
    check_source(task)
    reserve(home, task)
    subprocess.run(cmd, cwd=root, env=env, input=prompt.encode(), timeout=4500,
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    require(output.is_file() and not output.is_symlink() and
            output.stat().st_size <= 120000, "missing or oversized reply")
    return json.loads(output.read_bytes())


def work():
    env = os.environ
    require(env["GITHUB_REF"] == "refs/heads/main" and env["GITHUB_RUN_ATTEMPT"] == "1"
            and env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and
            env["PRIVATE_REPOSITORY"] == "true" and env["GITHUB_SHA"] == env["WORKER"]
            and env["GITHUB_ACTOR"] == env["DISPATCH_ACTOR"], "untrusted worker run")
    digest = env["REQUEST_HASH"]
    require(Path(env["CODEX_HOME"]).is_absolute(), "CODEX_HOME must be an absolute path")
    try:
        response = propose(env, digest)
    except Stale:
        response = encode(dict(request=digest, stale=True))
    (Path(env["RUNNER_TEMP"]) / (RESULT + ".json")).write_bytes(response)


def propose(env, digest):
    task = receive(env["SOURCE"], env["SOURCE_RUN"], digest, env["WORKER"])
    with tempfile.TemporaryDirectory(dir=env["RUNNER_TEMP"]) as directory:
        root = Path(directory)
        source = checkout(root, task)
        answer = model(root, source, task, Path(env["CODEX_HOME"]).resolve())
        patch = b""
        if task["edit"]:
            candidate = source / "candidate"
            git(candidate, "add", "-A", "--", ".", ":!third_party")
            patch = git(candidate, "diff", "--cached", "--no-ext-diff", "--no-textconv",
                        "--no-renames", "--binary", task["base"])
        response = encode(dict(request=digest, answer=answer, patch=patch.decode()))
        check_result(response, digest, task["edit"])
        return response


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("request", "dispatch", "work"))
    args = parser.parse_args()
    temp = Path(os.environ["RUNNER_TEMP"])
    if args.command == "work":
        work()
    elif args.command == "request":
        request(temp / "plan")
    else:
        raw = Path(REQUEST + ".json").read_bytes()
        with open(os.environ["GITHUB_OUTPUT"], "a") as outputs:
            try:
                answer, patch = dispatch(raw, os.environ["CODEX_WORKER_REPO"])
            except Stale:
                print("stale=true", file=outputs)
                return
            if json.loads(raw)["edit"]:
                (temp / "change.patch").write_bytes(patch)
            print("answer=" + answer, file=outputs)


if __name__ == "__main__":
    main()

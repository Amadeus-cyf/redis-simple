"""Two job entry points. The trusted plan determines every destination."""

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import time

import loop_paths

loop_paths.include(loop_paths.RESEARCH, loop_paths.REVIEW, loop_paths.PROJECT)
import agent_evidence
import codex_implement
import codex_review
import coordinator
from gh_rest import Rest
import model_quota
import review_loop


def fingerprint(folder):
    """Bind the publisher to Decide's artifacts, including the upstream input."""
    digest = hashlib.sha256()
    for name in ("plan.json", "decision.json", "upstream.json", "brief.md"):
        path = folder / name
        if path.exists():
            digest.update(name.encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def slot_available(rest, plan):
    """Recheck the shared cap under the desktop queue, after both Decides.

    A request artifact reserves the slot until Record writes its outcome.
    A queued plan must defer even if the earlier job has left the queue
    but its publisher or Record is still running.
    """
    now = datetime.datetime.fromtimestamp(time.time(), datetime.timezone.utc)
    if not coordinator.same_day(plan, now):
        return False
    limit = plan["codex_limit"]
    requests = rest.get_all(f"repos/{coordinator.REPOSITORY}/actions/artifacts"
                            "?name=desktop-request", key="artifacts")
    issued = set()
    for item in requests:
        run = item.get("workflow_run") or {}
        if (item["name"] == "desktop-request" and run.get("head_branch") == "main"
                and run.get("head_repository_id") == int(os.environ["GITHUB_REPOSITORY_ID"])
                and coordinator.same_day({"time": item["created_at"]}, now)):
            issued.add(run["id"])
    # An upload at midnight can belong to a plan from the previous day.
    records = [row for row in agent_evidence.run_log(rest) if row.get("provider") == "codex"]
    if issued - {row.get("run") for row in records}:
        return False
    today = [row for row in records if coordinator.same_day(row, now)]
    return model_quota.available(limit, today, plan["key"], issued=issued)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("digest", "prepare", "publish"))
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    expected = fingerprint(args.folder)
    if args.command == "digest":
        print(f"plan_hash={expected}")
        return
    if expected != os.environ["PLAN_HASH"]:
        raise ValueError("plan changed after Decide")
    plan, step = (json.loads((args.folder / name).read_text())
                  for name in ("plan.json", "decision.json"))
    if (os.environ["GITHUB_REPOSITORY"] != coordinator.REPOSITORY
            or os.environ["GITHUB_RUN_ATTEMPT"] != "1"
            or plan["provider"] != "codex" or plan["action"] != step["action"]
            or plan["agent"] != coordinator.AGENTS.get(step["action"])
            or not coordinator.in_loop(step, plan.get("loop"))):
        raise ValueError("invalid Codex job")
    implementation = plan["agent"] in coordinator.CODE_AGENTS
    edit = implementation and step["action"] in codex_implement.EDIT
    if args.command == "prepare":
        # A step that moved on before the model starts is no failure: the
        # next run plans again, and Record logs fallback-stale.
        try:
            if time.time() >= plan["claude_reset"]:
                raise codex_review.Stale("Claude quota has reset")
            rest = Rest()
            if not slot_available(rest, plan):
                raise codex_review.Stale("desktop slot no longer available")
            if implementation:
                codex_implement.prepare(rest, plan, step, args.folder)
            else:
                codex_review.prepare(rest, plan, step)
            now = datetime.datetime.fromtimestamp(time.time(), datetime.timezone.utc)
            if not coordinator.same_day(plan, now) or now.timestamp() >= plan["claude_reset"]:
                raise codex_review.Stale("desktop window ended during preparation")
        except codex_review.Stale as stale:
            print(f"::notice::Codex not started: {stale}")
            coordinator.write_output("stale", "true")
            return
        coordinator.write_output("edit", "true" if edit else "false")
        return
    answer = json.loads(os.environ["ANSWER"])
    rest, writer = Rest(), review_loop.Writer()
    if implementation:
        patch = b""
        if edit:
            path = Path(os.environ["RUNNER_TEMP"]) / "proposal/change.patch"
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 512000:
                raise ValueError("invalid proposal")
            patch = path.read_bytes()
        report = codex_implement.publish(rest, writer, plan, step, answer,
                                         args.folder, patch)
    else:
        report = codex_review.publish(rest, writer, plan, step, answer)
    coordinator.write_output("report", json.dumps(report))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Real gains found outside a live run, handed to the live loop.

An evaluation run is isolated: it cannot push or open a pull request, and
its task is not real (main with slowdowns planted on purpose). When its
agent finds a real gain anyway, a change that passes the tests and gains on
its target without undoing the task's plants, the scorer saves it as a
find: an artifact named `finds` holding finds.json and each change's patch.
Nothing else leaves the evaluation.

The coordinator's Decide job, which may read the repository's artifacts,
gathers the recent finds that no ledger line, "Tried and rejected" entry,
or `auto/` pull request names yet (gather), and gives them to the next
implementation run's agent. On a feature turn, untried finds take priority.
Regular performance turns keep the gain order. The agent reports the IDs
it tried, applies the patches to current main, measures them again,
and opens the pull request through every usual gate: CI, the benchmark
judge, the review loop, and the owner's merge.
"""

import datetime
import io
import json
import os
import re
import zipfile

ARTIFACT = "finds"
# The workflows whose runs may hold finds.
WORKFLOWS = ("implementation-eval.yml",)
MAX_AGE = datetime.timedelta(days=30)
MAX_PATCH_BYTES = 256 * 1024
LIMIT = 3
FIELDS = ("id", "workflow_run", "task", "target", "measured_pct", "summary",
          "patch")


def find_id(run, label, task, attempt):
    """A find's name, which the ledger and the pull request repeat."""
    return f"eval-{run}-{label}-{task}-{attempt}"


def write(folder, finds, patches):
    """Saves finds.json and each find's patch into `folder`, the artifact
    the evaluation's workflow uploads."""
    os.makedirs(folder, exist_ok=True)
    for find in finds:
        with open(os.path.join(folder, find["patch"]), "w",
                  encoding="utf-8") as file:
            file.write(patches[find["id"]])
    with open(os.path.join(folder, "finds.json"), "w",
              encoding="utf-8") as file:
        json.dump(finds, file, indent=1)
        file.write("\n")


def valid(find):
    return bool(isinstance(find, dict) and all(k in find for k in FIELDS) and
            re.fullmatch(r"eval-[\w.-]+", str(find["id"])) and
            re.fullmatch(r"[\w.-]+\.diff", str(find["patch"])) and
            isinstance(find["measured_pct"], (int, float)))


def changed_paths(patch):
    return re.findall(r"^\+\+\+ b/(\S+)$", patch, re.MULTILINE)


def read_artifact(data):
    """[(find, patch)] from a `finds` artifact's zip archive; a malformed
    entry is skipped."""
    found = []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
        if "finds.json" not in names:
            return []
        for find in json.loads(archive.read("finds.json")):
            if not valid(find) or find["patch"] not in names:
                continue
            info = archive.getinfo(find["patch"])
            if info.file_size > MAX_PATCH_BYTES:
                continue
            found.append((find, archive.read(info).decode("utf-8",
                                                          "replace")))
    return found


def gather(rest, repository, now, taken, protected, limit=LIMIT, *,
           attempted=()):
    """[(find, patch)]: the finds of the last MAX_AGE's successful runs,
    untried first when given attempts, then by gain. Leave out one whose
    id `taken` (the notes and the `auto/` pull requests' text) names, and one
    whose patch touches what `protected` (coordinator.protected_paths)
    guards. Skip unreadable artifacts so a find cannot fail a run."""
    found = {}
    for workflow in WORKFLOWS:
        try:
            runs = rest.get(f"repos/{repository}/actions/workflows/{workflow}"
                            "/runs?status=success&per_page=20")["workflow_runs"]
        except Exception:  # noqa: BLE001: any failure means no finds.
            continue
        for run in runs:
            try:
                created = datetime.datetime.fromisoformat(
                    run["created_at"].replace("Z", "+00:00"))
                if now - created > MAX_AGE:
                    continue
                artifacts = rest.get(f"repos/{repository}/actions/runs/"
                                     f"{run['id']}/artifacts")["artifacts"]
                artifact = next((a for a in artifacts
                                 if a.get("name") == ARTIFACT and
                                 not a.get("expired")), None)
                if artifact is None:
                    continue
                entries = read_artifact(rest.download(
                    f"repos/{repository}/actions/artifacts/"
                    f"{artifact['id']}/zip"))
            except Exception:  # noqa: BLE001: skip a run that cannot be read.
                continue
            for find, patch in entries:
                if (find["id"] in taken or find["id"] in found or
                        protected(changed_paths(patch))):
                    continue
                found[find["id"]] = (find, patch)
    # Prioritize before the cutoff. Otherwise a full list of larger
    # previously tried gains could hide every new one.
    ranked = sorted(found.values(), key=lambda item: (
        item[0]["id"] in attempted, -item[0]["measured_pct"]))
    return ranked[:limit]

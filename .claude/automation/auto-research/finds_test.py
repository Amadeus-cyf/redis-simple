#!/usr/bin/env python3
"""Tests of finds.py. Offline: a fake GitHub API.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import datetime
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import coordinator  # noqa: E402
import finds  # noqa: E402

NOW = datetime.datetime(2026, 12, 18, tzinfo=datetime.timezone.utc)
REPO = "owner/repo"
PATCH = "--- a/server/reply.cpp\n+++ b/server/reply.cpp\n@@ -1 +1 @@\n-a\n+b\n"


def entry(run, task, gain, patch_name=None):
    name = finds.find_id(run, "candidate", task, 1)
    return {"id": name, "workflow_run": run, "task": task,
            "target": "instructions/collections", "measured_pct": gain,
            "summary": "s", "change": "c", "patch": patch_name or
            f"{name}.diff"}


def archive(items, patches):
    with tempfile.TemporaryDirectory() as folder:
        finds.write(folder, items, patches)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as out:
            for name in os.listdir(folder):
                out.write(os.path.join(folder, name), name)
        return buffer.getvalue()


class FakeRest:
    def __init__(self, runs, artifacts, archives):
        self.runs, self.artifacts, self.archives = runs, artifacts, archives

    def get(self, path):
        if "/workflows/" in path:
            return {"workflow_runs": self.runs}
        run = int(path.split("/runs/")[1].split("/")[0])
        if run not in self.artifacts:
            raise OSError("not found")
        return {"artifacts": self.artifacts[run]}

    def download(self, path):
        return self.archives[int(path.split("/artifacts/")[1].split("/")[0])]


class GatherTest(unittest.TestCase):
    def setUp(self):
        fresh, old, broken = 7, 8, 9
        good = entry(fresh, "bulk-reply-copy", 10.7)
        small = entry(fresh, "double-lookup", 3.0)
        taken = entry(fresh, "three-plants", 20.0)
        guarded = entry(fresh, "guarded", 50.0)
        self.items = [good, small, taken, guarded]
        patches = {good["id"]: PATCH, small["id"]: PATCH,
                   taken["id"]: PATCH,
                   guarded["id"]: PATCH.replace(
                       "server/reply.cpp", ".claude/automation/coordinator.py")}
        self.rest = FakeRest(
            runs=[{"id": fresh, "created_at": "2026-12-17T14:00:00Z"},
                  {"id": old, "created_at": "2026-10-01T00:00:00Z"},
                  {"id": broken, "created_at": "2026-12-17T15:00:00Z"}],
            artifacts={fresh: [{"id": 70, "name": "scorecard"},
                               {"id": 71, "name": "finds"}],
                       old: [{"id": 80, "name": "finds"}]},
            archives={71: archive(self.items, patches),
                      80: archive([entry(old, "x", 99.0)], {
                          entry(old, "x", 99.0)["id"]: PATCH})})
        self.taken_text = f"- 2026-12-18 · {taken['id']} · no longer gains"

    def test_the_untaken_recent_unguarded_finds_largest_first(self):
        found = finds.gather(self.rest, REPO, NOW, self.taken_text,
                             coordinator.protected_paths)
        self.assertEqual([f["id"] for f, _ in found],
                         [self.items[0]["id"], self.items[1]["id"]])
        self.assertEqual(found[0][1], PATCH)
        self.assertEqual(len(finds.gather(self.rest, REPO, NOW, "",
                                          coordinator.protected_paths,
                                          limit=1)), 1)

    def test_a_bad_entry_or_artifact_is_skipped(self):
        bad = dict(self.items[0], id="rm -rf /", patch="../x.diff")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as out:
            out.writestr("finds.json", json.dumps([bad, self.items[1]]))
            out.writestr(self.items[1]["patch"], PATCH)
        data = buffer.getvalue()
        self.assertEqual([f["id"] for f, _ in finds.read_artifact(data)],
                         [self.items[1]["id"]])
        self.assertEqual(finds.read_artifact(archive([], {})), [])

        class Down:
            def get(self, path):
                raise OSError("API down")
        self.assertEqual(finds.gather(Down(), REPO, NOW, "",
                                      coordinator.protected_paths), [])


if __name__ == "__main__":
    unittest.main()

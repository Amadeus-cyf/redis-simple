#!/usr/bin/env python3
"""Tests of check_upstream.py, on GitHub responses and command output
recorded on 2026-12-02 (testdata/upstream.json), with a made-up checkout
holding only the lines the script reads. No test reaches the network.

Run with: python3 -m unittest discover -s scripts/automation -p '*_test.py'
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
import check_upstream  # noqa: E402
from next_step_test import FakeRest  # noqa: E402

FILES = {
    "CLAUDE.md": "Keep it aligned with the latest Redis release's `aof.c` "
                 "(8.12 at\n  the time of writing).\n",
    "docs/design.md": "`server/aof/` follows Redis 8.12's `src/aof.c`.\n",
    "scripts/install_llvm.sh": "readonly version=23.1.7\n",
    "CMakeLists.txt": "set(CMAKE_CXX_STANDARD 23)\n",
    ".gitmodules": "".join(
        f'[submodule "third_party/{name}"]\n\tpath = third_party/{name}\n'
        f"\turl = https://github.com/{repository}.git\n"
        for name, repository in (("googletest", "google/googletest"),
                                 ("benchmark", "google/benchmark"),
                                 ("mimalloc", "microsoft/mimalloc"))),
    ".github/workflows/ci.yml": "      - uses: actions/checkout@v7\n"
                                "      - uses: actions/cache@v6\n",
    ".github/workflows/benchmark.yml":
        "      - uses: actions/upload-artifact@v7\n"
        "      - uses: actions/download-artifact@v8\n"
        "      - uses: ./local-action\n",
}


class CheckUpstreamTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(DIRECTORY, "testdata", "upstream.json")) as f:
            recorded = json.load(f)
        self.responses = recorded["responses"]
        self.commands = recorded["commands"]
        self.directory = tempfile.TemporaryDirectory()
        self.root = self.directory.name
        for path, text in FILES.items():
            self.write(path, text)

    def tearDown(self):
        self.directory.cleanup()

    def write(self, path, text):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as file:
            file.write(text)

    def run_command(self, arguments, root):
        self.assertEqual(root, self.root)
        command = " ".join(arguments)
        if command not in self.commands:
            raise subprocess.CalledProcessError(1, arguments)
        return self.commands[command]

    def check(self):
        result = check_upstream.check_all(FakeRest(self.responses), self.root,
                                          self.run_command)
        return result, {item["name"]: item for item in result["items"]}

    def test_recorded(self):
        result, items = self.check()
        self.assertEqual([item["name"] for item in result["behind"]],
                         ["mimalloc"])
        self.assertEqual(items["mimalloc"]["latest"], "v3.7.2")
        self.assertEqual(items["mimalloc"]["current"], "1c84276")
        # googletest's release is tagged off its main branch, which the
        # submodule follows past it.
        self.assertIn("diverged", items["googletest"]["detail"])
        self.assertFalse(items["googletest"]["behind"])
        self.assertFalse(items["benchmark"]["behind"])
        self.assertFalse(items["redis"]["behind"])
        self.assertEqual(items["llvm"]["latest"], "23.1.7")
        # Tags with a suffix, such as v3.1.0-node20, do not count.
        self.assertEqual(items["actions/download-artifact"]["latest"],
                         "v8.0.2")
        self.assertNotIn("./local-action", items)
        self.assertIn("C++23", result["reminders"][0])

    def test_newer_redis_minor(self):
        self.commands["scripts/build_latest_redis.sh --print-version"] = (
            "8.14.1")
        _, items = self.check()
        self.assertTrue(items["redis"]["behind"])
        self.assertIn("redis 8.14", items["redis"]["keywords"])
        self.commands["scripts/build_latest_redis.sh --print-version"] = (
            "8.12.3")
        self.assertFalse(self.check()[1]["redis"]["behind"])

    def test_docs_disagree_on_redis(self):
        self.write("docs/design.md", "follows Redis 8.10's `src/rdb.c`.\n")
        self.assertIn("8.10", self.check()[1]["redis"]["note"])

    def test_older_pins(self):
        self.write("scripts/install_llvm.sh", "readonly version=23.1.6\n")
        self.write(".github/workflows/ci.yml",
                   "      - uses: actions/checkout@v6\n")
        result, items = self.check()
        self.assertTrue(items["llvm"]["behind"])
        self.assertTrue(items["actions/checkout"]["behind"])
        self.assertEqual([item["name"] for item in result["behind"]],
                         ["llvm", "mimalloc", "actions/checkout"])

    def test_submodule_on_a_side_branch_behind_the_release(self):
        compare = self.responses[
            "repos/google/googletest/compare/v1.18.0..."
            "29c6d63146d587e062217a5dfbbbaaedfab04f9e"]
        compare["commits"][-1]["commit"]["committer"]["date"] = (
            "2020-01-01T00:00:00Z")
        self.assertTrue(self.check()[1]["googletest"]["behind"])

    def test_an_item_that_fails_does_not_stop_the_others(self):
        del self.responses["repos/llvm/llvm-project/releases?per_page=100"]
        result, items = self.check()
        self.assertIsNone(items["llvm"]["behind"])
        self.assertIn("llvm", items["llvm"]["error"])
        self.assertEqual([item["name"] for item in result["behind"]],
                         ["mimalloc"])

    def test_drafts_and_prereleases_do_not_count(self):
        releases = self.responses["repos/microsoft/mimalloc/releases"
                                  "?per_page=100"]
        releases.insert(0, {"tag_name": "v3.8.0", "draft": False,
                            "prerelease": True})
        releases.insert(0, {"tag_name": "v3.9.0", "draft": True,
                            "prerelease": False})
        self.assertEqual(self.check()[1]["mimalloc"]["latest"], "v3.7.2")


if __name__ == "__main__":
    unittest.main()

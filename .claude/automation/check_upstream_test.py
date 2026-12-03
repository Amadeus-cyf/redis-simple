#!/usr/bin/env python3
"""Tests of check_upstream.py, on GitHub responses and command output
recorded on 2026-12-02 (testdata/upstream.json), with a made-up checkout
holding only the lines the script reads, and git output recorded on
2026-12-03 (GIT_COMMANDS) for when the API refuses. No test reaches the
network.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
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

GOOGLETEST = "29c6d63146d587e062217a5dfbbbaaedfab04f9e"
BENCHMARK = "a6b4a9f00b36c19af9997d68a1cf6e0b5b3d032c"
MIMALLOC = "1c842769cd1ef35f044f659804806505b58f0b48"


def ls_remote(*tags):
    return "\n".join(f"{index:040x}\trefs/tags/{tag}"
                     for index, tag in enumerate(tags))


def compare_over_git(repository, tag, commit, released, committed):
    """The commands released_after runs, in its scratch repository."""
    return {
        "[scratch] git init --quiet --bare": "",
        f"[scratch] git fetch --quiet --depth=1 https://github.com/"
        f"{repository}.git refs/tags/{tag}:refs/tags/{tag} {commit}": "",
        f"[scratch] git log -1 --format=%ct refs/tags/{tag}": released,
        f"[scratch] git log -1 --format=%ct {commit}": committed,
    }


# What git answered on 2026-12-03, trimmed to a few tags per repository.
GIT_COMMANDS = {
    "git ls-remote --tags --refs https://github.com/llvm/llvm-project.git":
        ls_remote("llvmorg-23.1.6", "llvmorg-23.1.7", "llvmorg-24-init",
                  "llvmorg-24.1.0-rc1"),
    "git ls-remote --tags --refs https://github.com/google/googletest.git":
        ls_remote("v1.17.0", "v1.18.0", "release-1.8.1"),
    "git ls-remote --tags --refs https://github.com/google/benchmark.git":
        ls_remote("v1.9.4", "v1.10.0"),
    "git ls-remote --tags --refs https://github.com/microsoft/mimalloc.git":
        ls_remote("v2.2.7", "v3.7.1", "v3.7.2", "win-m4"),
    "git ls-remote --tags --refs https://github.com/actions/checkout.git":
        ls_remote("v6.1.0", "v7", "v7.0.0", "v7.0.1"),
    "git ls-remote --tags --refs https://github.com/actions/cache.git":
        ls_remote("v6", "v6.0.1"),
    "git ls-remote --tags --refs "
    "https://github.com/actions/upload-artifact.git":
        ls_remote("v7", "v7.0.0"),
    "git ls-remote --tags --refs "
    "https://github.com/actions/download-artifact.git":
        ls_remote("v8", "v8.0.1", "v8.0.2", "v3.1.0-node20"),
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
        command = " ".join(arguments)
        if root != self.root:
            command = f"[scratch] {command}"
        if command not in self.commands:
            raise subprocess.CalledProcessError(1, arguments)
        if isinstance(self.commands[command], Exception):
            raise self.commands[command]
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

    def refuse_api(self, compares):
        """The API refuses every request, as in a cloud run; git answers,
        and each released_after call is served the next of `compares`, or
        fails once they run out."""
        self.responses.clear()
        self.commands.update(GIT_COMMANDS)
        pending = list(compares)
        commands = self.commands

        def run_command(arguments, root):
            if (root != self.root and arguments[:2] == ["git", "init"]
                    and pending):
                commands.update(pending.pop(0))
            return CheckUpstreamTest.run_command(self, arguments, root)
        self.run_command = run_command

    def test_tags_over_git_when_the_api_refuses(self):
        self.refuse_api([
            compare_over_git("google/googletest", "v1.18.0", GOOGLETEST,
                             "1786382357", "1795903834"),
            compare_over_git("google/benchmark", "v1.10.0", BENCHMARK,
                             "1791972522", "1791972522"),
            compare_over_git("microsoft/mimalloc", "v3.7.2", MIMALLOC,
                             "1796086473", "1795553330"),
        ])
        result, items = self.check()
        self.assertEqual([item["name"] for item in result["behind"]],
                         ["mimalloc"])
        self.assertFalse([item for item in result["items"]
                          if item.get("error")])
        # Tags with a suffix, such as rc and init tags, do not count.
        self.assertEqual(items["llvm"]["latest"], "23.1.7")
        self.assertIn("before its archives are out", items["llvm"]["detail"])
        self.assertEqual(items["actions/download-artifact"]["latest"],
                         "v8.0.2")
        # Git cannot tell a release from a tag, so every item read over git
        # says the tag may have no release; only Redis is read otherwise.
        self.assertEqual([item["name"] for item in result["items"]
                          if "may have no published release yet"
                          not in item.get("detail", "")], ["redis"])
        self.assertIn("v3.7.2 is newer than 1c84276",
                      items["mimalloc"]["detail"])
        # googletest's release is on a side branch, older than the commit.
        self.assertFalse(items["googletest"]["behind"])
        # benchmark's commit is the release itself.
        self.assertFalse(items["benchmark"]["behind"])

    def test_newer_tag_over_git(self):
        self.refuse_api([])
        self.write(".gitmodules", "")
        self.write(".github/workflows/ci.yml",
                   "      - uses: actions/checkout@v6\n")
        self.write(".github/workflows/benchmark.yml", "")
        self.write("scripts/install_llvm.sh", "readonly version=23.1.6\n")
        result, _ = self.check()
        self.assertEqual([item["name"] for item in result["behind"]],
                         ["llvm", "actions/checkout"])

    def test_both_the_api_and_git_fail(self):
        self.refuse_api([])
        command = ["git", "ls-remote", "--tags", "--refs",
                   "https://github.com/llvm/llvm-project.git"]
        self.commands[" ".join(command)] = subprocess.CalledProcessError(
            128, command, stderr="fatal: unable to access 'https://github.com"
            "/llvm/llvm-project.git/': Could not resolve host: github.com\n")
        _, items = self.check()
        self.assertIsNone(items["llvm"]["behind"])
        self.assertIn("no fixture", items["llvm"]["error"])
        self.assertIn("git ls-remote failed", items["llvm"]["error"])
        # Git's own reason is kept: it is what tells an unattended run why.
        self.assertIn("Could not resolve host", items["llvm"]["error"])
        # Git never prompts for credentials, so a private or renamed
        # repository fails instead of waiting.
        self.assertEqual(check_upstream.run_command(
            ["sh", "-c", "echo $GIT_TERMINAL_PROMPT"], self.root), "0")
        # A failed comparison over git names both failures as well.
        self.assertIn("comparing over git failed",
                      items["googletest"]["error"])


if __name__ == "__main__":
    unittest.main()

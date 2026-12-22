#!/usr/bin/env python3
"""Tests of check_upstream.py, on GitHub responses and command output
recorded on 2026-12-02 (testdata/upstream.json), with a made-up checkout
holding only the lines the script reads, and tags git listed on 2026-12-03
(GIT_COMMANDS) for when the API refuses. No test reaches the network: the
one that runs git fetches from a repository it makes.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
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
        "[scratch] git init --quiet --object-format=sha1": "",
        f"[scratch] git fetch --quiet --depth=1 https://github.com/"
        f"{repository}.git refs/tags/{tag}:refs/tags/{tag} {commit}": "",
        f"[scratch] git log -1 --format=%ct refs/tags/{tag}": released,
        f"[scratch] git log -1 --format=%ct {commit}": committed,
    }


# Tags git listed on 2026-12-03, a few per repository. The object ids
# (ls_remote's) are made up: the script does not read them. Two tags are
# made up too, llvmorg-24.1.0-rc1 and download-artifact's v9.0.0-node24:
# tags with a suffix that are newer than the release, which must not count.
GIT_COMMANDS = {
    "git ls-remote --tags --refs https://github.com/llvm/llvm-project.git":
        ls_remote("llvmorg-23.1.6", "llvmorg-23.1.7", "llvmorg-24-init",
                  "llvmorg-23.1.0-rc1", "llvmorg-24.1.0-rc1"),
    "git ls-remote --tags --refs https://github.com/google/googletest.git":
        ls_remote("v1.17.0", "v1.18.0", "release-1.8.1"),
    "git ls-remote --tags --refs https://github.com/google/benchmark.git":
        ls_remote("v1.9.4", "v1.10.0"),
    "git ls-remote --tags --refs https://github.com/microsoft/mimalloc.git":
        ls_remote("v2.2.7", "v3.7.1", "v3.7.2", "win-m4"),
    "git ls-remote --tags --refs https://github.com/actions/checkout.git":
        ls_remote("v6.1.0", "v7", "v7.0.0", "v7.0.1"),
    "git ls-remote --tags --refs https://github.com/actions/cache.git":
        ls_remote("v6", "v6.0.0"),
    "git ls-remote --tags --refs "
    "https://github.com/actions/upload-artifact.git":
        ls_remote("v7", "v7.0.0"),
    "git ls-remote --tags --refs "
    "https://github.com/actions/download-artifact.git":
        ls_remote("v8", "v8.0.1", "v8.0.2", "v3.1.0-node20",
                  "v9.0.0-node24"),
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

    def test_a_pinned_action_moves_as_a_pin(self):
        pin = "      - uses: actions/checkout@" + "a" * 40 + "  # v6.0.0\n"
        self.write(".github/workflows/ci.yml", pin)
        item = self.check()[1]["actions/checkout"]
        self.assertEqual((item["current"], item["latest"], item["behind"]),
                         ("v6", "v7.0.1", True))
        # No workflow holds `actions/checkout@v6` to move: writing a tag
        # over the commit would undo the pin.
        self.assertNotIn("actions/checkout@v6", item["how"])
        self.assertIn("to v7.0.1's commit, with `# v7.0.1` as its comment, "
                      "and keep it a pin", item["how"])
        # By its tag in another workflow as well: both are moved.
        self.write(".github/workflows/other.yml",
                   "      - uses: actions/checkout@v6\n")
        how = self.check()[1]["actions/checkout"]["how"]
        self.assertTrue(how.startswith(
            "move every actions/checkout@v6 in .github/workflows, and move "
            "every pin of actions/checkout (`@<commit>  # v6.x.y`)"), how)
        # By its tag only, as before.
        self.write(".github/workflows/ci.yml",
                   "      - uses: actions/checkout@v6\n")
        self.assertEqual(
            self.check()[1]["actions/checkout"]["how"],
            "move every actions/checkout@v6 in .github/workflows")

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
        # Tags with a suffix, such as rc, init, and node24 tags, do not
        # count, even newer than the release.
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

    def test_compare_over_git_when_only_the_compare_is_refused(self):
        del self.responses["repos/microsoft/mimalloc/compare/v3.7.2..."
                           + MIMALLOC]
        self.commands.update(compare_over_git(
            "microsoft/mimalloc", "v3.7.2", MIMALLOC, "1796086473",
            "1795553330"))
        _, items = self.check()
        self.assertTrue(items["mimalloc"]["behind"])
        # The release itself came from the API, so it is a published one.
        self.assertEqual(items["mimalloc"]["detail"], "v3.7.2 is newer than "
                         "1c84276 by commit date, over git")

    def test_items_name_their_repository(self):
        _, items = self.check()
        self.assertEqual(
            {name: item.get("repository") for name, item in items.items()},
            {"redis": None, "llvm": "llvm/llvm-project",
             "googletest": "google/googletest",
             "benchmark": "google/benchmark",
             "mimalloc": "microsoft/mimalloc",
             "actions/checkout": "actions/checkout",
             "actions/cache": "actions/cache",
             "actions/upload-artifact": "actions/upload-artifact",
             "actions/download-artifact": "actions/download-artifact"})

    def test_command_that_cannot_run_or_hangs_stops_only_its_item(self):
        # googletest's release has no date: `git log` printed nothing.
        self.refuse_api([compare_over_git(
            "google/googletest", "v1.18.0", GOOGLETEST, "", "1795903834")])
        ls_remote_of = "git ls-remote --tags --refs https://github.com/{}.git"
        self.commands[ls_remote_of.format("llvm/llvm-project")] = (
            FileNotFoundError(2, "No such file or directory: 'git'"))
        hung = ls_remote_of.format("actions/cache").split()
        # A timeout leaves what the command printed as bytes.
        self.commands[" ".join(hung)] = subprocess.TimeoutExpired(
            hung, check_upstream.TIMEOUT_SECONDS,
            stderr=b"remote: Enumerating objects\n")
        script = "scripts/build_latest_redis.sh --print-version"
        self.commands[script] = subprocess.TimeoutExpired(
            script.split(), check_upstream.TIMEOUT_SECONDS)
        _, items = self.check()
        self.assertIn("git ls-remote failed", items["llvm"]["error"])
        self.assertIn("No such file or directory", items["llvm"]["error"])
        self.assertIn("timed out after 120 seconds",
                      items["actions/cache"]["error"])
        self.assertIn("remote: Enumerating objects",
                      items["actions/cache"]["error"])
        self.assertIn("timed out after 120 seconds", items["redis"]["error"])
        self.assertIn("comparing over git failed",
                      items["googletest"]["error"])
        self.assertIn("invalid literal", items["googletest"]["error"])
        for name in ("llvm", "actions/cache", "redis", "googletest"):
            self.assertIsNone(items[name]["behind"])
        # The others are still checked.
        self.assertEqual(items["actions/checkout"]["latest"], "v7.0.1")
        self.assertNotIn("error", items["actions/checkout"])

    def test_response_the_check_cannot_read_stops_only_its_item(self):
        self.responses["repos/microsoft/mimalloc/releases?per_page=100"] = [
            {"draft": False, "prerelease": False}]
        self.responses["repos/google/benchmark/releases?per_page=100"] = [
            None]

        class NotJson(FakeRest):
            def get(self, path):
                if path.startswith("repos/llvm/"):
                    return json.loads("<html>")
                return super().get(path)

        result = check_upstream.check_all(NotJson(self.responses), self.root,
                                          self.run_command)
        items = {item["name"]: item for item in result["items"]}
        self.assertEqual(items["mimalloc"]["error"], "KeyError: 'tag_name'")
        self.assertIn("JSONDecodeError", items["llvm"]["error"])
        # A list entry that is not an object.
        self.assertIn("AttributeError", items["benchmark"]["error"])
        self.assertEqual([item["name"] for item in result["items"]
                          if item.get("error")],
                         ["llvm", "benchmark", "mimalloc"])

    def test_command_that_does_not_answer_is_stopped(self):
        with unittest.mock.patch.object(check_upstream, "TIMEOUT_SECONDS",
                                        0.2):
            with self.assertRaises(subprocess.TimeoutExpired):
                check_upstream.run_command(["sleep", "30"], self.root)


@unittest.skipUnless(shutil.which("git"), "needs git")
class ReleasedAfterTest(unittest.TestCase):
    """released_after's own git commands, fetching from a repository made
    here: the fixtures above only repeat what the script runs."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.upstream = os.path.join(self.directory.name, "upstream")
        os.mkdir(self.upstream)
        # Only this test's settings: the user's git configuration (signing,
        # hooks, URL rewrites) stays out of it.
        environment = unittest.mock.patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com"})
        environment.start()
        self.addCleanup(environment.stop)
        self.git("init", "--quiet", "--object-format=sha1")
        # A commit that no branch or tag points at can still be fetched,
        # as GitHub allows.
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        url = unittest.mock.patch.object(
            check_upstream, "git_url",
            return_value=f"file://{self.upstream}")
        url.start()
        self.addCleanup(url.stop)

    def git(self, *arguments, date=None):
        dates = ({"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
                 if date else {})
        return subprocess.run(
            ["git", *arguments], cwd=self.upstream, capture_output=True,
            text=True, check=True, env=os.environ | dates).stdout.strip()

    def commit(self, date):
        self.git("commit", "--quiet", "--allow-empty", "-m", "change",
                 date=f"{date}T00:00:00+0000")
        return self.git("rev-parse", "HEAD")

    def released_after(self, tag, commit):
        return check_upstream.released_after(
            check_upstream.run_command, "owner/repository", tag, commit)

    def test_dates_of_the_release_and_the_commit_decide(self):
        first = self.commit("2026-01-01")
        self.git("tag", "v1.0.0")
        second = self.commit("2026-02-01")
        # Releases are often annotated tags: the date is the commit's.
        self.git("tag", "--annotate", "v1.1.0", "-m", "release",
                 date="2026-03-01T00:00:00+0000")
        third = self.commit("2026-04-01")
        self.assertTrue(self.released_after("v1.1.0", first))
        self.assertFalse(self.released_after("v1.1.0", second))
        self.assertFalse(self.released_after("v1.0.0", second))
        # Past every tag, as a submodule that follows a main branch is.
        self.assertFalse(self.released_after("v1.1.0", third))

    def test_users_git_defaults_do_not_decide(self):
        first = self.commit("2026-01-01")
        self.commit("2026-02-01")
        self.git("tag", "v1.1.0")
        # Settings a user may have that a scratch repository would take.
        with unittest.mock.patch.dict(os.environ, {
                "GIT_DEFAULT_HASH": "sha256", "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "safe.bareRepository",
                "GIT_CONFIG_VALUE_0": "explicit"}):
            self.assertTrue(self.released_after("v1.1.0", first))

    def test_missing_tag_or_commit_fails(self):
        commit = self.commit("2026-01-01")
        self.git("tag", "v1.0.0")
        with self.assertRaises(subprocess.CalledProcessError):
            self.released_after("v9.9.9", commit)
        with self.assertRaises(subprocess.CalledProcessError):
            self.released_after("v1.0.0", "0" * 39 + "1")


class PinnedActionTest(unittest.TestCase):
    def test_a_commit_pin_counts_by_its_release_comment(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, ".github", "workflows"))
            with open(os.path.join(root, ".github", "workflows", "a.yml"),
                      "w", encoding="utf-8") as file:
                file.write(
                    "      - uses: actions/checkout@v7\n"
                    "        uses: anthropics/claude-code-action@"
                    + "b" * 40 + "  # v1.0.298\n"
                    # A commit without its release cannot be tracked.
                    "      - uses: other/action@" + "c" * 40 + "\n")
            self.assertEqual(check_upstream.actions_used(root),
                             {"actions/checkout": (7, {"tag"}),
                              "anthropics/claude-code-action": (1, {"pin"})})


if __name__ == "__main__":
    unittest.main()

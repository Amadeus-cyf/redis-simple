#!/usr/bin/env python3
"""Tests of eval_build.py.

Run with: python3 -m unittest discover -s autoloop/redis -p '*_test.py'
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import eval_build


class ReadingTest(unittest.TestCase):
    def test_profile_and_ctest_output(self):
        text = ("workload          instructions\n"
                "pipelined-get        123456789\n"
                "collections             1000\n"
                "callgrind files: /tmp/x\n")
        self.assertEqual(eval_build.parse_profile(text),
                         {"pipelined-get": 123456789, "collections": 1000})
        ctest = ("90% tests passed, 2 tests failed out of 20\n"
                 "The following tests FAILED:\n"
                 "\t  4 - ListpackTest (Failed)\n"
                 "\t 17 - erukv_integration_key (Timeout)\n")
        self.assertEqual(eval_build.ctest_failures(ctest),
                         ["ListpackTest (Failed)",
                          "erukv_integration_key (Timeout)"])


class BuildTest(unittest.TestCase):
    def run_as(self, failing=""):
        """A stand-in for a command's run: which ran, and how it ends."""
        ran = []

        def run(command, tree, log, env=None):
            ran.append((command, env))
            return not failing or failing not in command, "collections 7\n"
        return run, ran

    def test_a_server_counts_with_fixed_seeds(self):
        run, ran = self.run_as()
        self.assertTrue(eval_build.release(run, "tree", "log"))
        self.assertEqual(eval_build.count(
            run, "main", "tree", "log", ["collections", "aof-writes"]),
            {"collections": 7})
        command, env = ran[-1]
        self.assertEqual(command, [
            os.path.join("main", "scripts", "measure", "profile_server.sh"),
            "-w", "collections,aof-writes",
            os.path.join("tree", "build", "release", "erukv")])
        self.assertEqual(env["ERUKV_HASH_SEED"], "1")

    def test_a_commit_from_before_the_rename_builds_under_its_name(self):
        run, ran = self.run_as()
        with tempfile.TemporaryDirectory() as tree:
            Path(tree, "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.21)\n"
                "project(redis_simple LANGUAGES C CXX)\n", encoding="utf-8")
            self.assertTrue(eval_build.release(run, tree, "log"))
            eval_build.count(run, "main", tree, "log", ["collections"])
            with patch.object(eval_build.subprocess, "run") as built:
                server = eval_build.again(Path(tree))
        (configure, _), (build, _), (measure, env) = ran
        self.assertIn("-DREDIS_SIMPLE_HASH_SEED_FROM_ENVIRONMENT=ON",
                      configure)
        self.assertEqual(build[build.index("--target") + 1], "redis_simple")
        self.assertEqual(measure[-1], os.path.join(
            tree, "build", "release", "redis_simple"))
        self.assertEqual(env["REDIS_SIMPLE_HASH_SEED"], "1")
        self.assertIn("redis_simple", built.call_args.args[0])
        self.assertEqual(server.name, "redis_simple")

    def test_what_does_not_build_or_run_counts_nothing(self):
        run, ran = self.run_as("--build")
        self.assertFalse(eval_build.release(run, "tree", "log"))
        self.assertEqual(eval_build.tests(run, "tree", "log"),
                         {"built": False, "failed": []})
        self.assertNotIn("ctest", [command[0] for command, _ in ran])
        run, _ = self.run_as("-w")
        self.assertEqual(eval_build.count(run, "main", "tree", "log", []), {})

    def test_a_failed_suite_without_a_list_is_named(self):
        run, _ = self.run_as("integration")
        self.assertEqual(eval_build.tests(run, "tree", "log"),
                         {"built": True, "failed": ["integration"]})


if __name__ == "__main__":
    unittest.main()

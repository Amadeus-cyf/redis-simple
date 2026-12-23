#!/usr/bin/env python3
"""Tests of models.py.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import contextlib
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import models  # noqa: E402


class ModelsTest(unittest.TestCase):
    def test_the_file_names_a_model(self):
        self.assertRegex(models.live(), r"^claude-[a-z]+(-\d+)+$")

    def test_only_a_plain_model_id_reaches_the_arguments(self):
        # The name goes into claude_args, one argument a line.
        self.assertEqual(models.named('{"claude": "claude-opus-5-6"}'),
                         "claude-opus-5-6")
        for name in ("claude-opus-5-6\n--permission-mode bypassPermissions",
                     "claude-opus-5-6 --x", "opus", "gpt-6", "", None, 5):
            with self.assertRaises(ValueError):
                models.named(json.dumps({"claude": name}))
        for text in ("[]", "{}", "claude"):
            with self.assertRaises(ValueError):
                models.named(text)

    def test_its_title(self):
        self.assertEqual(models.title("claude-opus-5-6"), "Claude Opus 5.6")
        self.assertEqual(models.title("claude-sonnet-6"), "Claude Sonnet 6")

    def test_the_outputs_a_workflow_reads(self):
        def said(*arguments):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(io.StringIO()):
                code = models.main(list(arguments))
            return code, out.getvalue()
        live = models.live()
        self.assertEqual(said("--candidate", ""),
                         (0, f"live={live}\nmodel={live}\n"))
        self.assertEqual(said("--candidate", "claude-opus-9-1"),
                         (0, f"live={live}\nmodel=claude-opus-9-1\n"))
        self.assertEqual(said("--candidate", "x\nlive=y"), (1, ""))


if __name__ == "__main__":
    unittest.main()

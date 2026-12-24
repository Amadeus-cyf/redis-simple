#!/usr/bin/env python3
"""Tests of redis_gaps.py. Offline: no download.

Run with: python3 -m unittest discover -s .claude/automation -p '*_test.py'
"""

import contextlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY, os.path.dirname(DIRECTORY)]
import redis_gaps  # noqa: E402

DEFINITIONS = {
    "get.json": {"GET": {"since": "1.0.0", "group": "string"}},
    "getex.json": {"GETEX": {"since": "6.2.0", "group": "string",
                             "summary": "Returns the string  value\nand "
                             "sets its expiration."}},
    "increx.json": {"INCREX": {"since": "8.8.0", "group": "string"}},
    "lpush.json": {"LPUSH": {"since": "1.0.0", "group": "list"}},
    "lmovem.json": {"LMOVEM": {"since": "8.10.0", "group": "list"}},
    "move.json": {"MOVE": {"since": "1.0.0", "group": "generic"}},
    "del.json": {"DEL": {"since": "1.0.0", "group": "generic"}},
    "xadd.json": {"XADD": {"since": "5.0.0", "group": "stream"}},
    "odd.json": {"ODD": {"group": "list"}},
    # A subcommand names its container and is not a command of its own.
    "client-id.json": {"ID": {"since": "5.0.0", "group": "connection",
                              "container": "CLIENT"}},
}
TABLE = """\
    ReadCommand("GET", string::HandleGet, FixedArity(1), OneKey()),
    WriteCommand("LPUSH", list::HandleLPush, VariableArity(2), OneKey()),
    WriteCommand("DEL", key::HandleDel, VariableArity(1), AllKeys()),
"""


def write_definitions(folder):
    os.makedirs(folder, exist_ok=True)
    for name, data in DEFINITIONS.items():
        with open(os.path.join(folder, name), "w", encoding="utf-8") as file:
            json.dump(data, file)


class GapsTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.commands = os.path.join(self.folder.name, "src", "commands")
        write_definitions(self.commands)
        self.table = os.path.join(self.folder.name, "command.cpp")
        with open(self.table, "w", encoding="utf-8") as file:
            file.write(TABLE)

    def test_the_covered_families_missing_commands_newest_first(self):
        definitions = redis_gaps.definitions_from_folder(self.commands)
        self.assertNotIn("ID", definitions)
        ours = redis_gaps.our_commands(self.table)
        self.assertEqual(ours, {"GET", "LPUSH", "DEL"})
        result = redis_gaps.gaps(definitions, ours)
        self.assertEqual([g["name"] for g in result["gaps"]],
                         ["LMOVEM", "INCREX", "GETEX", "ODD"])
        self.assertEqual(result["families"], ["generic", "list", "string"])
        # A family the server has none of waits for the owner.
        self.assertNotIn("XADD", [g["name"] for g in result["gaps"]])
        self.assertEqual(result["left_out"],
                         [{"name": "MOVE", "reason": redis_gaps.LEFT_OUT[
                             "MOVE"]}])
        self.assertEqual(result["gaps"][2]["summary"],
                         "Returns the string value and sets its expiration.")
        text = redis_gaps.text(dict(result, version="8.12.2"), limit=2)
        self.assertIn("has 3 of its 9 commands", text)
        self.assertIn("newest first: 4.", text)
        self.assertIn("8.10.0   list         LMOVEM", text)
        self.assertIn("... and 2 more", text)
        self.assertIn("Left out: MOVE (one database", text)

    def test_the_areas_that_need_a_design(self):
        definitions = {
            "GET": {"group": "string"}, "LCS": {"group": "string"},
            "PSYNC": {"group": "server"}, "INFO": {"group": "server"},
            "CLUSTER": {"group": "cluster"},
            "TRIMSLOTS": {"group": "server"}, "XADD": {"group": "stream"}}
        # LCS is a feature turn's: its family is covered.
        self.assertEqual(redis_gaps.areas(definitions, {"GET", "INFO"}), {
            "cluster": ["CLUSTER", "TRIMSLOTS"], "replication": ["PSYNC"],
            "stream": ["XADD"]})

    def test_an_archive_is_read_in_memory(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, data in list(DEFINITIONS.items()) + [
                    ("../evil.json", {"X": {}})]:
                raw = json.dumps(data).encode()
                info = tarfile.TarInfo(f"redis-8.12.2/src/commands/{name}")
                info.size = len(raw)
                archive.addfile(info, io.BytesIO(raw))
            readme = b"not a command"
            info = tarfile.TarInfo("redis-8.12.2/src/server.c")
            info.size = len(readme)
            archive.addfile(info, io.BytesIO(readme))
        buffer.seek(0)
        definitions = redis_gaps.definitions_from_archive(buffer)
        self.assertEqual(set(definitions),
                         set(redis_gaps.definitions_from_folder(
                             self.commands)))

    def test_versions_and_the_command_line(self):
        self.assertEqual(redis_gaps.release("8.10.0"), (8, 10, 0))
        self.assertEqual(redis_gaps.release(None), ())
        with self.assertRaises(ValueError):
            redis_gaps.download("latest; rm -rf /")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(redis_gaps.main(
                ["--source", self.folder.name, "--version", "8.12.2",
                 "--json"]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["version"], "8.12.2")
        # The real table: every gap is a command it does not have.
        self.assertTrue(result["gaps"])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(redis_gaps.main(
                ["--source", os.path.join(self.folder.name, "nowhere"),
                 "--version", "8.12.2"]), 1)


if __name__ == "__main__":
    unittest.main()

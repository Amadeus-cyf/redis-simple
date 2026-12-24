"""Tests for the latency placement controls, using saved Linux measurements."""

import json
import lzma
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import calibrate_latency as calibration  # noqa: E402


def control(system="Linux x86_64"):
    source = HERE / "eval/runs/no-change-2026-12-16-1" / f"{system}--cpu.json.xz"
    with lzma.open(source) as file:
        data = json.load(file)
    data["rows"] = [row for row in data["rows"]
                    if row["label"].split(" / ")[0] in calibration.WORKLOADS]
    return data


class PlacementTest(unittest.TestCase):
    def test_only_allowed_cpus_and_skip_thread_siblings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for cpu, package, core in [(0, 0, 1), (3, 0, 2), (5, 0, 2),
                                       (6, -1, -1), (9, 1, 2)]:
                directory = root / f"cpu{cpu}" / "topology"
                directory.mkdir(parents=True)
                (directory / "core_id").write_text(str(core))
                (directory / "physical_package_id").write_text(str(package))
            self.assertEqual(calibration.separate_cpus({9, 5, 3, 6}, root),
                             (3, 9))
            with self.assertRaisesRegex(ValueError, "distinct"):
                calibration.separate_cpus({5, 3, 6}, root)

    def test_only_pinned_runs_use_wrappers(self):
        # Stand in for the Linux taskset command and echo its argument list.
        original = os.environ["PATH"]
        seen = []

        def run(command, *, env, **kwargs):
            self.assertEqual(command[2], command[3])
            self.assertEqual(command[command.index("--rounds") + 1], "5")
            self.assertEqual(command[command.index("--workloads") + 1],
                             "=pipeline 16;=collections, pipeline 16")
            seen.append(command[-1].name)
            if env["PATH"] == original:
                self.assertEqual(command[2], binary)
                return
            for executable, cpu, target in [(command[2], "3", binary),
                                            ("redis-benchmark", "7", client)]:
                result = actual_run([executable, "--save", "", "a b"], env=env,
                                    text=True, check=True, capture_output=True)
                self.assertEqual(result.stdout.splitlines(),
                                 ["--cpu-list", cpu, str(target), "--save",
                                  "", "a b"])

        actual_run = subprocess.run
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            binary, client = root / "server's name", root / "redis-benchmark"
            fake = root / "taskset"
            fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            fake.chmod(0o700)
            original = str(root) + os.pathsep + original
            with mock.patch.dict(os.environ, PATH=original), \
                    mock.patch.object(subprocess, "run", side_effect=run):
                calibration.measure(binary, client, root / "results", 3, 7)
                self.assertEqual(os.environ["PATH"], original)
        self.assertEqual(seen, ["1-default.json", "2-pinned.json",
                                "3-pinned.json", "4-default.json"])


class ScoringTest(unittest.TestCase):
    def test_saved_controls_and_replay(self):
        for system in ("Linux x86_64", "Linux arm64"):
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                machine = {"platform": system, "allowed": [1, 4],
                           "client": 1, "server": 4}
                (root / "machine.json").write_text(json.dumps(machine))
                data = json.dumps(control(system))
                for index, mode in enumerate(calibration.ORDER, 1):
                    (root / f"{index}-{mode}.json").write_text(data)
                lines = calibration.report(root).splitlines()
                self.assertIn(system, lines[0])
                self.assertEqual(sum("latency-p99 | 7 |" in x for x in lines), 4)
                self.assertEqual(lines[-1].split(" | ")[2:],
                                 lines[-5].split(" | ")[2:])

    def test_incomplete_pairs_cannot_look_quieter(self):
        for defect in ("duplicate", "missing", "short", "no histogram", "late"):
            with self.subTest(defect), self.assertRaises(ValueError):
                data = control()
                rows = data["rows"]
                if defect == "duplicate":
                    rows.append(rows[0])
                elif defect == "missing":
                    rows.pop()
                elif defect == "short":
                    rows[0]["runs"]["again"].pop()
                elif defect == "no histogram":
                    sample = next(r for r in rows if "distributions" in r)
                    del sample["distributions"]
                else:
                    data["incomplete"] = ["latency"]
                calibration.score(data, "Linux x86_64")


if __name__ == "__main__":
    unittest.main()

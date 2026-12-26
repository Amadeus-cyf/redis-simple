"""The engine knows its project only through project.py.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import ast
import concurrent.futures
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

import loop_paths

ENGINE = Path(__file__).resolve().parent
PROJECT = Path(loop_paths.PROJECT)
CODEX = Path(loop_paths.CODEX)
SCRIPTS = sorted(path for folder in (ENGINE, CODEX) for path in folder.rglob("*")
                 if path.suffix in (".py", ".sh")
                 and not path.name.endswith("_test.py"))


def imported(path):
    """The modules a script imports, anywhere in it."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (name.name.split(".")[0] for name in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield (node.module or "").split(".")[0]


class BoundaryTest(unittest.TestCase):
    def test_the_engine_imports_only_project_from_the_projects_folder(self):
        others = {path.stem for path in PROJECT.glob("*.py")} - {
            "project", "__init__"}
        self.assertIn("briefs", others)
        for path in SCRIPTS:
            if path.suffix == ".py":
                with self.subTest(path=path.name):
                    self.assertEqual(set(imported(path)) & others, set())

    def test_the_engine_names_neither_the_project_nor_its_owner(self):
        for path in SCRIPTS:
            if path.name == "loop_paths.py":        # where the folder is
                continue
            with self.subTest(path=path.name):
                self.assertNotRegex(path.read_text(encoding="utf-8"),
                                    re.compile("redis|amadeus", re.I))

    def test_every_script_and_test_loads_alone(self):
        # One run of the tests shares its import path, which hides a missing
        # one. An improvement's proof runs a test alone (improve_units.py).
        load = ("import runpy, sys; sys.path[0] = sys.argv[1]; "
                "runpy.run_path(sys.argv[2], run_name='loaded')")
        paths = sorted({*ENGINE.rglob("*.py"), *CODEX.glob("*.py"), *PROJECT.glob("*.py")})
        self.assertGreater(len(paths), 60)

        def alone(path):
            return subprocess.run(
                [sys.executable, "-c", load, str(path.parent), str(path)],
                cwd="/", capture_output=True, text=True, check=False)

        with concurrent.futures.ThreadPoolExecutor(os.cpu_count()) as pool:
            for path, done in zip(paths, pool.map(alone, paths)):
                with self.subTest(path=path.name):
                    self.assertEqual(done.returncode, 0, done.stderr[-300:])


if __name__ == "__main__":
    unittest.main()

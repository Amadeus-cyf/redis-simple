"""The engine knows its project only through project.py.

Run with: python3 -m unittest discover -s autoloop/engine -p '*_test.py'
"""

import ast
import re
import unittest
from pathlib import Path

import loop_paths

ENGINE = Path(__file__).resolve().parent
PROJECT = Path(loop_paths.PROJECT)
SCRIPTS = sorted(path for path in ENGINE.rglob("*")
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


if __name__ == "__main__":
    unittest.main()

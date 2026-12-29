"""Where the engine's scripts are, and the project's beside them."""

from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
RESEARCH = str(HERE / "auto-research")
REVIEW = str(HERE / "review-fix")
IMPROVE = str(HERE / "self-improve")
# What only this project knows. The engine imports project.py from there and
# nothing else, and names the folder nowhere but here (boundary_test.py).
PROJECT_PATH = "autoloop/redis/"        # in the repository
PROJECT = str(HERE.parents[1] / PROJECT_PATH)


def include(*directories):
    """Support direct script execution and unittest discovery from any folder."""
    for directory in reversed(directories):
        if directory not in sys.path:
            sys.path.insert(0, directory)

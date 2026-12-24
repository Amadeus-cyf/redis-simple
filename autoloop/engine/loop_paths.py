"""Where the engine's scripts are, and the project's beside them."""

from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
RESEARCH = str(HERE / "auto-research")
REVIEW = str(HERE / "review-fix")
# What only this project knows: its checks, its tasks and project.py.
PROJECT = str(HERE.parent / "redis")


def include(*directories):
    """Support direct script execution and unittest discovery from either loop."""
    for directory in reversed(directories):
        if directory not in sys.path:
            sys.path.insert(0, directory)

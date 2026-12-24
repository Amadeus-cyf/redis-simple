"""Locations of the two sets of standalone automation scripts."""

from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
RESEARCH = str(HERE / "auto-research")
REVIEW = str(HERE / "review-fix")


def include(*directories):
    """Support direct script execution and unittest discovery from either loop."""
    for directory in reversed(directories):
        if directory not in sys.path:
            sys.path.insert(0, directory)

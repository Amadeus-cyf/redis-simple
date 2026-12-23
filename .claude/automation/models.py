#!/usr/bin/env python3
"""The model the automation runs, named once, in models.json.

The live agents, the model judge and the evaluations' baseline run the
model main's models.json names. A pull request can change it like any
other file; for one of the improve agent's, the evaluations compare the
two models before the review (improve_evals.py). The workflows read it
from here, so a new model needs no workflow edit. The pinned
claude-code-action version stays in the workflows, for the owner.

Usage:
  models.py [--candidate NAME]   prints `live=` and `model=` for a
                                 workflow's outputs: main's model, and
                                 the one to score (main's without NAME)
"""

import argparse
import json
import os
import re
import sys

FILE = ".claude/automation/models.json"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
# A full match, since the name goes into the agents' arguments.
NAME = re.compile(r"claude-[a-z]{2,20}(?:-[0-9]{1,8}){1,3}")


def named(text):
    """The model a models.json names; ValueError when it names none."""
    data = json.loads(text)
    name = data.get("claude") if isinstance(data, dict) else None
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(f"{FILE} names no Claude model")
    return name


def live(root=ROOT):
    """The model the live agents run."""
    with open(os.path.join(root, FILE), encoding="utf-8") as file:
        return named(file.read())


def title(name):
    """`Claude Opus 5.5` for claude-opus-5-5."""
    _, family, *numbers = name.split("-")
    return f"Claude {family.capitalize()} {'.'.join(numbers)}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--candidate", default="")
    name = parser.parse_args(argv).candidate
    if name and not NAME.fullmatch(name):
        print(f"error: {name[:80]!r} is no Claude model id",
              file=sys.stderr)
        return 1
    print(f"live={live()}\nmodel={name or live()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

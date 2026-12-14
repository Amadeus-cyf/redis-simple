#!/usr/bin/env python3
"""Keeps the READMEs scannable: no paragraph or list item over MAX_LINES lines.

A README here is an overview: headings, tables, short bullets, and short
paragraphs. The rules' fine print belongs next to the code (docstrings, the
agents' definitions, the routine's prompt). Docs grew into walls of text
when every change added a sentence to the paragraph about its subject, so
CI's Quality job runs this on every pull request.

Counts the lines of each prose block: a paragraph, or a list item with its
indented continuation lines. Code blocks, tables, headings, and HTML comments
are not prose and are skipped. A block over MAX_LINES lines fails, with its
file and first line.

Usage: scripts/check_docs.py [--max N] [FILE...]
With no FILE, checks every README.md git tracks outside third_party/.
"""

import argparse
import re
import subprocess
import sys

MAX_LINES = 8
_ITEM = re.compile(r"^\s*([-*+]|\d+[.)])\s")


def prose_blocks(text):
    """(first line number, line count) for each prose block of text."""
    blocks = []
    start, count = None, 0
    in_fence, in_comment = False, False

    def close():
        nonlocal start, count
        if count:
            blocks.append((start, count))
        start, count = None, 0

    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            close()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if in_comment or stripped.startswith("<!--"):
            close()
            in_comment = "-->" not in stripped
            continue
        if (not stripped or stripped.startswith(("#", "|")) or
                stripped in ("---", "***")):
            close()
            continue
        if _ITEM.match(line):
            # A list item starts a block of its own. The lines after it,
            # indented or not (Markdown's lazy continuation), are its own
            # until a blank line or the next item.
            close()
            start, count = number, 1
            continue
        if not count:
            start = number
        count += 1
    close()
    return blocks


def tracked_readmes():
    names = subprocess.run(
        ["git", "ls-files", "*README.md"], capture_output=True, text=True,
        check=True).stdout.split()
    return [name for name in names if not name.startswith("third_party/")]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--max", type=int, default=MAX_LINES,
                        help="the most lines a prose block may have")
    parser.add_argument("files", nargs="*",
                        help="Markdown files (default: every README.md)")
    options = parser.parse_args()
    failures = 0
    for path in options.files or tracked_readmes():
        with open(path, encoding="utf-8") as file:
            text = file.read()
        for start, count in prose_blocks(text):
            if count > options.max:
                failures += 1
                print(f"{path}:{start}: a paragraph or list item of {count} "
                      f"lines (at most {options.max}): split it into "
                      "bullets or a table, or move its details next to the "
                      "code")
    if failures:
        print(f"{failures} block(s) too long; see CLAUDE.md, \"Project "
              "Management\", on keeping READMEs scannable.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

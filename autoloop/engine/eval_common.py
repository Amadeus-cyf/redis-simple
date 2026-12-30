"""What the evaluations' scripts share: what they hand to the next step of a
workflow and tell its reader, and whether a commit is one of main's."""

import hashlib
import json
import os
import secrets
import subprocess
from pathlib import Path

# main has the definitions, the model and the public tasks of today, also
# when these scripts are older (eval_hidden.py).
PUBLIC = Path(os.environ.get("HIDDEN_MAIN") or
              Path(__file__).resolve().parents[2]).resolve()


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()
                          ).hexdigest()[:16]


def read(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def of_main(base):
    """Whether a commit is one of main's, which is checked out."""
    return subprocess.run(["git", "merge-base", "--is-ancestor", base,
                           "HEAD"], cwd=PUBLIC, capture_output=True,
                          check=False).returncode == 0


def output(name, value):
    if os.environ.get("GITHUB_OUTPUT"):
        end = f"EOF_{secrets.token_hex(8)}"
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
            file.write(f"{name}<<{end}\n{value}\n{end}\n")


def summary(text):
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a",
                  encoding="utf-8") as file:
            file.write(text + "\n\n")

#!/usr/bin/env python3
"""Lists what this repository tracks that is behind its latest release.

The project stays on the latest releases (CLAUDE.md, and the owner's rule),
so a newer one makes the automation's next step the upgrade:

  redis       the Redis release CLAUDE.md says the code follows, against
              scripts/build_latest_redis.sh --print-version (a new minor)
  llvm        CI's LLVM pin in scripts/install_llvm.sh, against the latest
              LLVM release (any newer version)
  mimalloc, googletest, benchmark
              each submodule's commit, against its latest release: behind
              when the release is not in the commit's history, unless the
              commit is newer (a release tagged on a side branch)
  actions     each GitHub Action's major version in .github/workflows,
              against its latest release's

Releases that are drafts or prereleases, and tags with a suffix, do not
count. The Google C++ style guide's C++ version is a web page, so only a
reminder to read it is printed.

Usage: scripts/automation/check_upstream.py [--json]
Exits 0 whatever it finds; an item it could not check carries "error".
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIRECTORY)
from gh_rest import Rest, RestError  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(DIRECTORY))
STYLE_GUIDE = "https://google.github.io/styleguide/cppguide.html"
_VERSION = re.compile(r"^v?(\d+(?:\.\d+)*)$")
# Words that name each item in a pull request's title or branch, so
# next_step.py can tell an upgrade some open pull request already does.
KEYWORDS = {
    "googletest": ["googletest"],
    "benchmark": ["third_party/benchmark", "google/benchmark",
                  "google benchmark"],
}


def version_key(text):
    return tuple(int(part) for part in text.split("."))


def latest_release(rest, repository, pattern=_VERSION):
    """The highest released version of a repository: (tag, version). The
    newest 100 releases are enough: LLVM has thousands of tags."""
    releases = rest.get(f"repos/{repository}/releases?per_page=100")
    found = []
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        if match := pattern.match(release["tag_name"]):
            found.append((version_key(match[1]), release["tag_name"],
                          match[1]))
    if not found:
        raise RestError(f"{repository} has no release")
    _, tag, version = max(found)
    return tag, version


def run_command(arguments, root):
    return subprocess.run(arguments, cwd=root, capture_output=True,
                          text=True, check=True).stdout.strip()


def read(root, path):
    with open(os.path.join(root, path)) as file:
        return file.read()


def check_redis(rest, root, run):
    text = read(root, "CLAUDE.md")
    match = re.search(r"\((\d+\.\d+) at\s+the\s+time\s+of\s+writing\)", text)
    if not match:
        raise RestError("CLAUDE.md names no Redis release")
    current = match[1]
    latest = run(["scripts/build_latest_redis.sh", "--print-version"], root)
    minor = ".".join(latest.split(".")[:2])
    item = {"name": "redis", "current": current, "latest": latest,
            "behind": version_key(minor) > version_key(current),
            "keywords": [f"redis {minor}", f"redis-{minor.replace('.', '-')}"],
            "how": "the track-redis-release skill"}
    others = set(re.findall(r"Redis (\d+\.\d+)'s", read(root,
                                                       "docs/design.md")))
    if others - {current}:
        item["note"] = (f"docs/design.md names Redis {', '.join(sorted(others))}"
                        f", CLAUDE.md {current}")
    return item


def check_llvm(rest, root, run):
    match = re.search(r"^readonly version=(\S+)$",
                      read(root, "scripts/install_llvm.sh"), re.MULTILINE)
    current = match[1]
    tag, latest = latest_release(rest, "llvm/llvm-project",
                                 re.compile(r"^llvmorg-(\d+\.\d+\.\d+)$"))
    return {"name": "llvm", "current": current, "latest": latest,
            "behind": version_key(latest) > version_key(current),
            "keywords": ["llvm", f"clang {latest.split('.')[0]}"],
            "how": f"bump scripts/install_llvm.sh to {tag}, with both "
                   "archives' SHA-256 from the release's build attestations"}


def submodules(root):
    """(name, path, owner/repo) for each submodule in .gitmodules."""
    found = []
    for block in read(root, ".gitmodules").split("[submodule ")[1:]:
        path = re.search(r"path = (\S+)", block)[1]
        url = re.search(r"url = https://github.com/(\S+?)(?:\.git)?$", block,
                        re.MULTILINE)[1]
        found.append((os.path.basename(path), path, url))
    return found


def check_submodule(rest, root, run, name, path, repository):
    commit = run(["git", "ls-tree", "HEAD", path], root).split()[2]
    tag, _ = latest_release(rest, repository)
    compare = rest.get(f"repos/{repository}/compare/{tag}...{commit}")
    status = compare["status"]
    behind = status in ("behind", "diverged")
    if status == "diverged" and compare.get("commits"):
        # A release tagged on a side branch: the commit is up to date when
        # it is newer than the release.
        released = compare["base_commit"]["commit"]["committer"]["date"]
        head = compare["commits"][-1]["commit"]["committer"]["date"]
        behind = head < released
    return {"name": name, "current": commit[:7], "latest": tag,
            "behind": behind, "keywords": KEYWORDS.get(name, [name]),
            "detail": f"{status} {tag} (ahead {compare.get('ahead_by')}, "
                      f"behind {compare.get('behind_by')})",
            "how": f"move {path} to {tag}"}


def actions_used(root):
    """{owner/repo: major version} for every action the workflows use."""
    used = {}
    for path in sorted(glob.glob(os.path.join(root, ".github/workflows",
                                              "*.yml"))):
        with open(path) as file:
            for match in re.finditer(r"uses: *([\w.-]+/[\w.-]+)@v(\d+)\b",
                                     file.read()):
                used[match[1]] = int(match[2])
    return used


def check_action(rest, repository, major):
    tag, latest = latest_release(rest, repository)
    return {"name": repository, "current": f"v{major}", "latest": tag,
            "behind": version_key(latest)[0] > major,
            "keywords": [repository],
            "how": f"move every {repository}@v{major} in .github/workflows"}


def check_all(rest, root=ROOT, run=run_command):
    checks = [("redis", lambda: check_redis(rest, root, run)),
              ("llvm", lambda: check_llvm(rest, root, run))]
    for name, path, repository in submodules(root):
        checks.append((name, lambda n=name, p=path, r=repository:
                       check_submodule(rest, root, run, n, p, r)))
    for repository, major in actions_used(root).items():
        checks.append((repository, lambda r=repository, m=major:
                       check_action(rest, r, m)))
    items = []
    for name, check in checks:
        try:
            items.append(check())
        except (RestError, subprocess.CalledProcessError, OSError,
                TypeError, IndexError) as error:
            items.append({"name": name, "behind": None,
                          "error": str(error) or type(error).__name__})
    standard = re.search(r"CMAKE_CXX_STANDARD (\d+)",
                         read(root, "CMakeLists.txt"))[1]
    return {"items": items,
            "behind": [item for item in items if item["behind"]],
            "reminders": [f"The project builds as C++{standard}: read the "
                          f"\"C++ Version\" section of {STYLE_GUIDE}, and "
                          "move only once it allows a newer standard."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--json", action="store_true",
                        help="print JSON for next_step.py --upstream")
    arguments = parser.parse_args()
    result = check_all(Rest())
    if arguments.json:
        print(json.dumps(result, indent=1))
        return 0
    for item in result["items"]:
        if item.get("error"):
            print(f"error   {item['name']}: {item['error']}")
            continue
        state = "behind" if item["behind"] else "ok"
        detail = f" ({item['detail']})" if item.get("detail") else ""
        print(f"{state:<7} {item['name']}: {item['current']}, latest "
              f"{item['latest']}{detail}")
        if item.get("note"):
            print(f"        {item['note']}")
    for reminder in result["reminders"]:
        print(f"remind  {reminder}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

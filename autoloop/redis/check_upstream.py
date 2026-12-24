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

A cloud run's `gh` reaches only the repository the run was given, and
refuses the others. When it does, the releases are read as the
repository's tags over git (`git ls-remote`), and a submodule is compared
with its release by the two commits' dates. Git cannot tell a release from
a tag: every tag without a suffix counts, including one upstream never
published as a release (mimalloc's v3.5.4), a draft's, and a prerelease's,
so each item read that way says in its detail that the tag may have no
release yet.

Usage: autoloop/redis/check_upstream.py [--json]
Exits 0 whatever it finds; an item it could not check carries "error". A
git command or `build_latest_redis.sh` that has not answered in
TIMEOUT_SECONDS counts as failed: nothing watches an unattended run. The
`gh api` requests (gh_rest.Rest) are not under this limit.
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import tempfile

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [DIRECTORY,
                os.path.join(os.path.dirname(DIRECTORY), "engine")]
from gh_rest import Rest, RestError  # noqa: E402

ROOT = os.path.abspath(os.path.join(DIRECTORY, "../.."))
STYLE_GUIDE = "https://google.github.io/styleguide/cppguide.html"
TIMEOUT_SECONDS = 120
# The detail of every item whose release was read as a git tag.
FROM_GIT = "from git tags: the tag may have no published release yet"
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


def git_url(repository):
    return f"https://github.com/{repository}.git"


def command_error(error):
    """A failed command's message, with what it printed on stderr (git's
    reason: DNS, a proxy, a repository not found) on the same line."""
    stderr = getattr(error, "stderr", None) or ""
    if isinstance(stderr, bytes):
        # What a timeout leaves, even from a command run in text mode.
        stderr = stderr.decode(errors="replace")
    stderr = " ".join(stderr.split())
    return f"{error} {stderr}" if stderr else str(error)


def error_text(error):
    """An item's "error": the failure, named by its type when the message
    alone (a missing key, a bad index) would not say what went wrong."""
    if isinstance(error, (RestError, subprocess.SubprocessError, OSError)):
        return command_error(error)
    return f"{type(error).__name__}: {error}"


def tags_over_git(run, root, repository):
    """Every tag of a repository, read over git."""
    output = run(["git", "ls-remote", "--tags", "--refs",
                  git_url(repository)], root)
    return [line.split("refs/tags/", 1)[1]
            for line in output.splitlines() if "refs/tags/" in line]


def release_tags(rest, run, root, repository):
    """The tags of a repository's releases, and whether they came from git.
    From the API, the newest 100 releases are enough: LLVM has thousands of
    tags. When the API refuses, every tag is read over git, and the version
    patterns reject only tags with a suffix (rc, init, node20): a tag
    upstream never published as a release, a draft's, or a prerelease's
    still counts."""
    try:
        releases = rest.get(f"repos/{repository}/releases?per_page=100")
    except RestError as api_error:
        try:
            return tags_over_git(run, root, repository), True
        except (subprocess.SubprocessError, OSError) as git_error:
            raise RestError(f"{api_error}; git ls-remote failed: "
                            f"{command_error(git_error)}") from git_error
    return ([release["tag_name"] for release in releases
             if not release.get("draft") and not release.get("prerelease")],
            False)


def latest_release(rest, run, root, repository, pattern=_VERSION):
    """The highest released version of a repository: (tag, version, whether
    it came from git)."""
    tags, from_git = release_tags(rest, run, root, repository)
    found = [(version_key(match[1]), tag, match[1]) for tag in tags
             if (match := pattern.match(tag))]
    if not found:
        raise RestError(f"{repository} has no release")
    _, tag, version = max(found)
    return tag, version, from_git


def released_after(run, repository, tag, commit):
    """Whether a release is newer than a commit, by their commit dates, for
    when GitHub's compare API refuses. Both are fetched, one commit deep,
    into a scratch repository. A release in the commit's history is older
    than it, and one on a side branch is behind only when newer, so the
    dates decide what the compare does. One case differs: a release made
    from a later commit in the same second as the pinned one is not newer
    by date, where the compare says behind.

    The scratch repository is not bare and names its object format, so the
    user's `safe.bareRepository` and `init.defaultObjectFormat` settings
    cannot make the fetch fail."""
    with tempfile.TemporaryDirectory() as scratch:
        run(["git", "init", "--quiet", "--object-format=sha1"], scratch)
        run(["git", "fetch", "--quiet", "--depth=1", git_url(repository),
             f"refs/tags/{tag}:refs/tags/{tag}", commit], scratch)
        released, committed = (
            int(run(["git", "log", "-1", "--format=%ct", ref], scratch))
            for ref in (f"refs/tags/{tag}", commit))
    return released > committed


def run_command(arguments, root):
    """A command's output. Git never prompts for credentials, so a renamed
    or private repository fails instead of waiting for an answer, and a
    command that has not answered in TIMEOUT_SECONDS is stopped."""
    return subprocess.run(arguments, cwd=root, capture_output=True,
                          text=True, check=True, timeout=TIMEOUT_SECONDS,
                          env=os.environ | {"GIT_TERMINAL_PROMPT": "0"}
                          ).stdout.strip()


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
    tag, latest, from_git = latest_release(
        rest, run, root, "llvm/llvm-project",
        re.compile(r"^llvmorg-(\d+\.\d+\.\d+)$"))
    item = {"name": "llvm", "repository": "llvm/llvm-project",
            "current": current, "latest": latest,
            "behind": version_key(latest) > version_key(current),
            "keywords": ["llvm", f"clang {latest.split('.')[0]}"],
            "how": f"bump scripts/install_llvm.sh to {tag}, with both "
                   "archives' SHA-256 from the release's build attestations"}
    if from_git:
        item["detail"] = (f"{FROM_GIT}, and LLVM tags a release before its "
                          "archives are out")
    return item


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
    tag, _, from_git = latest_release(rest, run, root, repository)
    item = {"name": name, "repository": repository,
            "current": commit[:7], "latest": tag,
            "keywords": KEYWORDS.get(name, [name]),
            "how": f"move {path} to {tag}"}
    try:
        compare = rest.get(f"repos/{repository}/compare/{tag}...{commit}")
    except RestError as api_error:
        try:
            behind = released_after(run, repository, tag, commit)
        except (subprocess.SubprocessError, OSError,
                ValueError) as git_error:
            raise RestError(f"{api_error}; comparing over git failed: "
                            f"{command_error(git_error)}") from git_error
        newer = "newer" if behind else "no newer"
        detail = f"{tag} is {newer} than {commit[:7]} by commit date, over git"
    else:
        status = compare["status"]
        behind = status in ("behind", "diverged")
        if status == "diverged" and compare.get("commits"):
            # A release tagged on a side branch: the commit is up to date
            # when it is newer than the release.
            released = compare["base_commit"]["commit"]["committer"]["date"]
            head = compare["commits"][-1]["commit"]["committer"]["date"]
            behind = head < released
        detail = (f"{status} {tag} (ahead {compare.get('ahead_by')}, behind "
                  f"{compare.get('behind_by')})")
    if from_git:
        detail = f"{FROM_GIT}; {detail}"
    return item | {"behind": behind, "detail": detail}


def actions_used(root):
    """{owner/repo: (major version, how the workflows name it)} for every
    action the workflows use. An action is named by its tag (`@v7`), or
    pinned to a commit with its release as a comment
    (`@<sha>  # v1.0.298`), as Dependabot keeps a pin: the second value
    holds "tag", "pin", or both."""
    used = {}
    for path in sorted(glob.glob(os.path.join(root, ".github/workflows",
                                              "*.yml"))):
        with open(path) as file:
            for match in re.finditer(
                    r"uses: *([\w.-]+/[\w.-]+)@(?:v(\d+)\b|[0-9a-f]{40}"
                    r"[ \t]+#[ \t]*v(\d+)\b)", file.read()):
                named = used.get(match[1], (0, frozenset()))[1]
                used[match[1]] = (int(match[2] or match[3]),
                                  named | {"tag" if match[2] else "pin"})
    return used


def check_action(rest, root, run, repository, major, named=("tag",)):
    tag, latest, from_git = latest_release(rest, run, root, repository)
    # A pin moves to the release's commit and stays a pin. Told to move
    # `@v<major>`, which no workflow holds for it, the upgrade would write
    # the tag over the commit and undo what the pin is for.
    how = []
    if "tag" in named:
        how.append(f"move every {repository}@v{major} in .github/workflows")
    if "pin" in named:
        how.append(f"move every pin of {repository} (`@<commit>  # "
                   f"v{major}.x.y`) in .github/workflows to {tag}'s commit, "
                   f"with `# {tag}` as its comment, and keep it a pin")
    item = {"name": repository, "repository": repository,
            "current": f"v{major}", "latest": tag,
            "behind": version_key(latest)[0] > major,
            "keywords": [repository],
            "how": ", and ".join(how)}
    if from_git:
        item["detail"] = FROM_GIT
    return item


def check_all(rest, root=ROOT, run=run_command):
    checks = [("redis", lambda: check_redis(rest, root, run)),
              ("llvm", lambda: check_llvm(rest, root, run))]
    for name, path, repository in submodules(root):
        checks.append((name, lambda n=name, p=path, r=repository:
                       check_submodule(rest, root, run, n, p, r)))
    for repository, (major, named) in actions_used(root).items():
        checks.append((repository, lambda r=repository, m=major, n=named:
                       check_action(rest, root, run, r, m, n)))
    items = []
    for name, check in checks:
        try:
            items.append(check())
        # Whatever stops one item's check: a command that fails or hangs,
        # or a response or output that is not what the check reads (a
        # missing key, a list entry that is not an object). error_text
        # names the type, so a mistake in the script shows there too.
        except Exception as error:
            items.append({"name": name, "behind": None,
                          "error": error_text(error)})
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

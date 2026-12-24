#!/usr/bin/env python3
"""Lists the Redis commands this server lacks, newest first.

The auto-research automation adds missing features from the latest Redis
release by itself, taking turns with performance work (coordinator.py's
`focus`). This finds them: the release's command definitions
(src/commands/*.json in its source) against this server's command table
(server/commands/command.cpp). Only the families the server already covers
count, the owner's choice: a new family (streams, pub/sub, geo, ...) waits
for the owner. Commands that need something this server does not have are
left out, with the reason (LEFT_OUT).

Usage: redis_gaps.py [--source DIR] [--version X.Y.Z] [--limit N] [--json]
                     [--areas]
--areas lists those two kinds by area instead: they need an approved design
first (designs.py).
--source reads a Redis source tree, such as one build_latest_redis.sh made.
Without it, the release's source archive is downloaded and only its command
definitions are read, in memory. The release is the latest stable one
(build_latest_redis.sh --print-version) unless --version names another.
"""

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import urllib.request

DIRECTORY = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(DIRECTORY, "../../.."))
TABLE = os.path.join(ROOT, "server", "commands", "command.cpp")
ARCHIVE = "https://github.com/redis/redis/archive/refs/tags/{version}.tar.gz"
TIMEOUT_SECONDS = 120
# Commands of a covered family that need what this server does not have.
LEFT_OUT = {
    **dict.fromkeys(("MOVE", "SWAPDB"),
                    "one database, as in Redis' cluster mode"),
    **dict.fromkeys(("WAIT", "REPLICAOF", "SLAVEOF", "SYNC", "PSYNC",
                     "REPLCONF", "ROLE", "FAILOVER"), "replication"),
    **dict.fromkeys(("RESTORE-ASKING", "TRIMSLOTS", "SFLUSH"), "cluster"),
    "MIGRATE": "a connection to another server",
    "ACL": "access control lists",
    "MODULE": "modules",
    "DEBUG": "Redis' own test tool",
}


def our_commands(table=TABLE):
    """The command names in this server's table."""
    with open(table, encoding="utf-8") as file:
        return set(re.findall(r'[A-Za-z]+Command\(\s*"([A-Z][A-Z_-]*)"',
                              file.read()))


def definitions_from_folder(folder):
    """{NAME: definition} from a folder of Redis' command JSON files,
    top-level commands only (a subcommand names its `container`)."""
    found = {}
    for name in sorted(os.listdir(folder)):
        if name.endswith(".json"):
            with open(os.path.join(folder, name), encoding="utf-8") as file:
                found.update(top_level(json.load(file)))
    return found


def top_level(data):
    return {name.upper(): definition for name, definition in data.items()
            if isinstance(definition, dict) and "container" not in definition}


def definitions_from_archive(stream):
    """{NAME: definition} from a Redis source archive, read as a stream:
    nothing is written to disk, and only src/commands/*.json is parsed."""
    found = {}
    with tarfile.open(fileobj=stream, mode="r|gz") as archive:
        for member in archive:
            parts = member.name.split("/")
            if (member.isfile() and len(parts) == 4 and
                    parts[1:3] == ["src", "commands"] and
                    parts[3].endswith(".json")):
                found.update(top_level(json.load(archive.extractfile(member))))
    return found


def latest_version(root=ROOT):
    result = subprocess.run(
        [os.path.join(root, "scripts", "build_latest_redis.sh"),
         "--print-version"], capture_output=True, text=True, check=True,
        timeout=TIMEOUT_SECONDS)
    return result.stdout.strip().splitlines()[-1]


def download(version):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(f"not a release version: {version!r}")
    with urllib.request.urlopen(ARCHIVE.format(version=version),
                                timeout=TIMEOUT_SECONDS) as response:
        return definitions_from_archive(io.BytesIO(response.read()))


def release(since):
    """A `since` field as a sortable tuple; unknown sorts last."""
    if isinstance(since, str) and re.fullmatch(r"\d+(\.\d+)*", since):
        return tuple(int(part) for part in since.split("."))
    return ()


def gaps(definitions, ours):
    """What the server lacks: the missing commands of the families it
    covers, newest first, and those left out, with why."""
    covered = {definitions[n].get("group") for n in ours if n in definitions}
    missing, left_out = [], []
    for name, definition in definitions.items():
        if name in ours or definition.get("group") not in covered:
            continue
        if name in LEFT_OUT:
            left_out.append({"name": name, "reason": LEFT_OUT[name]})
            continue
        missing.append({"name": name, "since": definition.get("since", ""),
                        "group": definition.get("group"),
                        "summary": " ".join(str(definition.get(
                            "summary", "")).split())})
    missing.sort(key=lambda g: (tuple(-p for p in release(g["since"])) or
                                (1,), g["group"], g["name"]))
    return {"ours": len(ours), "redis": len(definitions),
            "families": sorted(covered), "gaps": missing,
            "left_out": sorted(left_out, key=lambda g: g["name"])}


def areas(definitions, ours):
    """{area: [missing commands]} of what no feature turn may add by
    itself: the families the server does not cover, and what the commands
    left out need. A design may (designs.py)."""
    covered = {definitions[n].get("group") for n in ours if n in definitions}
    found = {}
    for name, definition in sorted(definitions.items()):
        if name in ours:
            continue
        group = definition.get("group")
        area = LEFT_OUT.get(name) or (group if group not in covered else None)
        if area:
            found.setdefault(area, []).append(name)
    return found


def text(result, limit=None):
    shown = result["gaps"][:limit] if limit else result["gaps"]
    lines = [f"Redis {result['version']}: this server has {result['ours']} "
             f"of its {result['redis']} commands. Missing in the families it "
             f"covers ({', '.join(result['families'])}), newest first: "
             f"{len(result['gaps'])}."]
    for gap in shown:
        lines.append(f"  {gap['since']:<8} {gap['group']:<12} "
                     f"{gap['name']:<16} {gap['summary'][:90]}")
    if len(shown) < len(result["gaps"]):
        lines.append(f"  ... and {len(result['gaps']) - len(shown)} more")
    if result["left_out"]:
        lines.append("Left out: " + "; ".join(
            f"{g['name']} ({g['reason']})" for g in result["left_out"]))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--source", help="a Redis source tree")
    parser.add_argument("--version", help="the release (default: latest)")
    parser.add_argument("--limit", type=int, help="list only the first N")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--areas", action="store_true",
                        help="list the areas that need a design first")
    arguments = parser.parse_args(argv)
    try:
        version = arguments.version or latest_version()
        if arguments.source:
            definitions = definitions_from_folder(
                os.path.join(arguments.source, "src", "commands"))
        else:
            definitions = download(version)
        if not definitions:
            raise ValueError("no command definitions found")
        result = dict(gaps(definitions, our_commands()), version=version,
                      areas=areas(definitions, our_commands()))
    except (OSError, ValueError, subprocess.SubprocessError,
            tarfile.TarError) as error:
        print(f"redis_gaps.py: {error}", file=sys.stderr)
        return 1
    if arguments.json:
        print(json.dumps(result, indent=1))
    elif arguments.areas:
        for area, names in result["areas"].items():
            print(f"{area} ({len(names)}): {', '.join(names)}")
    else:
        print(text(result, arguments.limit))
    return 0


if __name__ == "__main__":
    sys.exit(main())

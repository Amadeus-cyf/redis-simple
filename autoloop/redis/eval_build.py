"""How the evaluations build, measure and test this server. `run(command,
folder, log, env=None)` gives (whether it passed, its output)."""

import os
import re
import subprocess

# The container that builds and runs the server of an edit task.
IMAGE = "redis-simple-edit-check"
DOCKERFILE = """\
FROM ubuntu:26.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install \\
    -y --no-install-recommends build-essential cmake python3
"""
# profile_server.sh's workloads.
WORKLOADS = ("small-mix", "pipelined-get", "unpipelined", "large-values",
             "mid-values", "collections", "aof-writes", "key-expiry",
             "rdb-save-load", "aof-load", "list-edits", "held-out")
SERVER = "redis_simple"          # the target, and its binary's name


def jobs():
    return str(os.cpu_count() or 2)


def release(run, tree, log):
    """Builds the server as it is measured, and whether it did."""
    return (run(["cmake", "--preset", "release",
                 "-DREDIS_SIMPLE_HASH_SEED_FROM_ENVIRONMENT=ON"],
                tree, log)[0] and
            run(["cmake", "--build", "--preset", "release", "--target",
                 SERVER, "--parallel", jobs()], tree, log)[0])


def count(run, scripts, tree, log, workloads):
    """{workload: instructions} of release()'s server in `tree`, measured by
    the scripts of the checkout `scripts`."""
    done, output = run(
        [os.path.join(scripts, "scripts", "measure", "profile_server.sh"),
         "-w", ",".join(workloads),
         os.path.join(tree, "build", "release", SERVER)], tree, log,
        env=dict(os.environ, REDIS_SIMPLE_HASH_SEED="1", MEASURE_SEED="1",
                 HELD_OUT_SEED="1"))
    return parse_profile(output) if done else {}


def tests(run, tree, log):
    """Whether the debug build works, and the tests that fail on it."""
    found = {"built": (run(["cmake", "--preset", "debug"], tree, log)[0] and
                       run(["cmake", "--build", "--preset", "debug",
                            "--parallel", jobs()], tree, log)[0]),
             "failed": []}
    if found["built"]:
        for label in ("unit", "integration"):
            passed, output = run(["ctest", "--preset", "debug", "-L", label,
                                  "--output-on-failure", "-j", jobs()],
                                 tree, log)
            if not passed:
                found["failed"] += ctest_failures(output) or [label]
    return found


def again(source):
    """Builds the server in a configured checkout, and its path."""
    subprocess.run(["cmake", "--build", source / "build", "--target", SERVER,
                    "-j", "8"], check=True, stdout=subprocess.DEVNULL)
    return source / "build" / SERVER


def parse_profile(text):
    """{workload: instructions} from profile_server.sh's one-build table."""
    counts = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] in WORKLOADS and \
                fields[1].isdigit():
            counts[fields[0]] = int(fields[1])
    return counts


def ctest_failures(text):
    """The tests ctest lists under "The following tests FAILED"."""
    failed, listing = [], False
    for line in text.splitlines():
        if "The following tests FAILED" in line:
            listing = True
        elif listing and re.match(r"\s+\d+ - ", line):
            failed.append(line.split(" - ", 1)[1].strip())
    return failed

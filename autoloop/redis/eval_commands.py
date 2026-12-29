"""Replay wire-level Redis command cases against a disposable server.

In edit-eval's grader the server is code a model wrote, so it must not see
the replies it should give. Three containers without a network
(eval_edits.replies): one builds it (`build`), one runs it, and one that it
shares only its loopback with sends the commands (`check`).
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

# How the container ends when it has an answer. Any other status is its own
# failure, and says nothing of the files.
FAILED = 42
UNCONFIGURED = 43
PORT = 6379
MAX_SERVER = 1 << 28  # bytes


def server_name(source):
    """The server's target and binary in a checkout: its CMake project's
    name. Tasks on commits from before the rename say redis_simple."""
    try:
        text = Path(source, "CMakeLists.txt").read_text(encoding="utf-8")
    except OSError:
        text = ""
    found = re.search(r"^project\((\w+)", text, re.MULTILINE)
    return found[1] if found else "erukv"


@contextmanager
def server(binary):
    with tempfile.TemporaryDirectory() as directory:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            address = probe.getsockname()
        proc = subprocess.Popen([str(binary.resolve()), "--bind", address[0],
                                 "--port", str(address[1])], cwd=directory,
                                env={"PATH": os.defpath}, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if proc.poll() is not None:
                    raise ValueError("server exited during startup")
                try:
                    connection = socket.create_connection(address, timeout=3)
                    break
                except ConnectionRefusedError:
                    time.sleep(0.05)
            else:
                raise ValueError("server did not start")
            with connection:
                yield connection
        finally:
            proc.kill()
            proc.wait()


def frame(*args):
    parts = [b"*%d\r\n" % len(args)]
    for arg in args:
        parts.extend([b"$%d\r\n" % len(arg), arg, b"\r\n"])
    return b"".join(parts)


def request(connection, *commands):
    # A PING ends each step, whatever its replies' shape, such as HELLO's
    # map. A step that opens a transaction also closes it.
    connection.sendall(b"".join(frame(*command) for command in commands) +
                       frame(b"PING"))
    result = bytearray()
    while not result.endswith(b"+PONG\r\n"):
        chunk = connection.recv(4096)
        if not chunk or len(result) > 65536:
            raise ValueError("invalid reply")
        result.extend(chunk)
    return bytes(result[:-7])


def compare(connection, steps):
    """Sends each step on one connection and compares its reply. `send` is
    one command, or several whose replies come together. A task's text
    stands for bytes: "\\u0000" is one byte, 0."""
    for step in steps:
        sent = step["send"]
        commands = [sent] if isinstance(sent[0], str) else sent
        reply = request(connection, *(
            [part.encode("latin-1") for part in command]
            for command in commands))
        wanted = {key: step[key].encode("latin-1")
                  for key in ("is", "starts", "has") if key in step}
        if not (reply == wanted.get("is", reply) and
                reply.startswith(wanted.get("starts", b"")) and
                wanted.get("has", b"") in reply):
            raise ValueError(f"{sent} got {reply!r}")


def check(binary, steps):
    """The same on a server it starts itself: only for code you trust."""
    with server(binary) as connection:
        compare(connection, steps)


def reach(address, tries=200):
    """A connection to a server that another container starts."""
    for _ in range(tries):
        try:
            return socket.create_connection(address, timeout=3)
        except OSError:
            time.sleep(0.05)
    raise ValueError("server did not start")


def build(folder=Path("/tmp/build"), source="/source"):
    """Builds `source` in `folder` and writes the server to stdout. One over
    MAX_SERVER is the code's failure."""
    target = server_name(source)
    try:
        subprocess.run(["cmake", "-S", source, "-B", folder,
                        "-DCMAKE_BUILD_TYPE=Debug",
                        "-DCMAKE_CXX_FLAGS_DEBUG=-O0 -g0",
                        f"-D{target.upper()}_USE_MIMALLOC=OFF"],
                       check=True, timeout=120, stdout=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return UNCONFIGURED
    try:
        subprocess.run(["cmake", "--build", folder, "--target",
                        target, "-j", "3"], check=True, timeout=900,
                       stdout=subprocess.DEVNULL)
        with open(folder / target, "rb") as file:
            if os.fstat(file.fileno()).st_size > MAX_SERVER:
                return FAILED
            shutil.copyfileobj(file, sys.stdout.buffer)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            OSError):
        return FAILED
    return 0


def main(action, *arguments):
    """A container's entry point: 0 when it built, or when every reply is
    right, else FAILED or UNCONFIGURED."""
    if action == "build":
        return build()
    steps = json.loads(Path(arguments[0]).read_text())
    try:
        with reach(("127.0.0.1", PORT)) as connection:
            compare(connection, steps)
    except (ValueError, OSError):
        return FAILED
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))

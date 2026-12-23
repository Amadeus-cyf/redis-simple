"""Replay wire-level Redis command cases against a disposable server."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import socket
import subprocess
import tempfile
import time

# How the container ends when it has an answer. Any other status is its own
# failure, and says nothing of the files.
FAILED = 42
UNCONFIGURED = 43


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


def check(binary, steps):
    """Sends each step on one connection and compares its reply. `send` is
    one command, or several whose replies come together. A task's text
    stands for bytes: "\\u0000" is one byte, 0."""
    with server(binary) as connection:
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


def main(steps):
    """Container entry point. Only the exit status reaches the scoring job."""
    build = Path("/tmp/build")
    try:
        subprocess.run(["cmake", "-S", "/source", "-B", build, "-DCMAKE_BUILD_TYPE=Debug",
                        "-DCMAKE_CXX_FLAGS_DEBUG=-O0 -g0", "-DREDIS_SIMPLE_USE_MIMALLOC=OFF"],
                       check=True, timeout=120)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        print(error, file=sys.stderr)
        return UNCONFIGURED
    try:
        subprocess.run(["cmake", "--build", build, "--target", "redis_simple",
                        "-j", "3"], check=True, timeout=900)
        check(build / "redis_simple", steps)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError,
            OSError) as error:
        print(error, file=sys.stderr)
        return FAILED
    return 0


if __name__ == "__main__":
    raise SystemExit(main(json.loads(Path(sys.argv[1]).read_text())))

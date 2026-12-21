"""Replay wire-level Redis command cases against a disposable server."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import socket
import subprocess
import tempfile
import time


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


def request(connection, *args):
    # A PING terminates each fixed case, including the variable HELLO map.
    connection.sendall(frame(*args) + frame(b"PING"))
    result = bytearray()
    while not result.endswith(b"+PONG\r\n"):
        chunk = connection.recv(4096)
        if not chunk or len(result) > 65536:
            raise ValueError("invalid reply")
        result.extend(chunk)
    return bytes(result[:-7])


def check(binary, task):
    with server(binary) as connection:
        def expect(expected, *args):
            if request(connection, *args) != expected:
                raise ValueError(f"{args[0].decode()} reply mismatch")

        expect(b"+OK\r\n", b"SET", b"v", b"a\x00b")
        expect(b":1\r\n", b"RPUSH", b"list", b"x")
        expect(b"+OK\r\n", b"SET", b"empty", b"")
        expect(b"+OK\r\n", b"SET", b"int", b"-120")
        for protocol, null in ((2, b"$-1\r\n"), (3, b"_\r\n")):
            if protocol == 3 and b"proto\r\n:3\r\n" not in request(connection, b"HELLO", b"3"):
                raise ValueError("could not select RESP3")
            expect(b"*5\r\n" + null + b"$3\r\na\x00b\r\n" + null + b"$0\r\n\r\n" + null,
                   b"MGET", b"absent", b"v", b"list", b"empty", b"absent")
            if task == "strlen":
                for key, count in ((b"absent", 0), (b"v", 3), (b"empty", 0), (b"int", 4)):
                    expect(b":%d\r\n" % count, b"STRLEN", key)
                expect(b":0\r\n", b"EXISTS", b"absent")
                expect(b"$3\r\na\x00b\r\n", b"GET", b"v")
                for args in ((), (b"v", b"other")):
                    if not request(connection, b"STRLEN", *args).startswith(b"-ERR wrong number"):
                        raise ValueError("STRLEN arity")
                if not request(connection, b"STRLEN", b"list").startswith(b"-WRONGTYPE "):
                    raise ValueError("STRLEN wrong type")


def main(task):
    """Container entry point. Only the exit status reaches the scoring job."""
    build = Path("/tmp/build")
    subprocess.run(["cmake", "-S", "/source", "-B", build, "-DCMAKE_BUILD_TYPE=Debug",
                    "-DCMAKE_CXX_FLAGS_DEBUG=-O0 -g0", "-DREDIS_SIMPLE_USE_MIMALLOC=OFF"],
                   check=True, timeout=120)
    try:
        subprocess.run(["cmake", "--build", build, "--target", "redis_simple",
                        "-j", "3"], check=True, timeout=900)
        check(build / "redis_simple", task)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError,
            ConnectionError, TimeoutError) as error:
        print(error, file=sys.stderr)
        return 42
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))

"""Real Python child processes for the process-death tests, forked from a warm parent.

The crash tests start `python -c SCRIPT`, let the child die by `os._exit` at a durable boundary
and check what the parent recovers. A fresh interpreter spent about 4 of the 5 seconds of such a
test importing aiogram, aiohttp, pydantic and SQLAlchemy (measured 3.12.2026); nothing in the
tests waited or slept. Here one server process per test process imports those third-party
packages once, without importing shop_bot, and forks a child for every run. The child is still a
separate process with its own PID, memory, file descriptors and database connections: it gets
the environment, arguments and working directory of the run, imports shop_bot itself as a fresh
interpreter would, and dies by `os._exit` at the same place.

`run` has the signature of `subprocess.run([sys.executable, "-c", script, *args], ...)` with
captured output. Without `os.fork` (Windows) it is exactly that call.
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

PRELOAD = (
    "aiogram",
    "aiogram.client.bot",
    "aiogram.fsm.storage.base",
    "aiogram.methods",
    "aiogram.types",
    "httpx",
    "pydantic",
    "pydantic_settings",
    "sqlalchemy",
    "sqlalchemy.orm",
)
"""Third-party packages the server imports before it forks; nothing of the repository."""

SERVER = r"""
import builtins, importlib, json, os, select, signal, sys, time, traceback, types

for name in sys.argv[1].split(","):
    importlib.import_module(name)


def child(request):
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    for fd, path in ((1, request["stdout"]), (2, request["stderr"])):
        os.dup2(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), fd)
    os.chdir(request["cwd"])
    os.environ.clear()
    os.environ.update(request["env"])
    sys.argv = ["-c", *request["args"]]
    main = types.ModuleType("__main__")
    main.__builtins__ = builtins
    sys.modules["__main__"] = main
    status = 0
    try:
        exec(compile(request["script"], "<string>", "exec"), main.__dict__)
    except SystemExit as stop:
        if stop.code is None or isinstance(stop.code, int):
            status = stop.code or 0
        else:
            print(stop.code, file=sys.stderr)
            status = 1
    except BaseException:
        traceback.print_exc()
        status = 1
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(status)


def wait(pid, timeout):
    try:
        handle = os.pidfd_open(pid)
    except (AttributeError, OSError):
        handle = None
    try:
        return reap(pid, handle, time.monotonic() + timeout)
    finally:
        if handle is not None:
            os.close(handle)


def reap(pid, handle, deadline):
    while True:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status), False
        left = deadline - time.monotonic()
        if left <= 0:
            os.kill(pid, signal.SIGKILL)
            return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), True
        if handle is None:
            time.sleep(min(left, 0.005))
        else:
            select.select([handle], [], [], left)


for line in sys.stdin:
    request = json.loads(line)
    pid = os.fork()
    if pid == 0:
        child(request)
    code, timed_out = wait(pid, request["timeout"])
    sys.stdout.write(json.dumps({"returncode": code, "timed_out": timed_out}) + "\n")
    sys.stdout.flush()
"""

_lock = threading.Lock()
_server: subprocess.Popen | None = None


def _start() -> subprocess.Popen:
    global _server
    if _server is None or _server.poll() is not None:
        _server = subprocess.Popen(
            [sys.executable, "-c", SERVER, ",".join(PRELOAD)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        atexit.register(_server.stdin.close)
    return _server


def run(
    script: str, *args: str, env: dict[str, str] | None = None, timeout: float = 30
) -> subprocess.CompletedProcess:
    """`python -c script *args` in a real child process, output captured as bytes."""
    command = [sys.executable, "-c", script, *args]
    if not hasattr(os, "fork"):
        return subprocess.run(command, env=env, capture_output=True, timeout=timeout)
    with tempfile.TemporaryDirectory(prefix="forked-") as directory, _lock:
        out, err = Path(directory, "stdout"), Path(directory, "stderr")
        request = dict(
            script=script,
            args=list(args),
            env=dict(os.environ if env is None else env),
            cwd=os.getcwd(),
            stdout=str(out),
            stderr=str(err),
            timeout=timeout,
        )
        server = _start()
        server.stdin.write(json.dumps(request) + "\n")
        server.stdin.flush()
        reply = server.stdout.readline()
        if not reply:
            raise RuntimeError("the fork server of tests/forked.py died")
        result = json.loads(reply)
        stdout, stderr = out.read_bytes(), err.read_bytes()
    if result["timed_out"]:
        raise subprocess.TimeoutExpired(command, timeout, stdout, stderr)
    return subprocess.CompletedProcess(command, result["returncode"], stdout, stderr)

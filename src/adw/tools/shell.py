"""Allow-listed command execution inside a Worker worktree (no shell, argv only).

Commands run either directly on the host or, with ``tools.sandbox.kind: docker``, in a throw-away
container that sees only the worktree.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import signal
import subprocess
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from adw.config import SANDBOX_NONE, SECRET_HINTS, SandboxConfig
from adw.tools.base import Tool, ToolDenied, schema

log = logging.getLogger(__name__)
_FORBIDDEN_CHARS = set(";|&$`<>\n")
# Variables removed from the environment of Worker commands, the final checks and the docker CLI. The first words
# are the ones a dashboard-stored secret must contain (adw.config.SECRET_HINTS, so every stored value is removed);
# the others catch credentials commonly found in a developer's shell (GOOGLE_APPLICATION_CREDENTIALS, *_PASSWD,
# *_PRIVATE_*, SSH_AUTH_SOCK, *_AUTH*). With tools.sandbox.kind: none this is a courtesy filter only: a command
# runs as the same user and can read this process's environment from /proc (docs/design/07-security-cost.md).
SCRUB_WORDS = SECRET_HINTS + ("CREDENTIAL", "PASSWD", "PRIVATE", "AUTH")
SCRUB_NAMES = frozenset({"KUBECONFIG", "DATABASE_URL"})
CONTAINER_WORKDIR = "/work"
# Command output kept in memory: the head and the tail (the checks report uses the tail, the tool result the
# head); a test run that logs gigabytes no longer grows the process, and the reader keeps draining the pipe.
OUTPUT_KEEP = 512 * 1024
TIMEOUT_EXIT_CODE = 124  # the exit code reported for a command that ran out of time, as timeout(1) does
_READ_CHUNK = 64 * 1024  # bytes read from a command's output at a time
_PIPE_GRACE = 5  # seconds the output pipe of a finished command gets to reach EOF, and again to close
_CONTAINER_HOME = "/tmp"  # HOME inside the container
_CONTAINER_HARDENING = ("--cap-drop", "ALL", "--security-opt", "no-new-privileges")
_CONTAINER_PREFIX = "adw-"  # start of the name of every container the runtime starts
_CONTAINER_ID_LENGTH = 12  # hex characters of the random part of a container's name
_REMOVE_TIMEOUT = 30  # seconds ``docker rm -f`` may take

CommandRunner = Callable[[list[str], Path, int], Awaitable[tuple[int, str]]]


def _is_allowed(argv: list[str], allowed: list[str]) -> bool:
    for entry in allowed:
        prefix = shlex.split(entry)
        if argv[: len(prefix)] == prefix:
            return True
    return False


def is_scrubbed(name: str) -> bool:
    upper = name.upper()
    return upper in SCRUB_NAMES or any(word in upper for word in SCRUB_WORDS)


def scrubbed_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not is_scrubbed(k)}


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the command and everything it started; killing only the wrapper would leave e.g. the
    test runner of ``npm test`` writing into the worktree that is about to be committed."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover - Windows has no process groups
            proc.kill()
    except ProcessLookupError:
        pass


async def _exec(argv: list[str], cwd: Path | None, timeout: int, on_timeout: Callable[[], Awaitable[None]] | None = None,
                on_abort: Callable[[], None] | None = None) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd) if cwd is not None else None, env=scrubbed_env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,  # own process group, so a timeout reaches what wrappers (npm, go) start
        )
    except BaseException:  # cancelled during the spawn: asyncio kills the CLI, but the container it asked for may exist
        _abort(on_abort)
        raise
    # A reader task drains stdout until EOF whatever happens to the waiter: with communicate() a timeout
    # cancelled the only reader, the pipe stayed paused and Process.wait() (which also waits for the pipes)
    # never returned when the child was still writing, so the Worker's mailbox hung with the message unacked.
    assert proc.stdout is not None
    reader = asyncio.ensure_future(_drain(proc.stdout))
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except TimeoutError:
        _kill_group(proc)
        try:
            await proc.wait()  # reap it, or its transport outlives the event loop
            await _finish_reader(proc, reader)
            if on_timeout is not None:
                await on_timeout()
        except BaseException:  # cancelled while cleaning up: the rest of the cleanup can no longer be awaited
            reader.cancel()
            _abort(on_abort)
            raise
        return TIMEOUT_EXIT_CODE, f"timed out after {timeout}s"
    except BaseException:  # cancelled or interrupted: its own session no longer gets the terminal's Ctrl-C
        reader.cancel()
        try:
            _kill_group(proc)
        except OSError:
            log.warning("cleanup of a cancelled command failed", exc_info=True)
        _abort(on_abort)
        raise
    await _finish_reader(proc, reader)
    return proc.returncode or 0, reader.result().decode("utf-8", "replace")


async def _drain(stream: asyncio.StreamReader) -> bytes:
    """Read to EOF, keeping the first and the last OUTPUT_KEEP bytes."""
    head, tail, dropped = bytearray(), bytearray(), 0
    while chunk := await stream.read(_READ_CHUNK):
        room = OUTPUT_KEEP - len(head)
        if room > 0:
            head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            tail += chunk
            if len(tail) > OUTPUT_KEEP:
                dropped += len(tail) - OUTPUT_KEEP
                del tail[: len(tail) - OUTPUT_KEEP]
    if not tail:
        return bytes(head)
    marker = f"\n... [{dropped} bytes of output dropped] ...\n".encode() if dropped else b""
    return bytes(head) + marker + bytes(tail)


async def _finish_reader(proc: asyncio.subprocess.Process, reader: asyncio.Task[bytes]) -> None:
    """The reader ends at EOF, which a grandchild that kept the pipe (its own session, outside the killed
    group) can delay: after a grace period the pipe is closed from this side."""
    try:
        await asyncio.wait_for(asyncio.shield(reader), timeout=_PIPE_GRACE)
    except TimeoutError:
        log.warning("a command left a process holding its output pipe; closing it")
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            transport.close()
        try:
            await asyncio.wait_for(asyncio.shield(reader), timeout=_PIPE_GRACE)
        except TimeoutError:
            reader.cancel()
            raise RuntimeError("command output pipe could not be closed") from None


def _abort(on_abort: Callable[[], None] | None) -> None:
    """Run the synchronous last-resort cleanup; a failure in it must not replace the cancellation
    that is being raised (the mailbox would keep running)."""
    if on_abort is None:
        return
    try:
        on_abort()
    except OSError:
        log.warning("cleanup of a cancelled command failed", exc_info=True)


async def run_argv(argv: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    """Run on the host, in ``cwd``, with secrets removed from the environment."""
    return await _exec(argv, cwd, timeout)


def docker_argv(cfg: SandboxConfig, argv: list[str], cwd: Path, name: str) -> list[str]:
    """``docker run`` for one command: only ``cwd`` is mounted, no host environment is passed."""
    uid = f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else None
    args = [cfg.docker_path, "run", "--rm", "--name", name, "--network", cfg.network, *_CONTAINER_HARDENING,
            "-v", f"{cwd.resolve()}:{CONTAINER_WORKDIR}", "-w", CONTAINER_WORKDIR, "-e", f"HOME={_CONTAINER_HOME}"]
    if uid:
        args += ["--user", uid]
    if cfg.memory:
        args += ["--memory", cfg.memory]
    if cfg.cpus:
        args += ["--cpus", str(cfg.cpus)]
    if cfg.pids_limit:
        args += ["--pids-limit", str(cfg.pids_limit)]
    return [*args, *cfg.extra_args, cfg.image, *argv]


def command_runner(cfg: SandboxConfig) -> CommandRunner:
    if cfg.kind == SANDBOX_NONE:
        return run_argv

    async def run_in_docker(argv: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
        name = f"{_CONTAINER_PREFIX}{uuid.uuid4().hex[:_CONTAINER_ID_LENGTH]}"

        async def remove() -> None:  # killing the docker CLI does not stop the container
            # Not in cwd: /adw cancel may have removed it. A cancellation anywhere in this removal (spawning the CLI,
            # awaiting it) is handled once, by the timeout cleanup of the outer _exec, which hands it to remove_now.
            await _exec([cfg.docker_path, "rm", "-f", name], None, _REMOVE_TIMEOUT)

        def remove_now() -> None:  # cancelled: no awaiting any more, so hand the removal to a detached CLI
            subprocess.Popen([cfg.docker_path, "rm", "-f", name], env=scrubbed_env(), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

        return await _exec(docker_argv(cfg, argv, cwd, name), cwd, timeout, on_timeout=remove, on_abort=remove_now)

    return run_in_docker


def shell_tools(root: Path, allowed: list[str], timeout: int, runner: CommandRunner = run_argv) -> list[Tool]:
    async def run_command(command: str) -> str:
        if any(c in _FORBIDDEN_CHARS for c in command):
            raise ToolDenied("shell operators are not allowed; pass a single command")
        argv = shlex.split(command)
        if not argv or not _is_allowed(argv, allowed):
            raise ToolDenied(f"command not in the allow-list: {allowed}")
        code, output = await runner(argv, root, timeout)
        return f"exit code {code}\n{output}"

    return [Tool("run_command", f"Run an allow-listed command in the repository root. Allowed prefixes: {allowed}",
                 schema({"command": {"type": "string"}}), run_command, writes=True, recorded=True)]

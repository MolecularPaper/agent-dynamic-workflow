from __future__ import annotations

import asyncio
import os
import stat
import time
from pathlib import Path

import pytest

from src.config import SandboxConfig
from src.tools.shell import TIMEOUT_EXIT_CODE, command_runner, docker_argv, run_argv, run_program, shell_tools


def fake_docker(tmp_path: Path, sleep: float = 0, rm_sleep: float = 0) -> Path:
    """Stand-in for the docker CLI: logs every invocation (one per line) and its environment."""
    script = tmp_path / "docker"
    script.write_text(
        "#!/bin/sh\n"
        f'env > "{tmp_path}/env"\n'  # before the call is logged, so the log line implies the env is written
        f'echo "$@" >> "{tmp_path}/calls"\n'
        f'if [ "$1" = run ] && [ "{sleep}" != 0 ]; then sleep {sleep}; fi\n'
        f'if [ "$1" = rm ] && [ "{rm_sleep}" != 0 ]; then sleep {rm_sleep}; fi\n'
        'echo "ran in container"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_docker_argv_mounts_only_the_worktree_and_drops_privileges(tmp_path):
    cfg = SandboxConfig(kind="docker", image="img:1", extra_args=["--tmpfs", "/tmp"])
    argv = docker_argv(cfg, ["pytest", "-q"], tmp_path, "adw-x")
    assert argv[:3] == ["docker", "run", "--rm"]
    assert argv[argv.index("-v") + 1] == f"{tmp_path.resolve()}:/work" and argv.count("-v") == 1
    assert argv[argv.index("--network") + 1] == "none"
    assert ["--cap-drop", "ALL"] == argv[argv.index("--cap-drop"):argv.index("--cap-drop") + 2]
    assert "no-new-privileges" in argv and argv[argv.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert argv[-5:] == ["--tmpfs", "/tmp", "img:1", "pytest", "-q"]  # extra args go before the image
    assert "--env-file" not in argv and not any(a.startswith("ANTHROPIC") for a in argv)


async def test_worker_commands_run_through_docker_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    cfg = SandboxConfig(kind="docker", docker_path=str(fake_docker(tmp_path)))
    (tool,) = shell_tools(tmp_path, ["pytest"], 30, command_runner(cfg))
    out = await tool.func(command="pytest -q")
    assert out == "exit code 0\nran in container\n"
    call = (tmp_path / "calls").read_text().split()
    assert call[:2] == ["run", "--rm"] and call[-3:] == [cfg.image, "pytest", "-q"]
    assert "ANTHROPIC_API_KEY" not in (tmp_path / "env").read_text()  # the docker CLI gets no secrets either


async def test_a_timed_out_container_is_removed(tmp_path):
    cfg = SandboxConfig(kind="docker", docker_path=str(fake_docker(tmp_path, sleep=5)))
    code, output = await command_runner(cfg)(["pytest"], tmp_path, 1)
    assert code == 124 and "timed out" in output
    run, rm = (tmp_path / "calls").read_text().splitlines()
    name = run.split()[run.split().index("--name") + 1]
    assert rm == f"rm -f {name}"  # killing the CLI would leave the container running


async def test_a_timed_out_container_is_removed_after_its_worktree_is_gone(tmp_path):
    cfg = SandboxConfig(kind="docker", docker_path=str(fake_docker(tmp_path, sleep=5)))
    worktree = tmp_path / "wt"
    worktree.mkdir()
    task = asyncio.create_task(command_runner(cfg)(["pytest"], worktree, 1))
    for _ in range(100):
        if (tmp_path / "calls").exists():
            break
        await asyncio.sleep(0.05)
    worktree.rmdir()  # /adw cancel cleaned the run up while the command was still running
    code, output = await task
    assert code == 124 and "timed out" in output
    run, rm = (tmp_path / "calls").read_text().splitlines()
    assert rm == f"rm -f {run.split()[run.split().index('--name') + 1]}"


async def test_a_cancellation_during_the_timeout_cleanup_still_removes_the_container(tmp_path):
    cfg = SandboxConfig(kind="docker", docker_path=str(fake_docker(tmp_path, sleep=5, rm_sleep=30)))
    task = asyncio.create_task(command_runner(cfg)(["pytest"], tmp_path, 1))
    calls = tmp_path / "calls"
    for _ in range(200):  # until the timeout's docker rm -f is in flight
        if calls.exists() and len(calls.read_text().splitlines()) == 2:
            break
        await asyncio.sleep(0.02)
    task.cancel()  # Ctrl-C while the removal runs: the killed rm CLI must be handed to a detached one
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        if len(calls.read_text().splitlines()) == 3:
            break
        await asyncio.sleep(0.02)
    run, rm, rm_again = calls.read_text().splitlines()
    assert rm == rm_again == f"rm -f {run.split()[run.split().index('--name') + 1]}"


async def _timed_out_then_cancelled(tmp_path: Path, monkeypatch, cancel_in: str) -> list[str]:
    """Run a docker command that times out after 1s, and cancel the task at the exact point of the timeout
    cleanup named by ``cancel_in``: reaping the killed docker CLI, or spawning the ``docker rm`` CLI."""
    cfg = SandboxConfig(kind="docker", docker_path=str(fake_docker(tmp_path, sleep=5)))
    spawn, wait = asyncio.create_subprocess_exec, asyncio.subprocess.Process.wait

    async def cancelled_spawn(*argv, **kwargs):
        if argv[1] == "rm":  # the cleanup's docker rm -f: the task is cancelled while it is being spawned
            raise asyncio.CancelledError
        return await spawn(*argv, **kwargs)

    async def cancelled_wait(self):  # the task is cancelled while the killed docker run CLI is being reaped
        await wait(self)
        raise asyncio.CancelledError

    if cancel_in == "spawn":
        monkeypatch.setattr(asyncio, "create_subprocess_exec", cancelled_spawn)
    else:
        monkeypatch.setattr(asyncio.subprocess.Process, "wait", cancelled_wait)
    with pytest.raises(asyncio.CancelledError):
        await command_runner(cfg)(["pytest"], tmp_path, 1)
    calls = tmp_path / "calls"
    for _ in range(100):  # the detached docker rm -f logs its call when it runs
        if calls.exists() and len(calls.read_text().splitlines()) == 2:
            break
        await asyncio.sleep(0.02)
    return calls.read_text().splitlines()


@pytest.mark.parametrize("cancel_in", ["wait", "spawn"])
async def test_a_cancellation_at_any_point_of_the_timeout_cleanup_removes_the_container(tmp_path, monkeypatch,
                                                                                         cancel_in):
    run, rm = await _timed_out_then_cancelled(tmp_path, monkeypatch, cancel_in)
    assert rm == f"rm -f {run.split()[run.split().index('--name') + 1]}"


async def test_a_cancellation_while_spawning_the_docker_run_cli_removes_the_container(tmp_path, monkeypatch):
    """asyncio kills the CLI when a spawn is cancelled, but the CLI may already have asked the daemon for the container."""
    cfg = SandboxConfig(kind="docker", docker_path=str(fake_docker(tmp_path)))
    spawn = asyncio.create_subprocess_exec

    async def cancelled_spawn(*argv, **kwargs):
        if argv[1] == "run":
            raise asyncio.CancelledError
        return await spawn(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", cancelled_spawn)
    with pytest.raises(asyncio.CancelledError):
        await command_runner(cfg)(["pytest"], tmp_path, 30)
    calls = tmp_path / "calls"
    for _ in range(100):
        if calls.exists():
            break
        await asyncio.sleep(0.02)
    (rm,) = calls.read_text().splitlines()
    assert rm.startswith("rm -f adw-")


def test_no_sandbox_runs_on_the_host():
    assert command_runner(SandboxConfig()) is run_argv


def test_a_docker_sandbox_needs_the_docker_cli(tmp_path, monkeypatch):
    from src.agents.factory import build_runtime
    from src.config import AdwConfig
    from src.errors import SetupError
    from src.messaging.memory_transport import InMemoryMessenger

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    cfg = AdwConfig()
    cfg.tools.sandbox = SandboxConfig(kind="docker", docker_path="/nonexistent/docker")
    with pytest.raises(SetupError, match="'실행 위치'가 docker인데"):
        build_runtime(tmp_path, InMemoryMessenger(), cfg)


async def test_a_timeout_kills_the_processes_the_command_started(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    # like `npm test`: the wrapper starts the real work in a child process and waits for it
    started = time.monotonic()
    code, output = await run_argv(["sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"], tmp_path, 1)
    assert code == 124 and "timed out" in output
    assert time.monotonic() - started < 10  # returns at the timeout, not when the grandchild ends
    pid = int(pidfile.read_text())
    for _ in range(50):
        if not _running(pid):
            break
        await asyncio.sleep(0.02)
    assert not _running(pid)  # the grandchild was killed, not left writing as an orphan


def _running(pid: int) -> bool:
    """True while ``pid`` runs; a killed orphan may linger as a zombie when PID 1 does not reap it. The process
    may disappear between opening and reading ``/proc/<pid>/stat`` (ESRCH on the read): gone either way."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state not in ("Z", "X")


async def test_a_cancelled_command_is_killed_with_everything_it_started(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    task = asyncio.create_task(run_argv(["sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"], tmp_path, 120))
    for _ in range(100):  # until the grandchild is running
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.02)
    task.cancel()  # e.g. the runtime is stopped: the command's own session receives no signal of the terminal
    with pytest.raises(asyncio.CancelledError):
        await task
    pid = int(pidfile.read_text())
    for _ in range(50):
        if not _running(pid):
            break
        await asyncio.sleep(0.02)
    assert not _running(pid)


async def test_a_cancelled_docker_command_removes_its_container(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    cfg = SandboxConfig(kind="docker", docker_path=str(fake_docker(tmp_path, sleep=30)))
    task = asyncio.create_task(command_runner(cfg)(["pytest"], tmp_path, 120))
    calls = tmp_path / "calls"
    for _ in range(100):
        if calls.exists():
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        if len(calls.read_text().splitlines()) == 2:
            break
        await asyncio.sleep(0.02)
    run, rm = calls.read_text().splitlines()
    assert rm == f"rm -f {run.split()[run.split().index('--name') + 1]}"
    assert "ANTHROPIC_API_KEY" not in (tmp_path / "env").read_text()  # the detached docker CLI gets no secrets either


async def test_a_failed_cleanup_does_not_replace_the_cancellation(tmp_path, monkeypatch):
    import subprocess

    worktree = tmp_path / "wt"
    worktree.mkdir()
    cfg = SandboxConfig(kind="docker", docker_path=str(fake_docker(tmp_path, sleep=30)))
    task = asyncio.create_task(command_runner(cfg)(["pytest"], worktree, 120))
    for _ in range(100):
        if (tmp_path / "calls").exists():
            break
        await asyncio.sleep(0.02)
    worktree.rmdir()  # /adw cancel: cleanup_run removed the worktree while the command still ran

    def broken(*args, **kwargs):  # e.g. fork failing under resource exhaustion
        raise OSError("cannot start docker rm")

    monkeypatch.setattr(subprocess, "Popen", broken)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):  # not OSError: the mailbox must still see a cancellation
        await task


async def test_a_program_run_for_the_operator_sees_the_environment_its_provider_would(tmp_path, monkeypatch):
    """``claude auth status`` must report what the provider's own start of the CLI will meet, credentials in
    the environment included; a Worker command still gets the environment without them."""
    import sys

    monkeypatch.setenv("ADW_TEST_API_KEY", "value")
    show = [sys.executable, "-c", "import os; print(os.environ.get('ADW_TEST_API_KEY'))"]
    assert await run_program(show, 30) == (0, "value\n")
    assert await run_argv(show, tmp_path, 30) == (0, "None\n")
    assert (await run_program([sys.executable, "-c", "import sys; print('no'); sys.exit(3)"], 30)) == (3, "no\n")
    code, output = await run_program([sys.executable, "-c", "import time; time.sleep(30)"], 1)
    assert code == TIMEOUT_EXIT_CODE and "timed out" in output
    with pytest.raises(OSError):
        await run_program([str(tmp_path / "no-such-program")], 5)

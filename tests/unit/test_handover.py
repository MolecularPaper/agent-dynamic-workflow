"""Handing the program over to a newer file: the ticket, the exchange of the executable and its reversal, and
how the new file is started."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from src.desktop import handover
from src.desktop.handover import READY_PATH, Ticket
from src.errors import SetupError, UpdateError

_TICKET = Ticket(token="value-only-the-two-processes-know", port=8765, mode="serve", runs=["r1", "r2"], announce=True)


def test_a_ticket_is_a_private_file_that_is_read_once(tmp_path):
    path = _TICKET.write(tmp_path / "updates")
    assert path.parent == tmp_path / "updates" and json.loads(path.read_text())["token"] == _TICKET.token
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600  # the value in it lets a process end this program
    assert Ticket.take(path) == _TICKET
    assert not path.exists()
    with pytest.raises(SetupError, match="--handover"):
        Ticket.take(path)  # gone
    other = tmp_path / "other.json"
    for text in ("", "[]", "{}", json.dumps({"token": "x", "port": "not a port", "mode": None, "runs": [], "announce": False})):
        other.write_text(text)
        with pytest.raises(SetupError):
            Ticket.take(other)
    other.write_text(json.dumps({**_TICKET.__dict__, "number": 17}))  # an item this build does not read is passed over
    assert Ticket.take(other) == _TICKET
    assert handover.new_token() != handover.new_token()


def test_the_new_file_takes_the_place_of_the_executable_and_the_old_one_is_kept(tmp_path):
    executable = tmp_path / "bin" / "adw-desktop"
    executable.parent.mkdir()
    executable.write_bytes(b"old")
    downloaded = tmp_path / "updates" / "adw-desktop"
    downloaded.parent.mkdir()
    downloaded.write_bytes(b"new")
    staged = handover.stage(downloaded, executable)
    assert staged.parent == executable.parent and staged.read_bytes() == b"new" and not downloaded.exists()
    assert executable.read_bytes() == b"old"  # nothing has changed for the running program yet
    assert staged.stat().st_mode & 0o111 or os.name == "nt"
    handover.exchange(staged, executable)
    assert executable.read_bytes() == b"new" and handover.kept_file(executable).read_bytes() == b"old"
    assert not staged.exists()
    assert handover.restore(executable) is True
    assert executable.read_bytes() == b"old" and not handover.kept_file(executable).exists()
    assert handover.restore(executable) is False  # nothing kept to put back


def test_a_folder_that_cannot_be_written_is_a_sentence_for_the_operator(tmp_path):
    downloaded = tmp_path / "adw-desktop"
    downloaded.write_bytes(b"new")
    with pytest.raises(UpdateError, match="폴더에 저장할 수 없습니다"):
        handover.stage(downloaded, tmp_path / "missing-folder" / "adw-desktop")
    with pytest.raises(UpdateError, match="폴더에 저장할 수 없습니다"):
        handover.exchange(downloaded, tmp_path / "missing-folder" / "adw-desktop")
    assert downloaded.read_bytes() == b"new"


def test_the_new_process_is_started_apart_from_this_one(tmp_path, monkeypatch):
    started = {}

    def popen(command, **options):
        started.update(command=command, **options)
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(subprocess, "Popen", popen)
    # as in an executable on Linux: the library path is the folder of this instance's unpacked files
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI123")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/lib")
    monkeypatch.setenv("LIBPATH", "/tmp/_MEI123")
    assert handover.launch(tmp_path / "adw-desktop", ["--browser", "--no-open"], tmp_path / "ticket.json", 8765).pid == 4242
    assert started["command"] == [str(tmp_path / "adw-desktop"), "--browser", "--no-open", "--port", "8765",
                                  "--handover", str(tmp_path / "ticket.json")]
    assert started["stdin"] == subprocess.DEVNULL
    assert started.get("start_new_session") is True or started.get("creationflags")  # a process group of its own
    env = started["env"]
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"  # a separate instance, not a child of this one's bundle
    # the folder of this instance is deleted when it ends: the new process must not look for libraries there
    assert env["LD_LIBRARY_PATH"] == "/opt/lib" and "LD_LIBRARY_PATH_ORIG" not in env and "LIBPATH" not in env


@pytest.mark.skipif(os.name == "nt", reason="the stand-in for the new file is a shell script")
def test_a_new_file_is_asked_which_build_it_is_before_it_replaces_anything(tmp_path):
    record = {"version": "0.9.0", "number": 18, "branch": "dev", "commit": "abc", "build_type": "Release",
              "target": "linux-x64", "built_at": "2026-12-31T00:00:00+00:00"}
    answers = tmp_path / "answers"
    answers.mkdir()

    def program(body: str) -> Path:
        path = tmp_path / "adw-desktop"
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return path

    good = program(f"[ \"$1\" = --build-info ] && printf '%s' '{json.dumps(record)}' > \"$2\"")
    info = handover.probe(good, answers)
    assert info is not None and (info.number, info.target) == (18, "linux-x64")
    assert list(answers.iterdir()) == []  # the answer file is removed
    assert handover.probe(program("exit 3"), answers) is None  # does not start
    assert handover.probe(program("printf 'not a record' > \"$2\""), answers) is None
    assert handover.probe(tmp_path / "no-such-file", answers) is None


async def test_the_new_process_tells_the_old_one_that_it_is_ready():
    seen: list[dict] = []

    async def ready(request: web.Request) -> web.Response:
        body = await request.json()
        seen.append(body)
        return web.json_response({}, status=200 if body["token"] == _TICKET.token else 403)

    app = web.Application()
    app.add_routes([web.post(READY_PATH, ready)])
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        await handover.signal_ready(Ticket(**{**_TICKET.__dict__, "port": port}))
        assert seen == [{"token": _TICKET.token}]
        with pytest.raises(SetupError, match="refused the handover"):
            await handover.signal_ready(Ticket(**{**_TICKET.__dict__, "port": port, "token": "another"}))
    finally:
        await runner.cleanup()
    with pytest.raises(SetupError, match="did not answer"):  # the old process has ended
        await handover.signal_ready(Ticket(**{**_TICKET.__dict__, "port": port}))


@pytest.mark.skipif(os.name == "nt", reason="the stand-in for the new file is a shell script")
def test_ending_the_new_process_ends_the_program_it_runs_in_a_child(tmp_path):
    """A one-file executable is two processes: the file that was started and, as its child, the program. A kill
    of the first alone would leave the program running, holding the port or the file that is to be put back."""
    program = tmp_path / "adw-desktop"
    child_pid = tmp_path / "child.pid"
    program.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > '{child_pid}'\nwait\n")
    program.chmod(0o755)
    started = handover.launch(program, [], tmp_path / "ticket.json", 8765)
    try:
        for _ in range(200):
            if child_pid.exists() and child_pid.read_text().strip():
                break
            time.sleep(0.01)
        child = int(child_pid.read_text())
        os.kill(child, 0)  # runs
        assert started.poll() is None
    finally:
        started.kill()
    assert started.wait(10) != 0
    for _ in range(200):  # the child is gone too (a zombie until init reaps it counts as gone)
        try:
            state = Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            break
        if state == "Z":
            break
        time.sleep(0.01)
    else:
        os.kill(child, signal.SIGKILL)
        pytest.fail("the child of the new process outlived it")
    started.kill()  # ending a process that is gone is no error

"""The debugger of the desktop program: a client attaches to the running process, stops it at a breakpoint and
reads a variable; an optimized process (the Release executable) has no such option."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from src.desktop import debugger

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = [sys.executable, "-m", "src.desktop", "--browser", "--no-open", "--port", "0"]
CONTROLLER = ROOT / "src/desktop/controller.py"
TIMEOUT = 60  # seconds for a start of the program or an answer of the debugger


class DebugClient:
    """The part of a Debug Adapter Protocol client (https://microsoft.github.io/debug-adapter-protocol/) the
    test needs."""

    def __init__(self, port: int) -> None:
        self._socket = socket.create_connection((debugger.HOST, port), TIMEOUT)
        self._stream = self._socket.makefile("rb")
        self._sequence = 0

    def close(self) -> None:
        self._stream.close()
        self._socket.close()

    def send(self, command: str, **arguments: object) -> int:
        self._sequence += 1
        body = json.dumps({"seq": self._sequence, "type": "request", "command": command,
                           "arguments": arguments}).encode()
        self._socket.sendall(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        return self._sequence

    def _receive(self) -> dict:
        length = 0
        while header := self._stream.readline().strip():
            name, _, value = header.partition(b":")
            if name.lower() == b"content-length":
                length = int(value)
        assert length, "the program closed the connection"
        return json.loads(self._stream.read(length))

    def event(self, name: str) -> dict:
        while (message := self._receive()).get("event") != name:
            pass
        return message.get("body", {})

    def ask(self, command: str, **arguments: object) -> dict:
        sequence = self.send(command, **arguments)
        while (message := self._receive()).get("request_seq") != sequence:
            pass
        assert message["success"], message
        return message.get("body", {})


def _printed(process: subprocess.Popen, pattern: str) -> str:
    """The group of ``pattern`` in the first line of the program's output that matches it."""
    assert process.stdout is not None
    for line in process.stdout:
        if found := re.search(pattern, line):
            return found.group(1)
    raise AssertionError(f"the program ended ({process.wait()}) without printing {pattern}")


def test_a_client_stops_the_program_at_a_breakpoint_and_reads_a_variable(tmp_path):
    source = CONTROLLER.read_text(encoding="utf-8").splitlines()
    line = 1 + next(i for i, text in enumerate(source) if "cfg_ok, cfg_error, config_exists = " in text)
    process = subprocess.Popen([*PROGRAM, "--debug-port", "0"], cwd=ROOT, text=True, encoding="utf-8",
                               env={**os.environ, "ADW_HOME": str(tmp_path)}, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    try:
        client = DebugClient(int(_printed(process, r"debugger listening on 127\.0\.0\.1:(\d+)")))
        url = _printed(process, r"ADW dashboard at (\S+)")
        client.ask("initialize", adapterID="python", pathFormat="path")
        client.send("attach")
        client.event("initialized")
        placed = client.ask("setBreakpoints", source={"path": str(CONTROLLER)}, breakpoints=[{"line": line}])
        assert [point["verified"] for point in placed["breakpoints"]] == [True]
        client.ask("configurationDone")

        answers: list[dict] = []
        request = threading.Thread(target=lambda: answers.append(json.load(
            urllib.request.urlopen(f"{url}api/app/status", timeout=TIMEOUT))))
        request.start()
        stopped = client.event("stopped")
        assert stopped["reason"] == "breakpoint"
        frame = client.ask("stackTrace", threadId=stopped["threadId"])["stackFrames"][0]
        assert (frame["name"], frame["line"]) == ("status", line)
        value = client.ask("evaluate", expression="self.state", frameId=frame["id"], context="watch")
        assert value["result"] == "'stopped'"  # the state of a program without a runtime

        client.ask("continue", threadId=stopped["threadId"])
        request.join(TIMEOUT)
        assert answers and answers[0]["debug"] is True
        client.close()
    finally:
        process.kill()
        process.communicate()


def test_an_optimized_program_has_no_debugger_option():
    """``python -O`` is the bytecode a Release executable is built with (``--optimize 1``)."""
    program = [PROGRAM[0], "-O", *PROGRAM[1:]]
    ran = subprocess.run([*program, "--debug-port", "0"], cwd=ROOT, capture_output=True, text=True, timeout=TIMEOUT)
    assert ran.returncode == 2
    assert "unrecognized arguments: --debug-port" in ran.stderr


def test_a_port_in_use_is_an_error_instead_of_an_endless_wait():
    with socket.create_server((debugger.HOST, 0)) as taken:
        port = taken.getsockname()[1]
        with pytest.raises(debugger.DebuggerError, match=f"cannot listen on 127.0.0.1:{port}"):
            debugger.listen(port)


def test_a_missing_debugger_names_the_extra_that_installs_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "debugpy", None)
    with pytest.raises(debugger.DebuggerError, match="uv sync --extra debug"):
        debugger.listen(0)


def test_the_sources_of_an_executable_are_found_in_the_root_of_the_checkout_only(tmp_path, monkeypatch):
    assert debugger.sources_found() is True  # a source installation names its files by absolute paths
    bundled = debugger.listen.__code__.replace(co_filename="src/desktop/debugger.py")  # as PyInstaller stores it
    monkeypatch.setattr(debugger.listen, "__code__", bundled)
    monkeypatch.chdir(ROOT)
    assert debugger.sources_found() is True
    monkeypatch.chdir(tmp_path)
    assert debugger.sources_found() is False

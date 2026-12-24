from __future__ import annotations

import asyncio
import os
import stat
import sys
import textwrap

import pytest

from src.llm import cli_process, codex_app_server
from src.llm.cli_process import CliProcess, CliProcessClosed
from src.llm.codex_app_server import AppServerConnection, AppServerError, ServerMessage, open_app_server
from src.paths import codex_working_dir

# Plays ``codex app-server`` on its standard streams: one JSON message per line, the request's method says what
# it does. A response of the client (a message without a method) comes back as the notification ``got``.
SERVER = textwrap.dedent("""
    import json, sys, time

    def send(message):
        sys.stdout.write(json.dumps(message) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        if method is None:
            send({"method": "got", "params": message})
        elif "id" not in message:
            send({"method": "noted", "params": {"method": method}})
        elif method == "fail":
            send({"id": message["id"], "error": {"code": -32600, "message": "no such thread"}})
        elif method == "interleave":
            send({"method": "progress", "params": {"n": 1}})
            send({"id": "srv-1", "method": "ask", "params": {"question": "ok?"}})
            sys.stdout.write("not a message\\n")
            send({"id": message["id"], "result": {"done": True}})
        elif method == "die":
            sys.stderr.write("fatal: the reason\\n")
            sys.exit(3)
        elif method == "silent":
            pass
        else:
            send({"id": message["id"], "result": message.get("params")})
    if "--stay" in sys.argv:
        time.sleep(60)
""")


async def serve(*args: str) -> tuple[AppServerConnection, asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", SERVER, *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    return AppServerConnection(CliProcess(process, "codex app-server")), process


async def test_a_request_returns_its_result_and_keeps_what_the_server_sent_meanwhile():
    connection, _ = await serve()
    try:
        assert await connection.request("echo", {"a": 1}) == {"a": 1}
        assert await connection.request("interleave") == {"done": True}
        # what arrived before the response is handed out in the order of arrival; the stray line is skipped
        assert await connection.receive() == ServerMessage("progress", {"n": 1})
        assert await connection.receive() == ServerMessage("ask", {"question": "ok?"}, "srv-1")

        await connection.respond("srv-1", {"answer": "yes"})
        assert (await connection.receive()).params == {"id": "srv-1", "result": {"answer": "yes"}}
        await connection.refuse("srv-2", "ask")
        refused = (await connection.receive()).params
        assert refused["id"] == "srv-2" and refused["error"]["code"] == -32601 and "ask" in refused["error"]["message"]
        await connection.notify("initialized")
        assert await connection.receive() == ServerMessage("noted", {"method": "initialized"})
    finally:
        await connection.aclose()


async def test_an_error_response_names_the_method_and_the_servers_message():
    connection, _ = await serve()
    try:
        with pytest.raises(AppServerError, match="fail: no such thread"):
            await connection.request("fail")
    finally:
        await connection.aclose()


async def test_a_process_that_ends_closes_the_connection_with_its_last_error_output():
    connection, _ = await serve()
    try:
        with pytest.raises(CliProcessClosed, match="fatal: the reason"):
            await connection.request("die")
        with pytest.raises(CliProcessClosed):
            await connection.request("echo")
    finally:
        await connection.aclose()


async def test_a_request_that_gets_no_response_is_given_up(monkeypatch):
    monkeypatch.setattr(codex_app_server, "_REQUEST_TIMEOUT", 0.2)
    connection, _ = await serve()
    try:
        with pytest.raises(CliProcessClosed, match="did not answer silent"):
            await connection.request("silent")
        assert await connection.request("echo", {"still": "usable"}) == {"still": "usable"}
    finally:
        await connection.aclose()


async def test_closing_ends_the_process_and_terminates_one_that_stays(monkeypatch):
    connection, process = await serve()
    await connection.aclose()
    assert process.returncode == 0  # it ended by itself when its input closed

    monkeypatch.setattr(cli_process, "_EXIT_TIMEOUT", 0.3)
    connection, process = await serve("--stay")
    await connection.aclose()
    assert process.returncode not in (None, 0)


async def test_the_cli_is_started_in_the_operators_own_directory_with_room_for_long_messages(
        tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    started = {}
    create = asyncio.create_subprocess_exec

    async def start(*argv, **options):
        started.update(argv=argv, **options)
        pipes = {name: options[name] for name in ("stdin", "stdout", "stderr")}
        return await create(sys.executable, "-c", SERVER, **pipes)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    connection = await open_app_server("/opt/codex")
    await connection.aclose()
    assert started["argv"] == ("/opt/codex", "app-server")
    # Not the project and not the directory for temporary files: the CLI reads the settings it finds there.
    assert started["cwd"] == codex_working_dir() == tmp_path / "home" / "codex"
    if os.name == "posix":  # no other account can leave settings there
        assert stat.S_IMODE(started["cwd"].stat().st_mode) == 0o700
    assert started["limit"] > 2 ** 20  # asyncio's 64 KiB would break on a tool result with a picture


async def test_a_cli_that_cannot_be_started_is_a_closed_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    with pytest.raises(CliProcessClosed, match="could not be started"):
        await open_app_server(str(tmp_path / "no-such-codex"))


async def test_a_directory_to_start_in_that_cannot_be_made_is_a_closed_connection(tmp_path, monkeypatch):
    (tmp_path / "home").write_text("a file where the ADW directory should be")
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    with pytest.raises(CliProcessClosed, match="could not be started"):
        await open_app_server(sys.executable)

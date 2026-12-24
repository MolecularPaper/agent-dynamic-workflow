from __future__ import annotations

import asyncio
import os
import signal
import sys
import textwrap

import pytest

from src.llm import cli_process
from src.llm.cli_process import CliProcess, CliProcessClosed, start_cli_process

# Answers every JSON line with the same object under ``got``; the member ``do`` asks for something else.
PROGRAM = textwrap.dedent("""
    import json, sys, time

    for line in sys.stdin:
        message = json.loads(line)
        do = message.get("do")
        if do == "noise":
            sys.stdout.write("not a message\\n[1, 2]\\n")
        elif do == "die":
            sys.stderr.write("fatal: the reason\\n")
            sys.exit(3)
        elif do == "long":
            sys.stdout.write(json.dumps({"text": "x" * message["size"]}) + "\\n")
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps({"got": message}) + "\\n")
        sys.stdout.flush()
    if "--stay" in sys.argv:
        time.sleep(60)
""")

# Ends at once and leaves a process behind that keeps the error output open; it tells the id of that process.
HEIR = textwrap.dedent("""
    import json, subprocess, sys

    heir = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    print(json.dumps({"heir": heir.pid}), flush=True)
""")


async def start(tmp_path, *args: str) -> CliProcess:
    return await start_cli_process("the tool", (sys.executable, "-c", PROGRAM, *args), tmp_path)


async def test_messages_are_exchanged_one_json_object_per_line(tmp_path):
    process = await start(tmp_path)
    try:
        await process.send({"n": 1, "text": "줄\n바꿈"})
        assert await process.read() == {"got": {"n": 1, "text": "줄\n바꿈"}}
        await process.send({"do": "noise"})  # lines that are no JSON object are skipped
        assert await process.read() == {"got": {"do": "noise"}}
        await process.send({"do": "long", "size": 2 ** 20})  # asyncio's 64 KiB would break on this line
        assert len((await process.read())["text"]) == 2 ** 20
        assert process.returncode is None
    finally:
        await process.aclose()
    assert process.returncode == 0  # it ended by itself when its input closed


async def test_a_process_that_ends_reports_its_last_error_output(tmp_path):
    process = await start(tmp_path)
    try:
        await process.send({"do": "die"})
        with pytest.raises(CliProcessClosed, match=r"the tool stopped \(it closed its output\): fatal: the reason"):
            await process.read()
        assert process.stderr_tail == ("fatal: the reason",)
        with pytest.raises(CliProcessClosed, match="accepts no input"):
            for _ in range(50):  # the pipe breaks once the process is gone
                await process.send({"n": 2})
                await asyncio.sleep(0.01)
    finally:
        await process.aclose()
    assert process.returncode == 3


async def test_closing_terminates_a_process_that_stays_and_kill_ends_it_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_process, "_EXIT_TIMEOUT", 0.3)
    process = await start(tmp_path, "--stay")
    await process.aclose()
    assert process.returncode not in (None, 0)

    process = await start(tmp_path)
    await process.kill()  # its input is still open: it would not have ended by itself
    assert process.returncode not in (None, 0)
    with pytest.raises(CliProcessClosed):
        await process.read()


async def test_a_process_is_ended_twice_while_its_error_output_stays_open(tmp_path, monkeypatch):
    """A session is closed after a failed prompt and ended again when the turn is left. The first end stops the
    reader of an error output that never ended; the second must not raise for that."""
    # Where the wait for the end of a process lasts until its pipes are closed (asyncio before gh-119710), the
    # waits are cut short of the time the error output stays open: the first end finds the reader still reading.
    monkeypatch.setattr(cli_process, "_EXIT_TIMEOUT", 0.2)
    monkeypatch.setattr(cli_process, "_STDERR_GRACE", 0.05)
    process = await start_cli_process("the tool", (sys.executable, "-c", HEIR), tmp_path)
    heir = (await process.read())["heir"]
    try:
        await process.aclose()
        await process.kill()
        await process.aclose()
        assert process.returncode is not None
        assert process._stderr_reader.cancelled()  # the reader was stopped: it did not read to the end by itself
    finally:
        os.kill(heir, signal.SIGTERM)  # the error output closes with the process that held it
        await process.aclose()


async def test_a_program_that_cannot_be_started_is_a_closed_process(tmp_path):
    with pytest.raises(CliProcessClosed, match=r"the tool could not be started \(.*no-such-program\)"):
        await start_cli_process("the tool", (str(tmp_path / "no-such-program"),), tmp_path)
    with pytest.raises(CliProcessClosed, match="could not be started"):  # the directory to start in is missing
        await start_cli_process("the tool", (sys.executable, "-c", "pass"), tmp_path / "missing")

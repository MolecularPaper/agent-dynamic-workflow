"""The file messenger: an append-only JSONL ledger per run that survives a process restart."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from src.config import AdwConfig
from src.domain.envelope import Envelope, MsgType
from src.domain.work import RunView
from src.errors import RunDeletionRefused, SetupError
from src.messaging.factory import build_messenger
from src.messaging.file_transport import FileMessenger, fcntl, read_ledger
from src.messaging.memory_transport import InMemoryMessenger


def env(run: str = "r1", **kw) -> Envelope:
    base = dict(run=run, type=MsgType.STATUS, sender="director", to="hr", summary="s")
    base.update(kw)
    return Envelope(**base)


async def test_posts_and_acks_survive_a_new_messenger_over_the_same_directory(tmp_path):
    ledger = tmp_path / "ledger"
    m = FileMessenger(ledger)
    await m.observe()
    a, b, c = env(summary="one"), env(summary="two"), env(run="r2")
    for e in (a, b, c):
        await m.post(e)
    await m.ack("r1", a.id)
    await m.close()
    lines = (ledger / "r1.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["k"] for line in lines] == ["msg", "msg", "ack"]  # an ack is appended, never rewritten
    assert (ledger / "r2.jsonl").exists() and not (ledger / "r1.jsonl").read_text().startswith("\n")

    m2 = FileMessenger(ledger)  # a new process over the same directory
    assert await m2.list_runs() == ["r1", "r2"]
    history = await m2.history("r1")
    assert [h.envelope.id for h in history] == [a.id, b.id] and [h.message_id for h in history] == ["1", "2"]
    assert history[0].acked and not history[1].acked
    assert history[0].envelope.summary == "one" and history[0].envelope.type == MsgType.STATUS
    await m2.observe()
    await m2.post(env(summary="three"))
    assert (await m2.history("r1"))[-1].message_id == "3"  # the sequence continues after the restart
    await m2.ack("r1", a.id)  # already acked: no second record
    assert sum(1 for line in (ledger / "r1.jsonl").read_text().splitlines() if '"ack"' in line) == 1
    await m2.close()


async def test_a_broken_last_line_is_dropped_and_the_file_cut_back(tmp_path, caplog):
    ledger = tmp_path / "ledger"
    m = FileMessenger(ledger, fsync=False)
    await m.observe()
    a = env()
    await m.post(a)
    await m.close()
    path = ledger / "r1.jsonl"
    good = path.read_bytes()
    path.write_bytes(good + b'{"v":1,"k":"msg","seq":2,"env":{"run":"r1"')  # the process died mid-write
    with caplog.at_level("WARNING", logger="src.messaging.file_transport"):
        messages, count, dropped, consumed, last_seq = read_ledger(path)
    assert [x.envelope.id for x in messages] == [a.id] and count == 1 and dropped == 1 and consumed == len(good)
    assert last_seq == 1
    assert path.read_bytes() == good and "truncating" in caplog.text  # cut back to the last complete record
    m2 = FileMessenger(ledger, fsync=False)
    await m2.observe()
    b = env()
    await m2.post(b)  # lands on a clean line
    assert [x.envelope.id for x in await m2.history("r1")] == [a.id, b.id]
    await m2.close()
    assert read_ledger(path)[1] == 2


async def test_corrupt_middle_lines_and_unknown_records_are_skipped(tmp_path, caplog):
    path = tmp_path / "ledger" / "r1.jsonl"
    path.parent.mkdir()
    a, b = env(), env()

    def rec(e: Envelope, seq: int) -> str:
        return json.dumps({"v": 1, "k": "msg", "seq": seq, "ts": "t", "env": e.model_dump(mode="json")})

    path.write_text(rec(a, 1) + "\nnot json\n" + '{"k": "later", "x": 1}\n' + '{"k": "ack", "env_id": "nope"}\n'
                    + rec(b, 2) + "\n", encoding="utf-8")
    with caplog.at_level("WARNING", logger="src.messaging.file_transport"):
        messages, count, dropped, consumed, last_seq = read_ledger(path)
    assert [x.envelope.id for x in messages] == [a.id, b.id] and count == 2 and dropped == 1 and last_seq == 2
    assert "unknown message" in caplog.text and "'later'" in caplog.text
    assert path.read_text(encoding="utf-8").count("\n") == 5  # nothing truncated: the last line was fine
    assert consumed == path.stat().st_size  # a corrupt line in the middle is seen, not re-read forever


async def test_run_ids_are_validated_as_file_names(tmp_path):
    m = FileMessenger(tmp_path / "ledger")
    with pytest.raises(ValueError):
        await m.history("../etc")
    with pytest.raises(ValueError):
        await m.post(env(run="a/b"))
    (tmp_path / "ledger").mkdir()
    (tmp_path / "ledger" / "weird name.jsonl").write_text("")
    assert await m.list_runs() == []


@pytest.mark.parametrize("make", [lambda p: InMemoryMessenger(), lambda p: FileMessenger(p / "ledger")],
                         ids=["memory", "file"])
async def test_delivery_and_acks_match_the_memory_transport(tmp_path: Path, make):
    m = make(tmp_path)
    got: list[str] = []

    async def handler(stored):
        got.append(stored.envelope.id)

    await m.start(handler)
    e = env()
    await m.post(e)
    await asyncio.sleep(0.05)
    assert got == [e.id]
    await m.ack("r1", e.id)
    assert (await m.history("r1"))[0].acked
    await m.close()
    assert m.reusable  # the desktop app keeps both across runtime restarts


def test_the_factory_resolves_the_ledger_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    cfg = AdwConfig.model_validate({"project": "demo", "messenger": {"type": "file"}})
    m = build_messenger(cfg, project_root=tmp_path / "proj")
    assert isinstance(m, FileMessenger) and m.ledger_dir == tmp_path / "home" / "ledger" / "proj" and m.exclusive
    cfg = AdwConfig.model_validate({"project": "demo", "messenger": {"type": "file", "file": {"dir": "ledger"}}})
    m = build_messenger(cfg, observe_only=True, project_root=tmp_path / "proj")
    assert isinstance(m, FileMessenger)
    assert m.ledger_dir == (tmp_path / "proj" / "ledger").resolve() and not m.exclusive


@pytest.mark.skipif(fcntl is None, reason="advisory locks need fcntl")
async def test_one_serving_process_per_ledger(tmp_path):
    first = FileMessenger(tmp_path / "ledger")
    await first.observe()
    second = FileMessenger(tmp_path / "ledger")
    with pytest.raises(SetupError, match="다른 ADW 프로그램이 이 메시지 이력 폴더를 사용 중"):
        await second.observe()
    observer = FileMessenger(tmp_path / "ledger", exclusive=False)
    await observer.observe()
    assert await observer.history("r1") == []  # reading beside the serving process is fine
    with pytest.raises(SetupError, match="그 프로그램의 화면에서 조작하세요"):
        await observer.post(env())  # a post from a second process would never reach the serving runtime
    await first.close()
    await observer.post(env())  # the serving process is gone: a cancel from an observing process works
    assert len(await observer.history("r1")) == 1
    await observer.close()
    await second.observe()  # the lock was released by close()
    await second.close()


async def test_a_reader_beside_the_serving_process_never_truncates_and_sees_new_records(tmp_path):
    ledger = tmp_path / "ledger"
    serving = FileMessenger(ledger)
    await serving.observe()  # holds the lock: the only process allowed to repair a file
    a = env(summary="one")
    await serving.post(a)
    reader = FileMessenger(ledger, exclusive=False)  # the desktop application in observe mode
    assert [x.envelope.id for x in await reader.history("r1")] == [a.id]
    path = ledger / "r1.jsonl"
    good = path.read_bytes()
    with open(path, "ab") as f:  # an append in progress: the first part of a record is already on disk
        f.write(b'{"v":1,"k":"msg","seq":2,"env":{"run":"r1"')
    partial = path.read_bytes()
    assert [x.envelope.id for x in await reader.history("r1")] == [a.id]  # the partial line is ignored in memory
    assert path.read_bytes() == partial  # and the file is left alone: truncating it would lose the record
    assert read_ledger(path, repair=False).consumed == len(good)  # the tail is unseen: read again once complete
    path.write_bytes(good)
    b = env(summary="two")
    await serving.post(b)
    await serving.ack("r1", a.id)
    history = await reader.history("r1")  # the file grew: the reader re-reads it (there is no gateway echo)
    assert [x.envelope.id for x in history] == [a.id, b.id] and history[0].acked and not history[1].acked
    assert [x.message_id for x in history] == ["1", "2"]
    assert len(await reader.history("r1")) == 2  # unchanged file: served from memory
    await serving.close()
    await reader.close()


async def test_only_the_serving_process_repairs_a_broken_last_line(tmp_path):
    ledger = tmp_path / "ledger"
    m = FileMessenger(ledger, fsync=False)
    await m.observe()
    await m.post(env())
    await m.close()
    path = ledger / "r1.jsonl"
    good = path.read_bytes()
    path.write_bytes(good + b'{"v":1,"k":"msg","seq":2')
    reader = FileMessenger(ledger)  # not started: holds no lock, so it only reads
    assert len(await reader.history("r1")) == 1 and path.read_bytes() != good
    serving = FileMessenger(ledger, fsync=False)
    await serving.observe()
    assert len(await serving.history("r1")) == 1 and path.read_bytes() == good  # cut back by the lock holder
    await serving.close()


def test_a_record_is_appended_with_a_single_write(tmp_path, monkeypatch):
    sizes: list[int] = []
    real_write = os.write

    def counting(fd: int, data) -> int:
        sizes.append(len(data))
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", counting)
    m = FileMessenger(tmp_path / "ledger", fsync=False)
    m._append(tmp_path / "ledger" / "r1.jsonl", {"k": "msg", "x": "y" * 50_000})  # far beyond an 8 KiB buffer
    assert sizes == [len((tmp_path / "ledger" / "r1.jsonl").read_bytes())] and sizes[0] > 50_000


async def test_a_record_appended_while_the_reader_parses_is_seen_on_its_next_look(tmp_path, monkeypatch):
    import src.messaging.file_transport as ft

    ledger = tmp_path / "ledger"
    serving = FileMessenger(ledger)
    await serving.observe()
    a = env(summary="one")
    await serving.post(a)
    reader = FileMessenger(ledger, exclusive=False)
    real = ft.read_ledger
    raced = {"n": 0}

    def read_then_append(path, *, repair=True):
        result = real(path, repair=repair)
        if raced["n"] == 0:  # the serving process appends right after the reader's read_bytes()
            raced["n"] += 1
            serving._append(path, {"v": 1, "k": "msg", "seq": 2, "ts": "t", "env": env(summary="two").model_dump(mode="json")})
        return result

    monkeypatch.setattr(ft, "read_ledger", read_then_append)
    assert [x.envelope.summary for x in await reader.history("r1")] == ["one"]  # parsed before the append
    assert reader._sizes["r1"] < (ledger / "r1.jsonl").stat().st_size  # the appended bytes count as unseen
    assert [x.envelope.summary for x in await reader.history("r1")] == ["one", "two"]  # next look: re-read
    assert reader._sizes["r1"] == (ledger / "r1.jsonl").stat().st_size
    await serving.close()
    await reader.close()


async def test_a_reopened_serving_messenger_reads_what_happened_while_the_lock_was_free(tmp_path):
    ledger = tmp_path / "ledger"
    panel = FileMessenger(ledger)  # the desktop app keeps this object across stop/start
    await panel.observe()
    await panel.post(env(summary="one"))
    await panel.close()  # the lock is released; the panel is stopped

    other = FileMessenger(ledger)  # another serving process on the same ledger meanwhile
    await other.observe()
    await other.post(env(summary="two"))
    await other.post(env(type=MsgType.FINAL_REPORT, sender="director", to="user", summary="done", payload={"title": "t"}))
    await other.ack("r1", (await other.history("r1"))[0].envelope.id)
    await other.close()

    await panel.observe()  # the same object takes the lock again: its pre-stop memory is not trusted
    history = await panel.history("r1")
    assert [m.envelope.summary for m in history] == ["one", "two", "done"] and history[0].acked
    assert [m.message_id for m in history] == ["1", "2", "3"]
    assert RunView(history).finished  # auto-resume would see the FINAL_REPORT and leave the run alone
    await panel.post(env(summary="four"))
    assert [m.message_id for m in await panel.history("r1")] == ["1", "2", "3", "4"]  # no reused ordinal
    assert read_ledger(ledger / "r1.jsonl").records == 4
    await panel.close()

    # the directory was wiped and the mirror restored different files while the panel was stopped
    (ledger / "r1.jsonl").unlink()
    other = FileMessenger(ledger)
    await other.observe()
    await other.post(env(run="r9", summary="restored"))
    await other.close()
    await panel.observe()
    assert await panel.history("r1") == [] and [m.envelope.summary for m in await panel.history("r9")] == ["restored"]
    assert await panel.list_runs() == ["r9"]
    await panel.close()


async def test_a_post_without_a_serving_process_repairs_a_torn_tail_first(tmp_path):
    """A cancel from an observing process while no process serves the ledger: the crash left a torn last line;
    the CANCEL must not merge into it."""
    ledger = tmp_path / "ledger"
    serving = FileMessenger(ledger, fsync=False)
    await serving.observe()
    a = env(type=MsgType.DIRECTIVE, sender="user", to="director", payload={"instruction": "x", "base_branch": "main"})
    await serving.post(a)
    await serving.close()
    path = ledger / "r1.jsonl"
    path.write_bytes(path.read_bytes() + b'{"v":1,"k":"msg","seq":2,"env":{"run":"r1"')  # the process died mid-write

    cancel = FileMessenger(ledger, exclusive=False)  # observe mode: no lock, nobody else holds one either
    await cancel.observe()
    c = env(type=MsgType.CANCEL, sender="user", to="director", summary="stop")
    await cancel.post(c)
    await cancel.close()
    assert [m.envelope.type for m in await FileMessenger(ledger).history("r1")] == [MsgType.DIRECTIVE, MsgType.CANCEL]
    assert RunView(await FileMessenger(ledger).history("r1")).cancelled
    assert read_ledger(path, repair=False).dropped == 0  # the torn bytes were cut back, every line parses

    restarted = FileMessenger(ledger, fsync=False)  # the serving process comes back and sees the cancel
    await restarted.observe()
    history = await restarted.history("r1")
    assert [m.message_id for m in history] == ["1", "2"] and RunView(history).cancelled
    await restarted.close()


async def test_ordinals_continue_from_the_highest_in_the_file_not_from_the_record_count(tmp_path):
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    path = ledger / "r1.jsonl"

    def rec(seq: int) -> str:
        return json.dumps({"v": 1, "k": "msg", "seq": seq, "ts": "t", "env": env(summary=str(seq)).model_dump(mode="json")})

    path.write_text(rec(1) + "\n" + "CORRUPT\n" + rec(3) + "\n", encoding="utf-8")  # one line lost to corruption
    m = FileMessenger(ledger, fsync=False)
    await m.observe()
    assert read_ledger(path, repair=False).last_seq == 3
    await m.post(env(summary="four"))
    ids = [x.message_id for x in await m.history("r1")]
    assert ids == ["1", "3", "4"] and len(set(ids)) == len(ids)  # never a second record with ordinal 3
    assert [json.loads(line)["seq"] for line in path.read_text().splitlines() if line.startswith("{")] == [1, 3, 4]
    await m.close()


async def test_a_deleted_run_leaves_no_file_and_nothing_in_memory(tmp_path):
    ledger = tmp_path / "ledger"
    messenger = FileMessenger(ledger)
    await messenger.observe()
    for run in ("r1", "r1", "r2"):
        await messenger.post(env(run))
    await messenger.check_deletable("r1")  # the serving process may delete
    await messenger.delete_run("r1")
    assert sorted(path.name for path in ledger.glob("*.jsonl")) == ["r2.jsonl"]
    assert await messenger.list_runs() == ["r2"] and await messenger.history("r1") == []
    await messenger.delete_run("r1")  # deleting again finds nothing and is no error
    assert await messenger.post(env("r1")) == "1"  # a run of the same id starts a new file from the first ordinal
    await messenger.close()
    again = FileMessenger(ledger)
    await again.observe()
    assert [len(await again.history(run)) for run in ("r1", "r2")] == [1, 1]
    await again.close()


@pytest.mark.skipif(fcntl is None, reason="advisory locks need fcntl")
async def test_a_run_is_not_deleted_beside_the_process_that_serves_the_ledger(tmp_path):
    ledger = tmp_path / "ledger"
    serving = FileMessenger(ledger)
    await serving.observe()
    await serving.post(env())
    observer = FileMessenger(ledger, exclusive=False)
    await observer.observe()
    for refused in (observer.check_deletable, observer.delete_run):
        with pytest.raises(RunDeletionRefused, match="그 프로그램의 화면에서 조작하세요"):
            await refused("r1")
    assert (ledger / "r1.jsonl").is_file() and len(await observer.history("r1")) == 1
    await serving.close()
    await observer.delete_run("r1")  # no process serves the ledger any more
    assert not (ledger / "r1.jsonl").exists()
    await observer.close()


async def test_a_ledger_file_that_cannot_be_removed_keeps_the_run(tmp_path, monkeypatch):
    messenger = FileMessenger(tmp_path / "ledger")
    await messenger.observe()
    await messenger.post(env())

    def held(self, missing_ok=False):
        raise PermissionError(13, "in use", str(self))

    monkeypatch.setattr(Path, "unlink", held)
    with pytest.raises(RunDeletionRefused) as refused:
        await messenger.delete_run("r1")
    monkeypatch.undo()
    assert str(tmp_path / "ledger" / "r1.jsonl") in str(refused.value) and "권한이 없습니다" in str(refused.value)
    assert await messenger.list_runs() == ["r1"] and len(await messenger.history("r1")) == 1
    await messenger.close()


"""A runtime that is told to start no more handlers (an update of the program waits for the turns that run), and
the runs a new process resumes for the one it replaces."""

from __future__ import annotations

import asyncio

from src.domain.envelope import MsgType
from src.domain.work import RunView
from tests.conftest import ColdCacheMessenger, build_runtime


class _Slow:
    """A handler that runs until it is told to end."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.release = asyncio.Event()

    async def handle(self, env) -> None:
        self.seen.append(env.to)
        await self.release.wait()


class _Stub:
    def __init__(self) -> None:
        self.seen: list[str] = []

    async def handle(self, env) -> None:
        self.seen.append(env.to)


def _runtime(repo, **kw):
    built = build_runtime(repo, lambda *_: None, **kw)
    built[0].handlers["director"] = _Stub()  # the DIRECTIVE of a run is taken without an LLM turn
    return built


async def _start_run(rt, run: str = "r1") -> None:
    await rt.send(run, MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})


async def _until(condition) -> None:
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the condition did not come true")


async def test_a_held_runtime_ends_the_turns_that_run_and_starts_no_other(repo):
    rt, messenger, _, _ = _runtime(repo)
    slow, stub = _Slow(), _Stub()
    rt.handlers["mgr"], rt.handlers["pln"] = slow, stub
    await rt.start()
    await _start_run(rt)
    await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    await _until(lambda: slow.seen == ["mgr:develop"])
    assert rt.busy() == 1

    rt.hold()
    # a message that arrives while holding is not started, whoever it is for
    await rt.send("r1", MsgType.PLAN_REQUEST, "mgr:develop", "pln:develop", work_item="W1/develop")
    await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W2/develop")
    await asyncio.sleep(0.1)
    assert stub.seen == [] and slow.seen == ["mgr:develop"] and rt.busy() == 1
    slow.release.set()  # the turn that ran ends as usual
    await _until(lambda: rt.busy() == 0)
    assert stub.seen == []
    pending = RunView(await messenger.history("r1")).unacked_actionable()
    assert sorted(m.envelope.to for m in pending) == ["mgr:develop", "pln:develop"]  # kept for whoever goes on
    assert await rt.unfinished_runs() == ["r1"]

    await rt.release()  # the update was cancelled: this runtime goes on itself
    await rt.idle()
    assert stub.seen == ["pln:develop"] and slow.seen == ["mgr:develop", "mgr:develop"]
    await rt.stop()
    assert rt.errors == []


async def test_a_message_that_waited_in_a_mailbox_is_not_started_while_holding(repo):
    rt, messenger, _, _ = _runtime(repo)
    slow = _Slow()
    rt.handlers["mgr"] = slow
    await rt.start()
    await _start_run(rt)
    # two messages for one mailbox: the second waits behind the first
    await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W2/develop")
    await _until(lambda: slow.seen == ["mgr:develop"])
    rt.hold()
    slow.release.set()
    await _until(lambda: rt.busy() == 0)
    await asyncio.sleep(0.1)
    assert slow.seen == ["mgr:develop"]  # the queued one was taken out of the mailbox unprocessed
    assert len(RunView(await messenger.history("r1")).unacked_actionable()) == 1
    await rt.release()
    await rt.idle()
    assert slow.seen == ["mgr:develop", "mgr:develop"]
    await rt.stop()


async def test_a_new_process_resumes_the_runs_it_is_given_on_a_remote_history_too(repo):
    class GuildScan(ColdCacheMessenger):  # Discord-like: a restarted process resumes nothing by itself
        local_history = False

    messenger = GuildScan()
    messenger.deliver = False  # the old process posted and ended before processing
    rt, _, _, _ = _runtime(repo, messenger=messenger)
    for run in ("r1", "r2", "r3"):
        await _start_run(rt, run)
        await rt.send(run, MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    await rt.send("r3", MsgType.FINAL_REPORT, "director", "user", summary="done", payload={"title": "t"})

    messenger.deliver = True
    new, _, _, _ = _runtime(repo, messenger=messenger)
    stub = _Stub()
    new.handlers["mgr"] = stub
    await new.start(resume=["r1", "r3", "no-such-run"])  # r2 is not named, r3 has finished, one does not exist
    await new.idle()
    assert stub.seen == ["mgr:develop"] and messenger.loaded[:1] == ["r1"]
    assert "r2" not in messenger.loaded
    await new.stop()


async def test_the_runs_of_a_local_history_are_resumed_once(repo):
    """With ``workflow.auto_resume`` a local history is resumed as a whole: a run named again is not re-dispatched
    a second time."""
    rt, messenger, _, _ = _runtime(repo)
    messenger.deliver = False
    await _start_run(rt)
    await rt.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")
    messenger.deliver = True
    new, _, _, _ = _runtime(repo, messenger=messenger)
    stub = _Stub()
    new.handlers["mgr"] = stub
    calls: list[str] = []
    resume_pending = new.resume_pending

    async def counted(run: str) -> int:
        calls.append(run)
        return await resume_pending(run)

    new.resume_pending = counted  # type: ignore[method-assign]
    await new.start(resume=["r1"])
    await new.idle()
    assert calls == ["r1"] and stub.seen == ["mgr:develop"]
    await new.stop()

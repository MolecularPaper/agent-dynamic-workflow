"""Regressions of the adversarial performance audit (stage 3): a command that keeps writing after its
timeout, bounded command output, single-pass work-item states, cached rule files, thread-safe file listing."""

from __future__ import annotations

import asyncio
import sys
import time

from adw.domain.envelope import Envelope, MsgType, StoredMessage
from adw.domain.work import RunView
from adw.orchestration.status import render_status
from adw.tools import shell
from adw.tools.fs import Sandbox, fs_tools
from tests.conftest import build_runtime, sh

STREAM = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()\n"


async def test_a_timed_out_command_that_keeps_writing_returns_promptly(tmp_path):
    """communicate() cancelled by the timeout left no reader on the pipe; Process.wait() then waited for the
    pipe forever while the child kept writing (the Worker's mailbox hung with the message unacked)."""
    started = time.monotonic()
    code, out = await asyncio.wait_for(shell.run_argv([sys.executable, "-c", STREAM], tmp_path, 1), timeout=15)
    assert code == 124 and "timed out" in out
    assert time.monotonic() - started < 8


async def test_command_output_is_bounded_but_keeps_head_and_tail(tmp_path):
    script = "import sys\nsys.stdout.write('HEAD' + 'x' * 3_000_000 + 'TAIL')\n"
    code, out = await shell.run_argv([sys.executable, "-c", script], tmp_path, 30)
    assert code == 0 and out.startswith("HEAD") and out.endswith("TAIL")
    assert len(out) < 2 * shell.OUTPUT_KEEP + 200 and "bytes of output dropped" in out
    code, out = await shell.run_argv([sys.executable, "-c", "print('small')"], tmp_path, 30)
    assert (code, out) == (0, "small\n")


def test_latest_states_matches_the_per_item_scan_and_the_status_document():
    run = "r20260930-000000-abcd"
    envs = [Envelope(run=run, type=MsgType.DIRECTIVE, sender="user", to="director", summary="d",
                     payload={"instruction": "x", "base_branch": "main"})]
    for i in range(1, 30):
        wi = f"W{i}"
        envs.append(Envelope(run=run, type=MsgType.WORK_ORDER, sender="director", to="div:e", work_item=wi, summary="w"))
        envs.append(Envelope(run=run, type=MsgType.SUBMISSION, sender="div:e", to="director", work_item=wi, summary="s"))
        envs.append(Envelope(run=run, type=MsgType.REVIEW, sender="director", to="div:e", work_item=wi, summary="r",
                             payload={"verdict": "APPROVE" if i % 2 else "FEEDBACK"}))
        envs.append(Envelope(run=run, type=MsgType.REVIEW, sender="director", to="div:e", work_item=wi, summary="p",
                             payload={"verdict": "FEEDBACK", "scope": "plan"}))  # not a state event
    view = RunView([StoredMessage(envelope=e, acked=True, message_id=e.id) for e in envs])
    states = view.latest_states()
    for i in range(1, 30):
        assert states[f"W{i}"] is view.latest_state(f"W{i}")
    text = render_status(view)
    assert "- `W1` → REVIEW APPROVE" in text and "- `W2` → REVIEW FEEDBACK" in text


async def test_rule_files_are_read_once_per_change_and_quoted_before_the_header(repo, monkeypatch):
    from adw.agents.schemas import FinalReport

    (repo / "AGENTS.md").write_text("Use tabs.\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "rules", cwd=repo)
    prompts: list[str] = []

    def responder(request, step):
        prompts.append(str(request.messages[-1].content))
        return [("submit", {"title": "t", "summary": "s", "details": "d", "risks": []})]

    rt, messenger, _, _ = build_runtime(repo, responder)
    await messenger.start(lambda _m: asyncio.sleep(0))
    run = await rt.start_run("main", "x")
    ctx = await rt.context(run)
    shows = {"n": 0}
    original = rt.git.read_file

    async def counting(ref, path):
        shows["n"] += 1
        return await original(ref, path)

    monkeypatch.setattr(rt.git, "read_file", counting)
    for _ in range(3):
        await rt.llm(ctx, "director", "test", "write the report", FinalReport)
    assert shows["n"] == 1  # the same rules were not read again
    assert all("Use tabs." in p and p.rstrip().endswith("]") and p.index("Use tabs.") < p.index("[adw turn=") for p in prompts)
    # a new rule file on the run branch is picked up
    await rt.git.commit_file(ctx.work_branch, "AGENTS.md", "Use spaces.\n", "rules")
    await rt.llm(ctx, "director", "test", "write the report", FinalReport)
    assert shows["n"] == 2 and "Use spaces." in prompts[-1]


async def test_file_listing_runs_off_the_event_loop_and_excludes_links(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("x = 1\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text("ref\n")
    (tmp_path / "link.py").symlink_to(tmp_path / "src/a.py")
    (tmp_path / "outside").symlink_to("/etc")
    assert [rel for rel, _ in Sandbox(tmp_path).iter_files()] == ["src/a.py"]
    for i in range(3000):  # enough work for the thread to run while the loop keeps ticking
        (tmp_path / "src" / f"f{i}.txt").write_text("y\n")
    tools = {t.name: t.func for t in fs_tools(tmp_path, writable=False)}
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.001)
            ticks += 1

    task = asyncio.create_task(ticker())
    for _ in range(5):
        assert await tools["list_files"]("*.py") == "src/a.py"
        assert await tools["grep"]("x = 1", "*.py") == "src/a.py:1: x = 1"
    task.cancel()
    assert ticks >= 1  # the loop kept running while the listing ran in a thread

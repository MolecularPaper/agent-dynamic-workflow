"""Regressions of the adversarial architecture audit (stage 4): the messenger factory, organization changes
committed before they are visible, the Management model checked by provider kind, and the usage-limit
contract of the turn loop."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from adw.agents.executor import AgentExecutor, UsageLimitReached
from adw.agents.schemas import ReviewDecision
from adw.config import AdwConfig, DiscordConfig
from adw.domain.org import REGISTRY_PATH, OrgRegistry
from adw.errors import SetupError
from adw.gitops.service import GitError
from adw.llm.base import UsageLimitError
from adw.llm.fake_provider import FakeProvider
from adw.messaging.base import CommandSink, Messenger
from adw.messaging.factory import build_messenger
from adw.messaging.memory_transport import InMemoryMessenger
from tests.conftest import build_runtime, fake_catalog


def test_messenger_factory_follows_the_configured_type():
    cfg = AdwConfig(project="demo")
    cfg.messenger.type = "memory"
    assert isinstance(build_messenger(cfg), InMemoryMessenger)
    cfg.messenger.type = "discord"
    cfg.messenger.discord = DiscordConfig(guild_id=42)
    serving = build_messenger(cfg)
    observing = build_messenger(cfg, observe_only=True)
    assert type(serving).__name__ == "DiscordMessenger" and serving.register_commands is True
    assert observing.register_commands is False and observing.tree.get_commands() == []
    cfg.messenger.type = "carrier-pigeon"  # type: ignore[assignment] - a hand-edited config
    with pytest.raises(SetupError, match="messenger.type"):
        build_messenger(cfg)


def test_the_runtime_satisfies_the_command_sink_the_transports_need(repo):
    """``CommandSink`` lives next to the ``Messenger`` port: a transport never imports the runtime."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    sink: CommandSink = rt  # structural check (pyright) plus the runtime attributes at run time
    assert all(callable(getattr(sink, n)) for n in ("start_run", "answer", "cancel", "status", "resume_command"))
    assert isinstance(messenger, Messenger) and messenger.commands is None
    messenger.commands = rt
    # importing the transports must not pull the orchestration package in (fresh interpreter: sys.modules)
    code = ("import sys, adw.messaging.discord_transport, adw.messaging.memory_transport, adw.messaging.factory; "
            "bad = [m for m in sys.modules if m.startswith('adw.orchestration')]; assert not bad, bad")
    subprocess.run([sys.executable, "-c", code], check=True)


async def test_a_failed_registry_commit_leaves_the_organization_unchanged(repo):
    """The registry is committed *before* the in-memory organization is swapped: when the commit fails the
    message stays unacked and its retry starts from the committed organization, not from a phantom one."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    await messenger.start(lambda _m: asyncio.sleep(0))
    run = await rt.start_run("main", "x")
    ctx = await rt.context(run)
    before = ctx.org.to_yaml()

    async def failing_commit(*_a, **_k):
        raise GitError("disk full")

    rt.git.commit_file = failing_commit  # type: ignore[method-assign]
    with pytest.raises(GitError):
        await rt.apply_org(ctx, lambda org: org.add_team("develop", "extra", "Extra", "python"), "add a team")
    assert ctx.org.to_yaml() == before
    committed = OrgRegistry.from_yaml(await rt.git.read_file(ctx.work_branch, REGISTRY_PATH))
    assert not any(t.id == "extra" for d in committed.departments for t in d.teams)


async def test_usage_limit_in_the_turn_loop_pauses_like_the_agent_loop():
    """A provider that raises ``UsageLimitError`` from ``complete`` (the turn loop) must surface as
    ``UsageLimitReached`` with ``resets_at``, exactly like an agent-loop provider, so the runtime pauses the
    run instead of failing the message."""

    class Limited(FakeProvider):
        async def complete(self, request):
            raise UsageLimitError("plan exhausted", resets_at=1234.5)

    ex = AgentExecutor({"fake": Limited(lambda r, s: "no")}, fake_catalog(), max_turns=3)
    with pytest.raises(UsageLimitReached) as info:
        await ex.run(agent="a", model="claude-opus-5-5", system="s", prompt="p", output=ReviewDecision)
    assert info.value.resets_at == 1234.5 and info.value.usage is not None

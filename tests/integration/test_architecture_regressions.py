"""Regressions of the adversarial architecture audit (stage 4): the messenger factory, organization changes
committed before they are visible, the Management model checked by provider kind, and the usage-limit
contract of the turn loop. Also the import rule of CLAUDE.md: no re-exports."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from src.agents.executor import AgentExecutor, UsageLimitReached
from src.agents.schemas import ReviewDecision
from src.config import AdwConfig, DiscordConfig
from src.domain.org import REGISTRY_PATH, OrgRegistry
from src.errors import SetupError
from src.gitops.service import GitError
from src.llm.base import UsageLimitError
from src.llm.fake_provider import FakeProvider
from src.messaging.base import CommandSink, Messenger
from src.messaging.factory import build_messenger
from src.messaging.memory_transport import InMemoryMessenger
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
    assert serving.category == observing.category == "demo"  # the project name unless a category is configured
    cfg.messenger.discord.category = "team-a"
    assert build_messenger(cfg).category == "team-a"
    cfg.messenger.type = "carrier-pigeon"  # type: ignore[assignment] - a hand-edited config
    with pytest.raises(SetupError, match="'메신저 종류'에 알 수 없는 값"):
        build_messenger(cfg)


def test_the_runtime_satisfies_the_command_sink_the_transports_need(repo):
    """``CommandSink`` lives next to the ``Messenger`` port: a transport never imports the runtime."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    sink: CommandSink = rt  # structural check (pyright) plus the runtime attributes at run time
    assert all(callable(getattr(sink, n)) for n in ("start_run", "answer", "cancel", "status", "resume_command"))
    assert isinstance(messenger, Messenger) and messenger.commands is None
    messenger.commands = rt
    # importing the transports must not pull the orchestration package in (fresh interpreter: sys.modules)
    code = ("import sys, src.messaging.discord_transport, src.messaging.memory_transport, src.messaging.factory; "
            "bad = [m for m in sys.modules if m.startswith('src.orchestration')]; assert not bad, bad")
    subprocess.run([sys.executable, "-c", code], check=True)


async def test_a_failed_registry_commit_leaves_the_organization_unchanged(repo):
    """The registry is committed *before* the in-memory organization is swapped: when the commit fails the
    message stays unacked and its retry starts from the committed organization, not from a phantom one."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    await messenger.observe()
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


_ROOT = Path(__file__).resolve().parents[2]
_FIRST_PARTY = {"src": _ROOT / "src", "tests": _ROOT / "tests"}


def _module_file(module: str) -> Path | None:
    """The source file of a first-party module, or None for anything else."""
    top, *rest = module.split(".")
    if top not in _FIRST_PARTY:
        return None
    base = _FIRST_PARTY[top].joinpath(*rest)
    return next((c for c in (base.with_suffix(".py"), base / "__init__.py") if c.is_file()), None)


def _defined_names(path: Path) -> set[str]:
    """Names the module binds itself at module level: definitions and assignments, not imports."""
    names: set[str] = set()

    def visit(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
            elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                for field in ("body", "orelse", "finalbody"):
                    visit(getattr(node, field, []))
                for handler in getattr(node, "handlers", []):
                    visit(handler.body)

    visit(ast.parse(path.read_text(encoding="utf-8")).body)
    return names


def test_names_are_imported_from_the_module_that_defines_them():
    """``from src.x import Y`` names the module that defines ``Y``, and ``__all__`` lists only a module's own
    names (CLAUDE.md: no re-exports)."""
    defined: dict[Path, set[str]] = {}
    violations: list[str] = []
    for top, base in _FIRST_PARTY.items():
        for path in sorted(base.rglob("*.py")):
            where = path.relative_to(_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not (isinstance(node, ast.ImportFrom) and node.level == 0 and node.module):
                    continue
                target = _module_file(node.module)
                if target is None:
                    continue
                own = defined.setdefault(target, _defined_names(target))
                for alias in node.names:
                    is_submodule = _module_file(f"{node.module}.{alias.name}") is not None
                    if not is_submodule and alias.name not in own:
                        violations.append(f"{where}:{node.lineno}: {alias.name} is not defined in {node.module}")
            if top != "src":
                continue
            own = defined.setdefault(path, _defined_names(path))
            for node in tree.body:
                if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
                    listed = [e.value for e in getattr(node.value, "elts", []) if isinstance(e, ast.Constant)]
                    violations += [f"{where}:{node.lineno}: __all__ lists {name}, defined elsewhere"
                                   for name in listed if name not in own]
    assert violations == []

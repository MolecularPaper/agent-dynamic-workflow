from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from adw.agents.executor import AgentExecutor
from adw.config import AdwConfig, ProviderConfig
from adw.gitops.service import GitService
from adw.llm.catalog import ModelCatalog, ModelInfo
from adw.llm.fake_provider import FakeProvider
from adw.llm.router import ModelRouter
from adw.messaging.memory_transport import InMemoryMessenger
from adw.orchestration.runtime import Runtime

# How long an integration test waits for a whole scripted run. A bound, not an expectation: such a run takes a
# few seconds on a developer machine and 20 to 50 on the third test run's host (two shared vCPUs, the
# organization building next to the tests), where 60 seconds failed two full runs of the suite.
RUN_TIMEOUT = 240


def sh(*args: str, cwd: Path) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=path)
    sh("git", "config", "user.email", "t@example.com", cwd=path)
    sh("git", "config", "user.name", "tester", cwd=path)
    (path / "README.md").write_text("# demo\n")
    sh("git", "add", "-A", cwd=path)
    sh("git", "commit", "-qm", "init", cwd=path)
    remote = tmp_path / "remote.git"
    sh("git", "init", "-q", "--bare", str(remote), cwd=tmp_path)
    sh("git", "remote", "add", "origin", str(remote), cwd=path)
    return path


def fake_catalog() -> ModelCatalog:
    return ModelCatalog([
        ModelInfo(id="claude-opus-5-5", provider="fake", performance_score=95, price_in=5, price_out=25,
                  supports_effort=True, context=1_000_000, domains=["general"]),
        ModelInfo(id="dept-model", provider="fake", performance_score=85, price_in=2, price_out=10,
                  context=200_000, domains=["general"]),
        ModelInfo(id="team-model", provider="fake", performance_score=70, price_in=1, price_out=5,
                  context=200_000, domains=["general"]),
    ])


class ColdCacheMessenger(InMemoryMessenger):
    """Like DiscordMessenger after a restart: a run's history is empty until load_run fetches it."""

    def __init__(self):
        super().__init__()
        self.loaded: list[str] = []

    async def history(self, run):
        return await super().history(run) if run in self.loaded else []

    async def load_run(self, run):
        self.loaded.append(run)


class PRMock:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def create(self, remote_url: str, head: str, base: str, title: str, body: str) -> str:
        self.calls.append({"remote": remote_url, "head": head, "base": base, "title": title, "body": body})
        return "https://github.com/example/demo/pull/1"


def build_runtime(repo: Path, responder, messenger: InMemoryMessenger | None = None, budget: float = 1000.0,
                  git: GitService | None = None, *, retry_backoff: list[float] | None = None,
                  extra_providers: dict[str, FakeProvider] | None = None, catalog: ModelCatalog | None = None,
                  trace_dir: Path | None = None, ownership: str = "off"
                  ) -> tuple[Runtime, InMemoryMessenger, FakeProvider, PRMock]:
    """A runtime over FakeProvider(s). ``retry_backoff`` defaults to ``[]`` (a provider that keeps failing leaves
    its message pending until ``resume``, as the older tests expect); ``extra_providers`` adds named fake
    providers for the models of ``catalog`` that name them (multi-provider tests). ``ownership`` defaults to
    ``off``: the scripted scenarios plan free-form (two workers edit one file on purpose, to exercise the
    conflict path); the tests of the ownership rules pass ``enforce``, the configuration default."""
    cfg = AdwConfig(project="demo")
    cfg.models.providers = {"fake": ProviderConfig(kind="fake"),
                            **{name: ProviderConfig(kind="fake") for name in (extra_providers or {})}}
    cfg.workflow.budget_usd = budget
    cfg.workflow.retry_backoff_minutes = retry_backoff or []
    cfg.workflow.handler_retry_seconds = 0.0  # a failed handler's next attempt follows at once in tests
    cfg.workflow.ownership = ownership  # type: ignore[assignment]
    catalog = catalog or fake_catalog()
    provider = FakeProvider(responder)
    providers = {"fake": provider, **(extra_providers or {})}
    trace = None
    if trace_dir is not None:
        from adw.agents.trace import TraceWriter

        trace = TraceWriter(trace_dir)
    executor = AgentExecutor(providers, catalog, max_turns=10, retry_delays=(0,), trace=trace)
    router = ModelRouter(catalog, set(providers), cfg.models.management_model)
    messenger = messenger or InMemoryMessenger()
    git = git or GitService(repo, repo.parent / "worktrees")
    pr = PRMock()
    rt = Runtime(config=cfg, messenger=messenger, git=git, executor=executor, router=router, pr_creator=pr)
    return rt, messenger, provider, pr

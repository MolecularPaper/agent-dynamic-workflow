"""Desktop application: the controller (project, runtime start/stop) and the settings, secrets and app
endpoints of a dashboard that starts without a runtime."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import yaml

from adw.config import CONFIG_PATH, AdwConfig
from adw.dashboard.server import DashboardServer
from adw.dashboard.settings import form_sections, json_safe
from adw.desktop.controller import AppController
from adw.llm.fake_provider import FakeProvider
from adw.messaging.memory_transport import InMemoryMessenger
from adw.secrets import SecretStore
from tests.conftest import fake_catalog, sh


def _fake_project(repo: Path, monkeypatch) -> None:
    """A memory-messenger configuration and a fake Claude provider, so `serve` mode starts without a key."""
    (repo / CONFIG_PATH).parent.mkdir(exist_ok=True)
    (repo / CONFIG_PATH).write_text(yaml.safe_dump({"project": "demo", "messenger": {"type": "memory"}}))
    provider = FakeProvider(lambda *_: (_ for _ in ()).throw(AssertionError))  # no agent turn runs in these tests
    monkeypatch.setattr("adw.agents.factory.build_providers", lambda cfg, catalog: {"anthropic": provider, "fake": provider})


class _Desktop:
    def __init__(self, tmp_path: Path, monkeypatch):
        self.messengers: list[InMemoryMessenger] = []

        def factory(cfg, mode):
            m = InMemoryMessenger()
            self.messengers.append(m)
            return m

        monkeypatch.setattr("adw.agents.factory.load_catalog", lambda cfg, root: fake_catalog())
        self.ctl = AppController(state_path=tmp_path / "home/desktop.json", secrets=SecretStore(tmp_path / "home/secrets.yaml"),
                                 messenger_factory=factory)
        self.server = DashboardServer(None, port=0, live=False, controller=self.ctl)
        self.ctl.server = self.server

    async def __aenter__(self):
        self.client = httpx.AsyncClient(base_url=await self.server.start())
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()
        await self.ctl.shutdown()
        await self.server.stop()

    async def wait_runtime(self, state: str) -> dict:
        for _ in range(200):
            status = (await self.client.get("/api/app/status")).json()
            if status["runtime"]["state"] == state:
                return status
            await asyncio.sleep(0.02)
        raise AssertionError(f"runtime did not reach {state}: {status}")


async def test_without_a_runtime_only_the_app_and_settings_endpoints_work(tmp_path, monkeypatch, repo):
    async with _Desktop(tmp_path, monkeypatch) as d:
        for path in ("/api/overview", "/api/runs/r1", "/api/org", "/api/models"):
            res = await d.client.get(path)
            assert res.status_code == 409 and res.json()["runtime_stopped"] is True, path
        assert (await d.client.post("/api/runs", json={"instruction": "x"})).status_code == 409
        status = (await d.client.get("/api/app/status")).json()
        assert status["desktop"] is True and status["project"] is None and status["runtime"]["running"] is False
        assert (await d.client.get("/api/settings")).status_code == 409  # no project yet
        assert (await d.client.get("/")).status_code == 200

        # A directory that is not a repository is refused; a repository is opened and initialised.
        res = await d.client.post("/api/app/project", json={"path": str(tmp_path)})
        assert res.status_code == 400 and "git repository" in res.json()["error"]
        res = await d.client.post("/api/app/project", json={"path": str(repo)})
        assert res.status_code == 200, res.text
        assert res.json()["created"] == [".adw/config.yaml", ".adw/org/registry.yaml"]
        assert yaml.safe_load((repo / CONFIG_PATH).read_text())["project"] == repo.name
        assert d.ctl.state_path.exists() and str(repo.resolve()) in d.ctl.state_path.read_text()

        # The folder picker fallback lists directories only and marks repositories.
        (tmp_path / "plain").mkdir()
        (tmp_path / ".hidden").mkdir()
        (tmp_path / "file.txt").write_text("x")
        res = await d.client.get("/api/app/browse", params={"path": str(tmp_path)})
        entries = {e["name"]: e["git"] for e in res.json()["entries"]}
        assert entries == {"home": False, "plain": False, "project": True, "remote.git": False}  # bare: no .git
        assert (await d.client.get("/api/app/browse", params={"path": str(tmp_path / "file.txt")})).status_code == 400
        assert (await d.client.post("/api/app/pick-folder", json={})).json() == {"path": None}  # no window


async def test_settings_are_read_from_and_written_to_the_config_file(tmp_path, monkeypatch, repo):
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        res = await d.client.get("/api/settings")
        body = res.json()
        assert body["exists"] and body["restart_required"] is False
        assert body["config"]["messenger"]["discord"]["guild_id"] == "123456789012345678"  # example id, as text
        fields = {f["path"]: f for s in body["form"] for f in s["fields"]}
        assert fields["messenger.discord.guild_id"]["type"] == "integer" and fields["messenger.discord.guild_id"]["nullable"]
        assert fields["models.strategy"]["choices"] == ["cost_efficient", "balanced", "quality_first"]
        assert fields["checks.commands"]["type"] == "string_list"
        providers = fields["models.providers"]
        assert providers["type"] == "providers" and set(providers["fixed"]) == {"anthropic", "openai", "gemini"}
        assert "fake" not in next(f for f in providers["fields"] if f["path"] == "kind")["choices"]
        assert "sk-" not in res.text

        # Large ids arrive as strings (JavaScript numbers round above 2^53) and are read back as ints.
        cfg = body["config"]
        cfg["messenger"]["discord"]["guild_id"] = "987654321098765432"
        cfg["workflow"]["budget_usd"] = 42.5
        cfg["models"]["strategy"] = "quality_first"
        cfg["models"]["providers"]["deepseek"] = {"kind": "openai_compat", "api_key_env": "DEEPSEEK_API_KEY",
                                                  "base_url": "https://api.deepseek.com", "max_tokens_param": "max_tokens"}
        res = await d.client.post("/api/settings", json={"config": cfg})
        assert res.status_code == 200, res.text
        saved = AdwConfig.load(repo)
        assert saved.messenger.discord.guild_id == 987654321098765432 and saved.workflow.budget_usd == 42.5
        assert saved.models.strategy == "quality_first" and saved.models.providers["deepseek"].base_url == "https://api.deepseek.com"
        assert json_safe({"a": 987654321098765432, "b": [1, True, 2.5]}) == {"a": "987654321098765432", "b": [1, True, 2.5]}

        cfg["workflow"]["budget_usd"] = "abc"
        res = await d.client.post("/api/settings", json={"config": cfg})
        assert res.status_code == 400
        assert res.json()["errors"][0]["loc"] == "workflow.budget_usd"
        assert AdwConfig.load(repo).workflow.budget_usd == 42.5  # the file is untouched
        assert (await d.client.post("/api/settings", json={"config": "nope"})).status_code == 400

        # A broken file still yields a form (defaults) with the parse error, so it can be repaired.
        (repo / CONFIG_PATH).write_text("project: [\n")
        body = (await d.client.get("/api/settings")).json()
        assert body["error"] and body["config"]["workflow"]["budget_usd"] == 20.0
        assert form_sections(AdwConfig())[0]["fields"][0]["path"] == "project"


async def test_secrets_endpoint_reports_status_only_and_restricts_names(tmp_path, monkeypatch, repo):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-from-shell-0001")
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        res = await d.client.get("/api/secrets")
        rows = {r["name"]: r for r in res.json()["secrets"]}
        assert rows["OPENAI_API_KEY"]["source"] == "environment" and rows["OPENAI_API_KEY"]["hint"] == "…0001"
        assert rows["DEEPSEEK_API_KEY"]["set"] is False  # the example config declares the deepseek provider
        assert "sk-openai-from-shell-0001" not in res.text

        res = await d.client.post("/api/secrets", json={"name": "DEEPSEEK_API_KEY", "value": "sk-deepseek-0123456789"})
        assert res.status_code == 200, res.text
        assert "sk-deepseek-0123456789" not in res.text
        rows = {r["name"]: r for r in res.json()["secrets"]}
        assert rows["DEEPSEEK_API_KEY"] == {"name": "DEEPSEEK_API_KEY", "used_by": ["models.providers.deepseek"],
                                            "set": True, "source": "store", "hint": "…6789"}
        import os

        assert os.environ["DEEPSEEK_API_KEY"] == "sk-deepseek-0123456789"
        monkeypatch.delenv("DEEPSEEK_API_KEY")  # keep the test's environment clean afterwards
        assert d.ctl.secrets.load() == {"DEEPSEEK_API_KEY": "sk-deepseek-0123456789"}
        assert d.server.secrets is d.ctl.secrets and not Path.home().joinpath(".adw/secrets.yaml").exists()

        res = await d.client.post("/api/secrets", json={"name": "PATH", "value": "/tmp"})
        assert res.status_code == 400 and "not a variable the configuration refers to" in res.json()["error"]
        res = await d.client.post("/api/secrets", json={"name": "OPENAI_API_KEY", "delete": True})
        assert res.status_code == 409  # comes from the environment, not from the store
        res = await d.client.post("/api/secrets", json={"name": "DEEPSEEK_API_KEY", "delete": True})
        assert res.status_code == 200 and d.ctl.secrets.load() == {}
        res = await d.client.post("/api/secrets", json={"name": "DEEPSEEK_API_KEY", "value": " "})
        assert res.status_code == 400


async def test_runtime_starts_and_stops_from_the_app_panel(tmp_path, monkeypatch, repo):
    _fake_project(repo, monkeypatch)
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        assert (await d.client.post("/api/app/runtime/start", json={"mode": "bogus"})).status_code == 400
        res = await d.client.post("/api/app/runtime/start", json={"mode": "serve"})
        assert res.status_code == 200, res.text
        status = await d.wait_runtime("running")
        assert status["runtime"]["running"] and status["live"] is True
        assert (await d.client.get("/api/settings")).json()["restart_required"] is True

        res = await d.client.post("/api/runs", json={"base_branch": "main", "instruction": "hello"})
        assert res.status_code == 200, res.text
        run = res.json()["run"]
        overview = (await d.client.get("/api/overview")).json()
        assert [r["run"] for r in overview["runs"]] == [run] and overview["health"]["live"] is True
        assert d.ctl.state_path.exists() and '"auto_start": true' in d.ctl.state_path.read_text()

        res = await d.client.post("/api/app/runtime/stop", json={})
        assert res.status_code == 200 and res.json()["runtime"]["running"] is False
        assert (await d.client.get("/api/overview")).status_code == 409

        # observe mode: the messenger is started with a no-op handler and the dashboard is not live
        res = await d.client.post("/api/app/runtime/start", json={"mode": "observe"})
        status = await d.wait_runtime("running")
        assert status["live"] is False and len(d.messengers) == 2
        res = await d.client.post("/api/app/runtime/restart", json={})
        status = await d.wait_runtime("running")
        assert len(d.messengers) == 3


async def test_a_start_failure_is_reported_in_the_status_and_the_app_stays_up(tmp_path, monkeypatch, repo):
    """The example config (discord, no key) cannot start `serve`: the error must end in the panel, not
    kill the process, and the dashboard keeps answering."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        (repo / CONFIG_PATH).write_text(yaml.safe_dump({"project": "demo", "messenger": {"type": "memory"}}))
        await d.client.post("/api/app/runtime/start", json={"mode": "serve"})
        status = await d.wait_runtime("error")
        assert "Management agents require Claude" in status["runtime"]["error"]
        assert (await d.client.get("/api/settings")).status_code == 200
        # a second attempt after fixing the config works
        _fake_project(repo, monkeypatch)
        await d.client.post("/api/app/runtime/start", json={})
        assert (await d.wait_runtime("running"))["runtime"]["error"] is None


def test_controller_state_survives_a_restart_and_ignores_a_vanished_project(tmp_path, repo):
    ctl = AppController(state_path=tmp_path / "desktop.json", secrets=SecretStore(tmp_path / "s.yaml"))
    ctl.project, ctl.mode, ctl.auto_start = repo, "observe", False
    ctl.save_state()
    again = AppController(state_path=tmp_path / "desktop.json", secrets=SecretStore(tmp_path / "s.yaml"))
    again.load_state()
    assert (again.project, again.mode, again.auto_start) == (repo, "observe", False)
    sh("rm", "-rf", str(repo / ".git"), cwd=tmp_path)
    gone = AppController(state_path=tmp_path / "desktop.json")
    gone.load_state()
    assert gone.project is None
    (tmp_path / "desktop.json").write_text("not json")
    AppController(state_path=tmp_path / "desktop.json").load_state()  # no exception

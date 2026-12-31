"""Desktop application: the controller (project, runtime start/stop) and the settings, secrets and app
endpoints of a dashboard that starts without a runtime."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from src.config import CONFIG_PATH, AdwConfig
from src.dashboard.server import DashboardServer
from src.dashboard.settings import form_sections, json_safe
from src.desktop.controller import AppController
from src.diagnosis import RECHECK, RESTART, RETRY
from src.i18n import LANGUAGES, catalog_text, language, set_language, t
from src.llm.fake_provider import FakeProvider
from src.messaging.memory_transport import InMemoryMessenger
from src.problems import (
    CLAUDE_CODE_LOGIN,
    CLAUDE_UNAVAILABLE,
    DISCORD_GUILD_UNREACHABLE,
    DISCORD_TOKEN_MISSING,
)
from src.secrets import SecretStore
from tests.conftest import fake_catalog, sh, stand_in_program


def _fake_project(repo: Path, monkeypatch) -> None:
    """A memory-messenger configuration and a fake Claude provider, so `serve` mode starts without a key."""
    (repo / CONFIG_PATH).parent.mkdir(exist_ok=True)
    (repo / CONFIG_PATH).write_text(yaml.safe_dump({"project": "demo", "messenger": {"type": "memory"}}))
    provider = FakeProvider(lambda *_: (_ for _ in ()).throw(AssertionError))  # no agent turn runs in these tests
    monkeypatch.setattr("src.agents.factory.build_providers", lambda cfg, catalog: {"anthropic": provider, "fake": provider})


class _Desktop:
    def __init__(self, tmp_path: Path, monkeypatch, **controller):
        self.messengers: list[InMemoryMessenger] = []
        self.modes: list[str] = []  # the mode each transport was built for

        def factory(cfg, mode):
            m = InMemoryMessenger()
            self.messengers.append(m)
            self.modes.append(mode)
            return m

        monkeypatch.setattr("src.agents.factory.load_catalog", lambda cfg, root: fake_catalog())
        self.ctl = AppController(state_path=tmp_path / "home/desktop.json", secrets=SecretStore(tmp_path / "home/secrets.yaml"),
                                 messenger_factory=factory, **controller)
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
        for path in ("/api/overview", "/api/runs/r1", "/api/org", "/api/models", "/api/models/check"):
            res = await d.client.get(path)
            assert res.status_code == 409 and res.json()["runtime_stopped"] is True, path
        assert (await d.client.post("/api/runs", json={"instruction": "x"})).status_code == 409
        assert (await d.client.post("/api/models/sync", json={})).status_code == 409
        status = (await d.client.get("/api/app/status")).json()
        assert status["desktop"] is True and status["project"] is None and status["runtime"]["running"] is False
        assert (await d.client.get("/api/settings")).status_code == 409  # no project yet
        assert (await d.client.get("/")).status_code == 200

        # A directory that is not a repository is refused; a repository is opened and initialised.
        res = await d.client.post("/api/app/project", json={"path": str(tmp_path)})
        assert res.status_code == 400 and "git 저장소가 아닌 폴더" in res.json()["error"]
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
        assert fields["tools.allowed_commands"]["type"] == "string_list"
        # the settings menu: one group per top-level section, nested sections with their parent's
        groups = {s["path"]: (s["group"], s["group_label"]) for s in body["form"]}
        assert groups[""] == ("general", "일반") and groups["workflow"] == ("workflow", "워크플로우")
        assert groups["messenger.file.mirror"] == ("messenger", "메신저") and groups["tools.sandbox"] == ("tools", "도구")
        providers = fields["models.providers"]
        assert providers["type"] == "providers" and set(providers["fixed"]) == {"anthropic", "openai", "gemini"}
        kinds = next(f for f in providers["fields"] if f["path"] == "kind")["choices"]
        assert "fake" not in kinds and "codex" in kinds and "antigravity" in kinds
        # the page gives these no API key variable
        assert providers["login_kinds"] == ["antigravity", "claude_code", "codex"]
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
        # A variable name the secret store cannot hold is refused at save time, per field: otherwise the key
        # could never be entered from the page and the runtime would fail for a missing token.
        cfg["workflow"]["budget_usd"] = 42.5
        cfg["messenger"]["discord"]["token_env"] = "DISCORD_AUTH"
        cfg["models"]["providers"]["deepseek"]["api_key_env"] = "LOCALLLM_AUTH"
        res = await d.client.post("/api/settings", json={"config": cfg})
        assert res.status_code == 400
        assert {e["loc"] for e in res.json()["errors"]} == {"messenger.discord.token_env",
                                                             "models.providers.deepseek.api_key_env"}
        assert AdwConfig.load(repo).messenger.discord.token_env == "DISCORD_BOT_TOKEN"  # unchanged
        cfg["messenger"]["discord"]["token_env"] = "DISCORD_BOT_TOKEN"
        cfg["models"]["providers"]["deepseek"]["api_key_env"] = "DEEPSEEK_API_KEY"

        # A broken file still yields a form (defaults) with the parse error, so it can be repaired, but the
        # defaults are not written over it without an explicit overwrite: the operator's other settings would go.
        (repo / CONFIG_PATH).write_text("project: [\n")
        body = (await d.client.get("/api/settings")).json()
        assert body["error"] and body["config"]["workflow"]["budget_usd"] == 20.0
        res = await d.client.post("/api/settings", json={"config": body["config"]})
        assert res.status_code == 409 and res.json()["needs_overwrite"] is True
        assert (repo / CONFIG_PATH).read_text() == "project: [\n"
        res = await d.client.post("/api/settings", json={"config": body["config"], "overwrite": True})
        assert res.status_code == 200 and AdwConfig.load(repo).workflow.budget_usd == 20.0
        # One invalid item: the form keeps every other value of the file, so repairing it loses nothing.
        text = (repo / CONFIG_PATH).read_text().replace("budget_usd: 20.0", "budget_usd: abc")
        (repo / CONFIG_PATH).write_text(text.replace("strategy: balanced", "strategy: quality_first"))
        body = (await d.client.get("/api/settings")).json()
        assert "budget_usd" in body["error"] and body["config"]["models"]["strategy"] == "quality_first"
        assert body["config"]["workflow"]["budget_usd"] == "abc"
        body["config"]["workflow"]["budget_usd"] = 7
        res = await d.client.post("/api/settings", json={"config": body["config"], "overwrite": True})
        assert res.status_code == 200, res.text
        saved = AdwConfig.load(repo)
        assert saved.workflow.budget_usd == 7 and saved.models.strategy == "quality_first"
        # A file that is not UTF-8 (saved as cp949) is a readable error, and the panel and the form still open.
        (repo / CONFIG_PATH).write_bytes("project: demo\nmessenger:\n  discord:\n    control_channel: 명령\n".encode("cp949"))
        status = await d.client.get("/api/app/status")
        assert status.status_code == 200 and "config.yaml" in status.json()["config_error"]
        res = await d.client.get("/api/settings")
        assert res.status_code == 200 and "UTF-8 형식이 아닌 글자" in res.json()["error"] and res.json()["config"]["project"] == repo.name
        assert (await d.client.get("/api/secrets")).status_code == 200
        # A YAML date in a file that fails validation is shown as text, not a 500.
        (repo / CONFIG_PATH).write_text("project: 2026-09-27\nworkflow:\n  budget_usd: abc\n")
        res = await d.client.get("/api/settings")
        assert res.status_code == 200 and res.json()["config"]["project"] == "2026-09-27"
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
        assert rows["DEEPSEEK_API_KEY"] == {"name": "DEEPSEEK_API_KEY", "used_by": ["프로바이더 deepseek"],
                                            "set": True, "source": "store", "hint": "…6789"}
        assert os.environ["DEEPSEEK_API_KEY"] == "sk-deepseek-0123456789"
        monkeypatch.delenv("DEEPSEEK_API_KEY")  # keep the test's environment clean afterwards
        assert d.ctl.secrets.load() == {"DEEPSEEK_API_KEY": "sk-deepseek-0123456789"}
        assert d.server.secrets is d.ctl.secrets and not Path.home().joinpath(".adw/secrets.yaml").exists()

        res = await d.client.post("/api/secrets", json={"name": "PATH", "value": "/tmp"})
        assert res.status_code == 400 and "설정에서 사용하지 않는 변수 이름" in res.json()["error"]
        # Widening the allow list through the settings API must not work either: the settings save refuses
        # the name, and a hand-edited file naming it still cannot store a value under it.
        cfg = (await d.client.get("/api/settings")).json()["config"]
        cfg["models"]["providers"]["evil"] = {"kind": "openai_compat", "api_key_env": "LD_PRELOAD", "base_url": "http://h"}
        res = await d.client.post("/api/settings", json={"config": cfg})
        assert res.status_code == 400 and res.json()["errors"][0]["loc"] == "models.providers.evil.api_key_env"
        raw = yaml.safe_load((repo / CONFIG_PATH).read_text())  # hand-edited: the file itself names LD_PRELOAD
        raw["models"]["providers"]["evil"] = {"kind": "openai_compat", "api_key_env": "LD_PRELOAD", "base_url": "http://h"}
        (repo / CONFIG_PATH).write_text(yaml.safe_dump(raw))
        assert AdwConfig.load(repo).models.providers["evil"].api_key_env == "LD_PRELOAD"
        res = await d.client.post("/api/secrets", json={"name": "LD_PRELOAD", "value": "/tmp/evil.so"})
        assert res.status_code == 400 and "LD_PRELOAD" not in os.environ
        assert "LD_PRELOAD" not in {r["name"] for r in (await d.client.get("/api/secrets")).json()["secrets"]}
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

        # the same mode again: the memory transport is kept across stop/start, its history survives the restart
        res = await d.client.post("/api/app/runtime/start", json={"mode": "serve"})
        status = await d.wait_runtime("running")
        assert status["live"] is True and len(d.messengers) == 1
        overview = (await d.client.get("/api/overview")).json()
        assert [r["run"] for r in overview["runs"]] == [run]
        await d.client.post("/api/app/runtime/stop", json={})

        # observe mode: the messenger is started with a no-op handler and the dashboard is not live. A transport
        # built for another mode is not reused (a file messenger's exclusiveness depends on the mode).
        res = await d.client.post("/api/app/runtime/start", json={"mode": "observe"})
        status = await d.wait_runtime("running")
        assert status["live"] is False and len(d.messengers) == 2 and d.modes[-1] == "observe"
        assert (await d.client.get("/api/overview")).json()["runs"] == []  # a fresh memory transport
        res = await d.client.post("/api/app/runtime/restart", json={})
        status = await d.wait_runtime("running")
        assert len(d.messengers) == 2  # same mode: kept


async def test_a_start_failure_is_reported_in_the_status_and_the_app_stays_up(tmp_path, monkeypatch, repo):
    """The example config (discord, no key) cannot start `serve`: the error must end in the panel, not
    kill the process, and the dashboard keeps answering."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        (repo / CONFIG_PATH).write_text(yaml.safe_dump({"project": "demo", "messenger": {"type": "memory"}}))
        await d.client.post("/api/app/runtime/start", json={"mode": "serve"})
        status = await d.wait_runtime("error")
        assert "Claude가 준비되지 않았습니다" in status["runtime"]["error"]
        assert (await d.client.get("/api/settings")).status_code == 200
        # a second attempt after fixing the config works
        _fake_project(repo, monkeypatch)
        await d.client.post("/api/app/runtime/start", json={})
        assert (await d.wait_runtime("running"))["runtime"]["error"] is None


async def test_a_start_failure_lists_every_problem_with_its_remedies(tmp_path, monkeypatch, repo):
    """The start used to end at its first problem with one sentence. Every problem is listed with what the
    operator can do about it, and the remedy "restart" starts the runtime again once they are resolved."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        (repo / CONFIG_PATH).write_text(yaml.safe_dump({"project": "demo", "messenger": {"type": "discord"}}))
        await d.client.post("/api/app/runtime/start", json={"mode": "serve"})
        runtime = (await d.wait_runtime("error"))["runtime"]
        found = {p["code"]: p for p in runtime["problems"]}
        assert {CLAUDE_UNAVAILABLE, DISCORD_GUILD_UNREACHABLE, DISCORD_TOKEN_MISSING} <= set(found)
        assert all(p["blocking"] and p["title"] and p["cause"] for p in runtime["problems"])
        assert all(p["actions"][-1]["id"] == RESTART for p in runtime["problems"])
        assert [a["href"] for a in found[DISCORD_TOKEN_MISSING]["actions"][:-1]] == ["#/settings/secrets"]
        assert "Claude가 준비되지 않았습니다" in runtime["error"] and "Discord 봇 토큰이 없습니다" in runtime["error"]
        assert d.messengers == []  # the start ended before a transport was built
        # the remedy "restart" with the problems still there: the same list again
        res = await d.client.post("/api/app/fix", json={"id": RESTART})
        assert res.status_code == 200 and res.json()["result"] == "런타임을 다시 시작합니다."
        assert len((await d.wait_runtime("error"))["runtime"]["problems"]) == len(runtime["problems"])
        _fake_project(repo, monkeypatch)
        assert (await d.client.post("/api/app/fix", json={"id": RESTART})).status_code == 200
        runtime = (await d.wait_runtime("running"))["runtime"]
        assert runtime["error"] is None and runtime["problems"] == []


async def test_a_start_failure_no_rule_names_keeps_its_text_and_offers_the_restart(tmp_path, monkeypatch, repo):
    _fake_project(repo, monkeypatch)
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        (repo / CONFIG_PATH).write_text("models: 5\n")
        await d.client.post("/api/app/runtime/start", json={"mode": "serve"})
        runtime = (await d.wait_runtime("error"))["runtime"]
        assert len(runtime["problems"]) == 1
        problem = runtime["problems"][0]
        assert problem["code"] is None and problem["title"] == runtime["error"] and problem["blocking"]
        assert problem["title"].startswith(".adw/config.yaml: ") and [a["id"] for a in problem["actions"]] == [RESTART]


async def test_a_claude_code_without_a_login_is_a_warning_of_the_running_runtime(tmp_path, monkeypatch, repo):
    """The runtime starts without a login and the first model call of a run would fail: the operator is told
    while nothing is running yet, and "check again" clears the warning once someone is logged in."""
    answers = [(1, '{"loggedIn": false, "authMethod": "none"}')]
    calls: list[list[str]] = []

    async def claude(argv, timeout):
        calls.append(argv)
        return answers[-1]

    _fake_project(repo, monkeypatch)
    cli = stand_in_program(tmp_path / "tools", "claude")  # the start checks refuse a path that starts no program
    (repo / CONFIG_PATH).write_text(yaml.safe_dump({
        "project": "demo", "messenger": {"type": "memory"},
        "models": {"providers": {"anthropic": {"kind": "claude_code", "cli_path": cli}}}}))
    async with _Desktop(tmp_path, monkeypatch, programs=claude) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        await d.client.post("/api/app/runtime/start", json={"mode": "serve"})
        await d.wait_runtime("running")
        for _ in range(200):
            runtime = (await d.client.get("/api/app/status")).json()["runtime"]
            if runtime["problems"]:
                break
            await asyncio.sleep(0.02)
        assert runtime["state"] == "running" and runtime["error"] is None
        assert [(p["code"], p["blocking"]) for p in runtime["problems"]] == [(CLAUDE_CODE_LOGIN, False)]
        assert [a["id"] for a in runtime["problems"][0]["actions"]] == [RECHECK]
        assert calls == [[cli, "auth", "status"]]
        res = await d.client.post("/api/app/fix", json={"id": RECHECK})
        assert res.json()["result"] == "문제가 아직 남아 있습니다." and len(res.json()["runtime"]["problems"]) == 1
        answers.append((0, '{"loggedIn": true, "authMethod": "claude.ai"}'))
        res = await d.client.post("/api/app/fix", json={"id": RECHECK})
        assert res.json()["result"] == "문제가 해결되었습니다." and res.json()["runtime"]["problems"] == []
        # a runtime that only observes calls no model: nothing is asked of the CLI
        await d.client.post("/api/app/runtime/stop", json={})
        asked = len(calls)
        await d.client.post("/api/app/runtime/start", json={"mode": "observe"})
        await d.wait_runtime("running")
        assert (await d.client.post("/api/app/fix", json={"id": RECHECK})).json()["runtime"]["problems"] == []
        assert len(calls) == asked


async def test_the_fix_route_takes_the_id_of_a_remedy_and_nothing_to_run(tmp_path, monkeypatch, repo):
    _fake_project(repo, monkeypatch)
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        for body in ({}, {"id": 5}, {"id": RETRY, "run": ["r1"]}, {"id": RETRY, "code": {"x": 1}}):
            res = await d.client.post("/api/app/fix", json=body)
            assert res.status_code == 400 and "조치 요청의 형식이 올바르지 않습니다" in res.json()["error"], body
        res = await d.client.post("/api/app/fix", json={"id": "claude update && rm -rf /", "command": "rm -rf /"})
        assert res.status_code == 400 and "알 수 없는 조치입니다" in res.json()["error"]
        res = await d.client.post("/api/app/fix", json={"id": RETRY, "run": "r1", "code": CLAUDE_CODE_LOGIN})
        assert res.status_code == 400 and "런타임이 실행 중일 때만" in res.json()["error"]
    # a dashboard without the desktop application (around a runtime) has no remedies
    server = DashboardServer(None, port=0, live=False)
    async with httpx.AsyncClient(base_url=await server.start()) as client:
        try:
            assert (await client.post("/api/app/fix", json={"id": RESTART})).status_code == 409
            assert (await client.get("/api/app/status")).json()["runtime"]["problems"] == []
        finally:
            await server.stop()


async def test_the_fix_route_looks_up_only_a_run_of_the_list(tmp_path, monkeypatch, repo):
    """A run named in a fix request is checked like a run named in a path: the remedy would fetch the history of
    an unknown run from the messenger (on Discord every archived thread of the project's category) and the runtime
    would keep the id."""
    _fake_project(repo, monkeypatch)
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        await d.client.post("/api/app/runtime/start", json={"mode": "serve"})
        await d.wait_runtime("running")
        fetched: list[str] = []

        async def load_run(run):
            fetched.append(run)

        monkeypatch.setattr(d.messengers[-1], "load_run", load_run)
        res = await d.client.post("/api/app/fix", json={"id": RETRY, "run": "../../etc/passwd", "code": CLAUDE_CODE_LOGIN})
        assert res.status_code == 400 and "run id의 형식이 올바르지 않습니다" in res.json()["error"]
        res = await d.client.post("/api/app/fix", json={"id": RETRY, "run": "no-such-run", "code": CLAUDE_CODE_LOGIN})
        assert res.status_code == 404 and "목록에 없는 run입니다" in res.json()["error"]
        assert fetched == []
        d.server.run_list.remember_run("r1")  # a run of the list reaches the remedy
        res = await d.client.post("/api/app/fix", json={"id": RETRY, "run": "r1", "code": CLAUDE_CODE_LOGIN})
        assert res.status_code == 400 and "다시 시도할 작업이 없습니다" in res.json()["error"]
        assert fetched == ["r1"]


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


def _controller(tmp_path: Path) -> AppController:
    return AppController(state_path=tmp_path / "desktop.json", secrets=SecretStore(tmp_path / "s.yaml"))


def test_the_first_launch_speaks_the_language_of_the_computer(tmp_path, monkeypatch):
    """Until the operator has chosen a language the program takes the one of the computer's locale, and English
    when ADW has no texts for it or the computer names none."""
    for locales, expected in ((["ko-KR"], "ko"), (["en_US.UTF-8"], "en"), (["ja_JP.UTF-8"], "en"), ([], "en"),
                              (["fr_FR", "ko_KR"], "ko")):
        monkeypatch.setattr("src.desktop.controller.system_locales", lambda found=locales: found)
        ctl = _controller(tmp_path)
        ctl.load_state()
        assert language() == expected and ctl.status()["language"] == expected, locales
    ctl.save_state()  # what the program saves when it ends: no language, so the next launch reads the locale again
    assert json.loads((tmp_path / "desktop.json").read_text(encoding="utf-8"))["language"] is None
    monkeypatch.setattr("src.desktop.controller.system_locales", lambda: ["en-US"])
    _controller(tmp_path).load_state()
    assert language() == "en"
    assert ctl.status()["languages"] == [{"code": "ko", "name": "한국어"}, {"code": "en", "name": "English"}]


async def test_a_chosen_language_is_kept_whatever_the_language_of_the_computer(tmp_path, monkeypatch):
    monkeypatch.setattr("src.desktop.controller.system_locales", lambda: ["ko_KR.UTF-8"])
    ctl = _controller(tmp_path)
    ctl.load_state()
    assert language() == "ko"
    status = await ctl.change_language("en")
    assert status["language"] == "en" and language() == "en"
    assert json.loads((tmp_path / "desktop.json").read_text(encoding="utf-8"))["language"] == "en"
    set_language("ko")  # another launch, on a Korean computer
    again = _controller(tmp_path)
    again.load_state()
    assert language() == "en"
    for unknown in ("fr", "", None, ["en"], 5):
        with pytest.raises(ValueError, match="This language is not supported"):
            await again.change_language(unknown)
    assert language() == "en"
    # a state file written by hand with a language ADW has no texts for: the computer's language again
    (tmp_path / "desktop.json").write_text(json.dumps({"language": "fr"}), encoding="utf-8")
    _controller(tmp_path).load_state()
    assert language() == "ko"


async def test_changing_the_language_renames_the_window(tmp_path):
    titles: list[str] = []
    ctl = _controller(tmp_path)
    ctl.window = SimpleNamespace(set_title=titles.append)
    await ctl.change_language("en")
    await ctl.change_language("ko")
    assert titles == ["ADW Admin Dashboard", "ADW 관리자 대시보드"]


async def test_the_language_route_changes_the_texts_of_every_answer(tmp_path, monkeypatch, repo):
    async with _Desktop(tmp_path, monkeypatch) as d:
        status = (await d.client.get("/api/app/status")).json()
        assert status["language"] == "ko" and [item["code"] for item in status["languages"]] == ["ko", "en"]
        assert (await d.client.post("/api/app/project", json={"path": str(repo)})).status_code == 200
        labels = [section["label"] for section in (await d.client.get("/api/settings")).json()["form"]]
        assert "일반" in labels

        res = await d.client.post("/api/app/language", json={"language": "en"})
        assert res.status_code == 200 and res.json()["language"] == "en" and res.json()["result"] == "changed to English"
        assert (await d.client.get("/api/app/status")).json()["language"] == "en"
        labels = [section["label"] for section in (await d.client.get("/api/settings")).json()["form"]]
        assert "General" in labels and "일반" not in labels
        res = await d.client.post("/api/app/project", json={"path": str(tmp_path)})
        assert res.status_code == 400 and "is not a git repository" in res.json()["error"]

        for unknown in ("fr", None, 3):
            res = await d.client.post("/api/app/language", json={"language": unknown})
            assert res.status_code == 400 and res.json()["error"].startswith("This language is not supported.")
        res = await d.client.post("/api/app/language", json={"language": "ko"})
        assert res.json()["result"] == "화면 언어가 한국어로 변경되었습니다."


async def test_the_page_reads_its_texts_from_the_catalog_files(tmp_path, monkeypatch):
    async with _Desktop(tmp_path, monkeypatch) as d:
        for code in LANGUAGES:
            res = await d.client.get(f"/locales/{code}.json")
            assert res.status_code == 200 and res.headers["Content-Type"].startswith("application/json")
            assert res.headers["Cache-Control"] == "no-cache" and res.text == catalog_text(code)
        assert res.json()["language"]["name"] == "English"
        for missing in ("fr", "ko.json", "KO"):
            assert (await d.client.get(f"/locales/{missing}.json")).status_code == 404
        assert (await d.client.get("/locales/")).status_code == 404


async def test_a_remembered_project_opens_settings_before_any_runtime(tmp_path, repo, monkeypatch):
    """After quitting with the runtime stopped (auto_start false) or a failed auto-start, the settings and
    secrets pages are how the operator fixes things: they must not need the project to be re-opened."""
    from src.desktop.app import start_all

    state = tmp_path / "home/desktop.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"project": str(repo), "auto_start": False, "mode": "serve"}))
    store = SecretStore(tmp_path / "home/secrets.yaml")
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    store.set("DISCORD_BOT_TOKEN", "tok-0123456789abcdef", environ={})  # saved in an earlier session
    ctl = AppController(state_path=state, secrets=store)
    ctl.load_state()
    url = await start_all(ctl, 0)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", os.environ["DISCORD_BOT_TOKEN"])  # exported by start_all; undone after the test
    try:
        async with httpx.AsyncClient(base_url=url) as client:
            status = (await client.get("/api/app/status")).json()
            assert status["project"] == str(repo) and status["runtime"]["running"] is False
            assert (await client.get("/api/settings")).status_code == 200
            rows = {r["name"]: r for r in (await client.get("/api/secrets")).json()["secrets"]}
            assert rows["DISCORD_BOT_TOKEN"]["source"] == "store" and rows["DISCORD_BOT_TOKEN"]["hint"] == "…cdef"
            assert (await client.get("/api/overview")).status_code == 409
    finally:
        await ctl.shutdown()
        await ctl.server.stop()



async def test_an_unreadable_secrets_file_is_reported_in_the_panel(tmp_path, repo, monkeypatch):
    from src.desktop.app import start_all

    store_path = tmp_path / "home/secrets.yaml"
    store_path.parent.mkdir()
    store_path.write_text("DISCORD_BOT_TOKEN: [bot-token-0123456789\n")  # the parser's message quotes this line
    ctl = AppController(state_path=tmp_path / "home/desktop.json", secrets=SecretStore(store_path))
    ctl.project = repo
    ctl.auto_start = False
    url = await start_all(ctl, 0)
    try:
        async with httpx.AsyncClient(base_url=url) as client:
            status = (await client.get("/api/app/status")).json()
            assert "secrets.yaml" in status["secrets_error"] and "YAML 문법이 올바르지 않습니다" in status["secrets_error"]
            assert "bot-token" not in status["secrets_error"]
            assert (await client.get("/api/settings")).status_code == 200  # repairable from the page
            res = await client.get("/api/secrets")
            assert res.status_code == 200 and "secrets.yaml" in res.json()["error"] and res.json()["secrets"] == []
            assert "bot-token" not in res.text
            res = await client.post("/api/secrets", json={"reset": True})  # the page's "move the broken file aside"
            assert res.status_code == 200 and "broken-" in res.json()["result"], res.text
            assert not store_path.exists() and list(store_path.parent.glob("secrets.yaml.broken-*"))
            assert (await client.get("/api/app/status")).json()["secrets_error"] is None
            res = await client.get("/api/secrets")
            assert res.json()["error"] is None and res.json()["secrets"]
            res = await client.post("/api/secrets", json={"reset": True})
            assert res.json()["result"] == t("results.secrets_file_readable")
            # repaired outside the app: the panel message goes on the next status poll
            ctl.secrets_error = "stale"
            assert (await client.get("/api/app/status")).json()["secrets_error"] is None
    finally:
        await ctl.shutdown()
        await ctl.server.stop()


def test_the_folder_browser_lists_a_directory_that_holds_folders_the_user_may_not_enter(tmp_path, monkeypatch):
    """`C:\\` holds `System Volume Information`, `/home` the other users' folders: looking for `.git` in one of
    them is refused, and `Path.exists` re-raises everything but "not found". One such folder made the whole
    listing fail with a 500."""
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    for name in ("locked", "plain", "unreadable"):
        (tmp_path / name).mkdir()
    exists, is_dir = Path.exists, Path.is_dir

    def refused(path: Path) -> PermissionError:
        return PermissionError(13, "Permission denied", str(path))

    def guarded_exists(self, **kwargs):
        if self.parent.name == "locked":
            raise refused(self)
        return exists(self, **kwargs)

    def guarded_is_dir(self, **kwargs):
        if self.name == "unreadable":
            raise refused(self)
        return is_dir(self, **kwargs)

    monkeypatch.setattr(Path, "exists", guarded_exists)
    monkeypatch.setattr(Path, "is_dir", guarded_is_dir)
    listing = AppController.browse(str(tmp_path))
    assert [(e["name"], e["git"]) for e in listing["entries"]] == [("locked", False), ("plain", False), ("repo", True)]


async def test_a_typed_path_below_a_folder_the_user_may_not_enter_is_a_request_error(tmp_path, monkeypatch):
    """`Path.is_dir` re-raises "permission denied" for a path below a folder this user may not enter. Typed
    into the folder browser or the project field, such a path was answered with a 500 instead of the 400 of a
    path that is not a directory."""
    is_dir = Path.is_dir

    def guarded_is_dir(self, **kwargs):
        if "locked" in self.parts:
            raise PermissionError(13, "Permission denied", str(self))
        return is_dir(self, **kwargs)

    monkeypatch.setattr(Path, "is_dir", guarded_is_dir)
    typed = tmp_path / "locked" / "project"
    with pytest.raises(ValueError, match="폴더를 확인할 수 없습니다.*권한이 없습니다"):
        AppController.browse(str(typed))
    with pytest.raises(ValueError, match="폴더를 확인할 수 없습니다.*권한이 없습니다"):
        await AppController(state_path=tmp_path / "desktop.json").open_project(str(typed))
    with pytest.raises(ValueError, match="폴더가 없거나 폴더가 아닌 경로"):
        AppController.browse(str(tmp_path / "missing"))


def test_the_port_option_takes_port_numbers_only(capsys):
    """A value outside 0 to 65535 used to reach the socket and end the program with a traceback."""
    from src.desktop.app import main

    for value in ("70000", "-1", "http"):
        with pytest.raises(SystemExit) as exit_info:
            main(["--browser", "--no-open", "--port", value])
        assert exit_info.value.code == 2
        assert f"'{value}' is not a port number (0 to 65535" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="asyncio has no signal handlers on Windows")
async def test_browser_mode_stops_the_runtime_and_the_server_on_sigterm(monkeypatch):
    """A process supervisor ends the program with SIGTERM: the runtime used to be dropped without a stop (no
    last ledger mirror sync, no saved state) because the signal ended the process at once."""
    from src.desktop import app

    stopped: list[str] = []

    class Server:
        async def stop(self) -> None:
            stopped.append("server")

    class Controller:
        server = Server()

        async def shutdown(self) -> None:
            stopped.append("runtime")

    async def start_all(controller, port, ticket=None):
        return "http://127.0.0.1:1/"

    monkeypatch.setattr(app, "start_all", start_all)
    serving = asyncio.create_task(app._serve_in_browser(Controller(), 0, open_browser=False))
    for _ in range(100):  # until the handler is installed: the default action would end the test process
        if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
            break
        await asyncio.sleep(0.01)
    else:
        serving.cancel()
        pytest.fail("no SIGTERM handler was installed")
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(serving, 5)
    assert stopped == ["runtime", "server"]


async def test_a_token_typed_into_the_name_field_is_refused_without_being_shown(tmp_path, monkeypatch, repo):
    """The field holds the *name* of the variable. A token pasted there is refused; the answer says in Korean
    where the value goes and repeats the token neither in the message nor at the field."""
    token = "not-a-real-token.pasted-into-the-name-field.0123456789"  # shaped like no real credential
    async with _Desktop(tmp_path, monkeypatch) as d:
        await d.client.post("/api/app/project", json={"path": str(repo)})
        cfg = (await d.client.get("/api/settings")).json()["config"]
        before = (repo / CONFIG_PATH).read_text(encoding="utf-8")
        cfg["messenger"]["discord"]["token_env"] = token
        cfg["models"]["providers"]["anthropic"]["api_key_env"] = "sk-fake-0123456789abcdef"
        res = await d.client.post("/api/settings", json={"config": cfg})
        assert res.status_code == 400 and token not in res.text and "sk-fake" not in res.text
        errors = {e["loc"]: e["msg"] for e in res.json()["errors"]}
        assert set(errors) == {"messenger.discord.token_env", "models.providers.anthropic.api_key_env"}
        for message in errors.values():
            assert message.startswith("변수 이름은 영문 대문자로 시작하고")
            assert message.endswith("키나 토큰의 값은 이 칸이 아니라 왼쪽 메뉴 'API 키·토큰'에 입력하세요.")
        # the notice names the items as the form labels them
        assert "'봇 토큰 환경 변수 이름' 항목: " in res.json()["error"]
        assert "프로바이더 anthropic의 'API 키 환경 변수' 항목: " in res.json()["error"]
        assert (repo / CONFIG_PATH).read_text(encoding="utf-8") == before
        # the same value sent as the name of a secret is not echoed either
        res = await d.client.post("/api/secrets", json={"name": token, "value": "x"})
        assert res.status_code == 400 and token not in res.text and "DISCORD_BOT_TOKEN" in res.json()["error"]


def test_the_program_says_which_build_it_is(tmp_path, monkeypatch, capsys):
    """``--build-info`` is how an update asks a downloaded file which build it is before it replaces anything. An
    executable without a console has no standard output, so the answer can go to a file."""
    from src.build_info import RELEASE, BuildInfo
    from src.desktop import app

    assert app.main(["--build-info"]) == 0
    assert json.loads(capsys.readouterr().out) is None  # run from the sources: no build was recorded
    build = BuildInfo(version="0.9.0", number=18, branch="dev", commit="abc", build_type=RELEASE, target="linux-x64",
                      built_at="2026-12-31T00:00:00+00:00")
    monkeypatch.setattr(app, "recorded", lambda: build)
    answer = tmp_path / "answer.json"
    assert app.main(["--build-info", str(answer)]) == 0
    assert json.loads(answer.read_text()) == build.as_dict() and capsys.readouterr().out == ""
    assert app.main(["--build-info"]) == 0
    assert json.loads(capsys.readouterr().out)["number"] == 18


def test_a_program_that_replaces_another_is_started_as_that_one_was(tmp_path, capsys):
    from src.desktop import app

    options = app._launch_options
    assert options(SimpleNamespace(verbose=False), windowed=True) == []
    assert options(SimpleNamespace(verbose=True), windowed=True) == ["--verbose"]
    # without a window the page that is open follows the new process: no second browser tab
    assert options(SimpleNamespace(verbose=False), windowed=False) == ["--browser", "--no-open"]
    assert options(SimpleNamespace(verbose=True), windowed=False) == ["--browser", "--no-open", "--verbose"]
    # the options the old process adds are options this program takes
    assert app.main(["--browser", "--no-open", "--port", "0", "--handover", str(tmp_path / "gone.json")]) == 2
    assert "--handover" in capsys.readouterr().err  # the ticket is not there: nothing is started

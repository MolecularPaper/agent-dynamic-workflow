from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
import yaml

from src.dashboard import data, routes_models
from src.dashboard.server import DashboardServer
from src.domain.envelope import Envelope, MsgType, StoredMessage, Usage
from src.domain.org import REGISTRY_PATH
from src.domain.seed import default_registry
from src.domain.work import RunView
from src.llm.base import LLMError
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.claude_code_provider import ClaudeCodeProvider
from src.llm.router import ModelRouter
from tests.conftest import build_runtime, sh


def _view(*envs: Envelope) -> RunView:
    return RunView(StoredMessage(envelope=e, message_id=str(i)) for i, e in enumerate(envs))


def _directive(run: str = "r1") -> Envelope:
    return Envelope(run=run, type=MsgType.DIRECTIVE, sender="user", to="director", summary="build it",
                    payload={"instruction": "build it", "base_branch": "main", "requested_by": "cli"})


def test_run_state_follows_the_transcript():
    d = _directive()
    assert data.run_state(_view(d)) == "in_progress"
    q = Envelope(run="r1", type=MsgType.QUESTION, sender="director", to="user", reply_to=d.id, summary="which db?",
                 payload={"kind": "clarification", "questions": ["which db?"]})
    assert data.run_state(_view(d, q)) == "waiting_answer"
    a = Envelope(run="r1", type=MsgType.ANSWER, sender="user", to="director", reply_to=q.id, summary="sqlite")
    assert data.run_state(_view(d, q, a)) == "in_progress"
    assert data.run_state(_view(d, q, a), paused_for_limit=True) == "paused_usage_limit"
    budget = Envelope(run="r1", type=MsgType.QUESTION, sender="director", to="user", summary="more budget?",
                      payload={"kind": "budget"})
    assert data.run_state(_view(d, q, a, budget)) == "paused_budget"
    open_question = data.run_summary("r1", _view(d, q, a, budget))["open_question"]
    assert open_question["id"] == budget.id and open_question["kind"] == "budget"  # the page labels it by kind
    done = Envelope(run="r1", type=MsgType.FINAL_REPORT, sender="director", to="user", summary="done",
                    payload={"pr_url": "https://example/pr/1"})
    assert data.run_state(_view(d, done)) == "finished"
    cancel = Envelope(run="r1", type=MsgType.CANCEL, sender="user", to="director")
    assert data.run_state(_view(d, done, cancel)) == "cancelled"


def test_run_summary_and_usage_per_agent():
    d = _directive()
    order = Envelope(run="r1", type=MsgType.WORK_ORDER, sender="director", to="div:engineering", work_item="W1",
                     branch="adw/r1/_base", summary="do W1", usage=Usage(model="opus", input_tokens=10,
                                                                          output_tokens=5, usd=0.5))
    task = Envelope(run="r1", type=MsgType.TASK, sender="ldr:develop/core", to="wkr:develop/core/alice",
                    work_item="W1/develop/core/K1", summary="write it")
    review = Envelope(run="r1", type=MsgType.REVIEW, sender="ldr:develop/core", to="wkr:develop/core/alice",
                      work_item="W1/develop/core/K1", summary="ok", payload={"verdict": "APPROVE"},
                      usage=Usage(model="team", input_tokens=1, output_tokens=1, usd=0.25))
    view = _view(d, order, task, review)
    summary = data.run_summary("r1", view)
    assert summary["state"] == "in_progress" and summary["cost_usd"] == 0.75
    assert summary["work_items"] == {"total": 2, "approved": 1}
    items = data.work_items(view)
    assert [i["id"] for i in items] == ["W1", "W1/develop/core/K1"]
    assert items[1]["approved"] and items[1]["verdict"] == "APPROVE" and items[1]["depth"] == 4
    assert items[0]["owner"] == "div:engineering" and items[0]["branch"] == "adw/r1/_base"
    usage = data.usage_by_agent(view)
    assert [(u["agent"], u["turns"], u["usd"]) for u in usage] == [("director", 1, 0.5), ("ldr:develop/core", 1, 0.25)]
    assert usage[0]["models"] == ["opus"]
    assert data.run_summary("r2", _view())["loaded"] is False


def test_envelope_rows_never_carry_secrets_or_full_payloads():
    env = Envelope(run="r1", type=MsgType.STATUS, sender="runtime", to="user", summary="x" * 900,
                   payload={"api_key": "sk-secret"})
    row = data.envelope_row(env)
    assert len(row["summary"]) == data.SUMMARY_CHARS and "payload" not in row and "sk-secret" not in str(row)


class _Server:
    """A dashboard over a runtime whose handlers are not started (like `adw dashboard`)."""

    def __init__(self, repo, live: bool = False):
        self.rt, self.messenger, _, _ = build_runtime(repo, lambda *_: (_ for _ in ()).throw(AssertionError))
        self.server = DashboardServer(self.rt, port=0, live=live)

    async def __aenter__(self):
        await self.messenger.observe()
        self.client = httpx.AsyncClient(base_url=await self.server.start())
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()
        await self.server.stop()
        await self.messenger.close()


async def test_overview_lists_runs_and_exposes_no_secret(repo, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-appear")
    async with _Server(repo) as s:
        await s.messenger.post(_directive("r1"))
        res = await s.client.get("/api/overview")
        assert res.status_code == 200
        body = res.json()
        assert body["health"] == {"live": False}
        assert [r["run"] for r in body["runs"]] == ["r1"] and body["runs"][0]["state"] == "in_progress"
        assert body["totals"]["in_progress"] == 1
        assert "sk-must-not-appear" not in res.text
        page = await s.client.get("/")
        assert page.status_code == 200 and "ADW 관리자 대시보드" in page.text


async def test_actions_post_to_the_messenger_and_resume_needs_the_live_process(repo):
    async with _Server(repo) as s:
        res = await s.client.post("/api/runs", json={"base_branch": "main", "instruction": "add a calculator"})
        assert res.status_code == 200, res.text
        run = res.json()["run"]
        history = await s.messenger.history(run)
        assert [m.envelope.type for m in history] == [MsgType.DIRECTIVE]
        assert history[0].envelope.payload["requested_by"] == "dashboard"

        res = await s.client.post("/api/runs", json={"base_branch": "nope", "instruction": "x"})
        assert res.status_code == 400 and "nope" in res.json()["error"]
        res = await s.client.post("/api/runs", json={"base_branch": "main", "instruction": " "})
        assert res.status_code == 400

        question = Envelope(run=run, type=MsgType.QUESTION, sender="director", to="user", summary="budget?",
                            payload={"kind": "budget"})
        await s.messenger.post(question)
        res = await s.client.post(f"/api/runs/{run}/answer", json={"text": "yes", "budget_usd": "5"})
        assert res.status_code == 200 and "answer recorded" in res.json()["result"]
        answer = (await s.messenger.history(run))[-1].envelope
        assert answer.type == MsgType.ANSWER and answer.reply_to == question.id
        assert answer.payload["approve_budget_usd"] == 5.0

        res = await s.client.get(f"/api/runs/{run}")
        detail = res.json()
        assert detail["state"] == "in_progress" and detail["questions"][0]["answered"] is True
        res = await s.client.post(f"/api/runs/{run}/answer", json={"text": "again"})
        assert res.status_code == 409 and "no open question" in res.json()["error"]  # nothing posted, draft kept
        assert (await s.messenger.history(run))[-1].envelope.type == MsgType.ANSWER  # still the first answer
        # A form drawn for the (now answered) budget question must not answer a question opened since.
        second = Envelope(run=run, type=MsgType.QUESTION, sender="director", to="user", summary="proceed?",
                          payload={"kind": "clarification"})
        await s.messenger.post(second)
        res = await s.client.post(f"/api/runs/{run}/answer", json={"text": "yes", "budget_usd": "5", "question_id": question.id})
        assert res.status_code == 409 and "no longer the open question" in res.json()["error"]
        assert (await s.messenger.history(run))[-1].envelope.type == MsgType.QUESTION  # nothing recorded
        res = await s.client.post(f"/api/runs/{run}/answer", json={"text": "yes", "question_id": second.id})
        assert res.status_code == 200 and (await s.messenger.history(run))[-1].envelope.reply_to == second.id
        assert detail["messages"][-1]["type"] == "ANSWER" and detail["status_markdown"].startswith("# ADW run")
        assert detail["branches"] == []  # no context was built: the dashboard never creates branches

        res = await s.client.post(f"/api/runs/{run}/resume", json={})
        assert res.status_code == 409
        res = await s.client.post(f"/api/runs/{run}/cancel", json={})
        assert res.status_code == 200
        assert (await s.messenger.history(run))[-1].envelope.type == MsgType.CANCEL
        assert (await s.client.get("/api/overview")).json()["runs"][0]["state"] == "cancelled"


async def test_org_and_models_endpoints(repo):
    async with _Server(repo) as s:
        org = (await s.client.get("/api/org")).json()
        assert org["from_registry"] is False  # the demo repo has no registry: the default organization
        assert [d["id"] for d in org["divisions"]] == ["hr", "engineering", "governance"]
        depts = [p["id"] for d in org["divisions"] for p in d["departments"]]
        assert depts == ["hr", "develop", "qa", "document", "rule"]
        for ref in ("--output=/tmp/x", "-p", "a b", ""):  # a ref is never a git option or shell-ish text
            assert (await s.client.get("/api/org", params={"ref": ref})).status_code == 400, ref
        assert (await s.client.get("/api/org", params={"ref": "main"})).status_code == 200
        models = (await s.client.get("/api/models")).json()
        assert models["management_model"] == "claude-opus-5-5"
        assert all(m["available"] for m in models["models"])  # the fake provider is always available


async def test_model_check_reports_the_assignments_and_why_an_organization_cannot_be_staffed(repo):
    async with _Server(repo) as s:
        check = (await s.client.get("/api/models/check")).json()
        assert check["ok"] is True and check["error"] is None and check["problems"] == []
        assert check["ref"] == "HEAD" and check["from_registry"] is False and check["available"] == ["fake"]
        assert {"div:engineering -> claude-opus-5-5", "mgr:develop -> dept-model",
                "pln:develop -> team-model"} <= set(check["changes"])
        assert (await s.client.get("/api/models/check")).json() == check  # a check assigns on a copy: nothing is kept

        only_management = ModelCatalog([ModelInfo(id="claude-opus-5-5", provider="fake", performance_score=95)])
        s.rt.router = ModelRouter(only_management, {"fake"}, s.rt.cfg.models.management_model)
        check = (await s.client.get("/api/models/check")).json()
        assert check["ok"] is False and check["changes"] == []
        assert check["error"].startswith("cannot staff the organization with the available providers ['fake']")

        s.rt.router.available = set()  # a runtime that only observes, started without any API key
        check = (await s.client.get("/api/models/check")).json()
        assert check["ok"] is False and check["available"] == []
        assert check["error"].startswith("no LLM provider is available")


async def test_model_check_reads_the_committed_registry_as_utf8(repo):
    """The registry is a UTF-8 file whatever the locale encoding is (cp949 on a Korean Windows)."""
    registry = repo / REGISTRY_PATH
    registry.parent.mkdir(parents=True)
    registry.write_text(default_registry().to_yaml() + "# 한글로 적은 메모\n", encoding="utf-8")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "registry", cwd=repo)
    async with _Server(repo) as s:
        check = (await s.client.get("/api/models/check")).json()
        assert check["from_registry"] is True and check["ok"] is True and check["changes"]


def test_a_model_check_with_a_hierarchy_violation_is_not_ok():
    router = SimpleNamespace(available={"b", "a"}, assign=lambda org: ["wkr:develop/core/alice -> small"],
                             validate_hierarchy=lambda org: ["develop planner is not below management"])
    assert data.model_check(router, default_registry()) == {
        "available": ["a", "b"], "changes": ["wkr:develop/core/alice -> small"],
        "problems": ["develop planner is not below management"], "error": None, "ok": False}


async def test_model_sync_adds_what_the_providers_list_to_the_operator_catalog(repo, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-appear")
    monkeypatch.setattr(routes_models, "_LIST_MODELS_TIMEOUT", 0.05)

    async def listed():
        return ["claude-opus-5-5", "new-a", "new-b"]  # the first one is in the packaged catalog

    async def refused():
        raise LLMError("401 for key sk-must-not-appear")

    async def silent():
        await asyncio.sleep(3600)

    path = repo / ".adw" / "models.yaml"
    async with _Server(repo) as s:
        s.rt.executor.providers = {"fake": SimpleNamespace(list_models=listed),
                                   "local": SimpleNamespace(list_models=refused),
                                   "slow": SimpleNamespace(list_models=silent),
                                   "code": ClaudeCodeProvider(sdk=SimpleNamespace())}
        assert (await s.client.get("/api/models/sync")).status_code == 405  # an action, never a GET
        res = await s.client.post("/api/models/sync", json={})
        body = res.json()
        assert res.status_code == 200 and body["path"] == str(path) and body["restart_required"] is True
        assert body["added"] == [{"id": "new-a", "provider": "fake"}, {"id": "new-b", "provider": "fake"}]
        assert body["errors"] == {"local": "401 for key [redacted]", "slow": "no answer within 0.05 seconds",
                                  "code": "claude_code cannot list models; add them to the catalog by hand"}
        assert body["result"].startswith(f"added 2 models to {path}")
        assert [m["id"] for m in yaml.safe_load(path.read_text(encoding="utf-8"))["models"]] == ["new-a", "new-b"]
        # the runtime keeps the catalog it started with: the new ids are listed after a restart
        assert "new-a" not in [m["id"] for m in (await s.client.get("/api/models")).json()["models"]]

        written = path.read_bytes()
        body = (await s.client.post("/api/models/sync", json={})).json()
        assert body["added"] == [] and body["restart_required"] is False and path.read_bytes() == written
        assert body["result"] == f"added 0 models to {path}"

        path.write_text("models: [unclosed\n", encoding="utf-8")
        res = await s.client.post("/api/models/sync", json={})
        assert res.status_code == 400 and str(path) in res.json()["error"]
        assert path.read_text(encoding="utf-8") == "models: [unclosed\n"  # an unreadable file is left as it is


async def test_model_sync_writes_the_catalog_file_the_configuration_names(repo):
    (repo / ".adw").mkdir()
    (repo / ".adw" / "config.yaml").write_text("models:\n  catalog_path: ops/catalog.yaml\n", encoding="utf-8")

    async def listed():
        return ["new-a"]

    async with _Server(repo) as s:
        s.rt.executor.providers = {"fake": SimpleNamespace(list_models=listed)}
        body = (await s.client.post("/api/models/sync", json={})).json()
        assert body["path"] == str(repo / "ops" / "catalog.yaml") and (repo / "ops" / "catalog.yaml").exists()
        assert not (repo / ".adw" / "models.yaml").exists()


async def test_an_error_inside_a_request_that_is_answered_with_400_leaves_a_line_in_the_log(repo, monkeypatch, caplog):
    """The test host's hourly check asked for the overview and was turned down within a second, once; forty
    requests two minutes later were answered. Nothing said what had failed: an error of the server's own reads
    was answered like a request for something that does not exist, without a line in the log."""
    async with _Server(repo) as s:
        assert (await s.client.get("/api/overview")).status_code == 200

        async def broken():
            raise KeyError("W1/develop")  # a read of the run data that fails

        monkeypatch.setattr(s.server.run_list, "run_ids", broken)
        with caplog.at_level("WARNING", logger="src.dashboard.jsonapi"):
            res = await s.client.get("/api/overview")
        assert res.status_code == 400 and res.json() == {"error": "'W1/develop'"}
        said = [r.getMessage() for r in caplog.records if "answered 400" in r.getMessage()]
        assert said == ["dashboard request GET /api/overview answered 400 (KeyError): 'W1/develop'"]


async def test_guards_reject_foreign_hosts_and_non_json_actions(repo):
    async with _Server(repo) as s:
        res = await s.client.get("/api/overview", headers={"Host": "evil.example:1"})
        assert res.status_code == 421
        res = await s.client.post("/api/runs", content="instruction=x",
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert res.status_code == 415


async def test_cross_site_browser_requests_never_reach_the_api(repo, monkeypatch):
    """A foreign page can send a no-cors GET (no preflight, no Origin, an accepted Host); the browser
    still labels it Sec-Fetch-Site: cross-site, and that alone must keep it from a history fetch."""
    async with _Server(repo) as s:
        loads: list[str] = []

        async def load_run(run):
            loads.append(run)

        monkeypatch.setattr(s.messenger, "load_run", load_run)
        # A run the messenger lists but whose history this process has not fetched (a restart): the
        # first detail request for it is the one that fetches.
        s.server.run_list._runs, s.server.run_list._runs_at = ["r20260926-101500"], time.monotonic()
        for site in ("cross-site", "same-site", "Cross-Site"):
            res = await s.client.get("/api/runs/r20260926-101500", headers={"Sec-Fetch-Site": site})
            assert res.status_code == 403 and "cross-site" in res.json()["error"], site
            res = await s.client.post("/api/runs/r20260926-101500/cancel", json={}, headers={"Sec-Fetch-Site": site})
            assert res.status_code == 403, site
        assert loads == []
        for headers in ({"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}, {}):
            assert (await s.client.get("/api/models", headers=headers)).status_code == 200, headers
        res = await s.client.get("/api/runs/r20260926-101500", headers={"Sec-Fetch-Site": "same-origin"})
        assert res.status_code == 200 and loads == ["r20260926-101500"]  # the page itself still loads it
        page = await s.client.get("/", headers={"Sec-Fetch-Site": "cross-site"})
        assert page.status_code == 200  # a link from elsewhere still opens the page ...
        assert page.headers["X-Frame-Options"] == "DENY"  # ... but never inside another page's frame
        assert page.headers["Content-Security-Policy"] == "frame-ancestors 'none'"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_the_server_reports_its_url(repo, host):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    server = DashboardServer(rt, host=host, port=0)
    url = await server.start()
    try:
        assert url.startswith("http://") and url.endswith(f":{server.port}/") and server.port > 0
        if host == "127.0.0.1":
            assert url == f"http://127.0.0.1:{server.port}/"
    finally:
        await server.stop()


async def test_a_wildcard_bind_needs_allowed_hosts_and_honours_them(repo):
    from src.errors import SetupError

    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    with pytest.raises(SetupError, match="allowed_hosts"):
        await DashboardServer(rt, host="0.0.0.0", port=0).start()

    server = DashboardServer(rt, host="0.0.0.0", port=0, allowed_hosts=["192.168.1.5", "Adw.Example"])
    url = await server.start()
    try:
        assert url == f"http://192.168.1.5:{server.port}/"  # the address browsers use, not 0.0.0.0
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            for host in (f"192.168.1.5:{server.port}", "adw.example", "localhost"):
                res = await client.get("/api/models", headers={"Host": host})
                assert res.status_code == 200, host
            res = await client.get("/api/models", headers={"Host": "192.168.1.9:8765"})
            assert res.status_code == 421 and "allowed_hosts" in res.json()["error"]
    finally:
        await server.stop()


async def test_unknown_or_malformed_run_ids_never_trigger_a_history_fetch(repo, monkeypatch):
    async with _Server(repo) as s:
        loads: list[str] = []

        async def load_run(run):
            loads.append(run)

        monkeypatch.setattr(s.messenger, "load_run", load_run)
        assert (await s.client.get("/api/runs/..%2Fetc")).status_code == 400
        assert (await s.client.get("/api/runs/W1;rm")).status_code == 400
        res = await s.client.get("/api/runs/r20260926-999999")
        assert res.status_code == 404 and "unknown run" in res.json()["error"]
        assert (await s.client.post("/api/runs/r20260926-999999/cancel", json={})).status_code == 404
        assert loads == []  # no guild scan for an id that is not in the run list
        scans = 0
        original = s.messenger.list_runs

        async def counted():
            nonlocal scans
            scans += 1
            return await original()

        monkeypatch.setattr(s.messenger, "list_runs", counted)
        s.server.run_list.runs_min_refresh = 0.0
        for i in range(5):
            assert (await s.client.get(f"/api/runs/r20260926-99999{i}")).status_code == 404
        assert scans == 0  # unknown ids never force a rescan either (the cache is younger than its TTL)
        await s.messenger.post(_directive("r20260926-000001"))  # e.g. started on Discord meanwhile
        assert (await s.client.get("/api/runs/r20260926-000001")).status_code == 200  # known from its history


async def test_the_run_list_is_cached_between_polls(repo, monkeypatch):
    async with _Server(repo) as s:
        calls = 0
        original = s.messenger.list_runs

        async def counted():
            nonlocal calls
            calls += 1
            return await original()

        monkeypatch.setattr(s.messenger, "list_runs", counted)
        for _ in range(3):
            assert (await s.client.get("/api/overview")).status_code == 200
        assert calls == 1  # three polls, one scan of the messenger
        assert (await s.client.get("/api/overview?refresh=1")).status_code == 200
        assert calls == 1  # a GET can never force a scan (a foreign page could repeat it)
        assert (await s.client.post("/api/runs/refresh", json={})).status_code == 200
        assert calls == 1  # the refresh action still respects the minimum interval
        s.server.run_list.runs_min_refresh = 0.0
        assert (await s.client.post("/api/runs/refresh", json={})).status_code == 200
        assert calls == 2
        res = await s.client.post("/api/runs", json={"base_branch": "main", "instruction": "x"})
        run = res.json()["run"]
        runs = [r["run"] for r in (await s.client.get("/api/overview")).json()["runs"]]
        assert run in runs and calls == 2  # a run started here is listed without another scan


async def test_a_run_started_during_a_scan_stays_listed(repo, monkeypatch):
    async with _Server(repo) as s:
        original = s.messenger.list_runs

        async def slow_scan():  # Discord: paginating the archived run threads takes a while
            snapshot = await original()
            await asyncio.sleep(0.2)
            return snapshot

        monkeypatch.setattr(s.messenger, "list_runs", slow_scan)
        s.server.run_list.runs_min_refresh = 0.0
        scan = asyncio.create_task(s.client.post("/api/runs/refresh", json={}))
        await asyncio.sleep(0.05)  # the scan has read the messenger and is still in flight
        run = (await s.client.post("/api/runs", json={"base_branch": "main", "instruction": "x"})).json()["run"]
        assert (await scan).status_code == 200
        runs = [r["run"] for r in (await s.client.get("/api/overview")).json()["runs"]]
        assert run in runs  # the finished scan did not overwrite the run started meanwhile


async def test_the_bind_host_is_compared_case_insensitively(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    assert DashboardServer(rt, host=" Adw.Local ", port=0).host == "adw.local"  # stored like Host headers compare
    # Bind by address (a name may resolve to ::1 first on CI, with its own ephemeral port) and send the
    # mixed-case spelling browsers could use: the comparison lowercases both sides.
    server = DashboardServer(rt, host="127.0.0.1", port=0)
    await server.start()
    try:
        async with httpx.AsyncClient(base_url=server.url) as client:
            res = await client.get("/api/models", headers={"Host": f"LocalHost:{server.port}"})
            assert res.status_code == 200
    finally:
        await server.stop()


async def test_allowed_hosts_entries_are_normalised_to_host_names(repo):
    from src.dashboard.guard import host_of
    from src.errors import SetupError

    assert host_of("192.168.1.5:8765") == "192.168.1.5"  # what the 421 message and a pasted URL contain
    assert host_of("HTTP://Adw.Example:8080/dash") == "adw.example"
    assert host_of("[fd00::1]:9") == "fd00::1"
    assert host_of("fd00::1") == "fd00::1" and host_of("2001:DB8::5") == "2001:db8::5"  # bare IPv6, as ip addr prints it
    assert host_of("http://") is None and host_of(":8765") is None

    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    with pytest.raises(SetupError, match="without a host name"):
        await DashboardServer(rt, host="0.0.0.0", port=0, allowed_hosts=["http://"]).start()

    server = DashboardServer(rt, host="0.0.0.0", port=0, allowed_hosts=["192.168.1.5:8765", "[fd00::1]:9"])
    assert server.allowed_hosts == ["192.168.1.5", "fd00::1"]
    await server.start()
    try:
        assert server.url == f"http://192.168.1.5:{server.port}/"  # no IPv6 brackets around host:port
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as client:
            for host in (f"192.168.1.5:{server.port}", "192.168.1.5", f"[fd00::1]:{server.port}"):
                assert (await client.get("/api/models", headers={"Host": host})).status_code == 200, host
            res = await client.get("/api/models", headers={"Host": "192.168.1.9:8765"})
            assert res.status_code == 421 and "add '192.168.1.9' to" in res.json()["error"]
    finally:
        await server.stop()


async def test_a_port_in_use_is_a_setup_error(repo):
    from src.errors import SetupError

    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    first = DashboardServer(rt, port=0)
    await first.start()
    try:
        second = DashboardServer(rt, port=first.port)  # e.g. adw dashboard left running while adw serve restarts
        with pytest.raises(SetupError, match="dashboard.port"):
            await second.start()
    finally:
        await first.stop()


async def test_settings_and_secrets_are_read_only_on_a_network_dashboard(repo, tmp_path, monkeypatch):
    """`adw dashboard` on 0.0.0.0 has no authentication: the configuration bounds what Workers may run,
    so it must not be writable from the network (the desktop application and a loopback bind may write)."""
    from src.secrets import SecretStore

    async with _Server(repo) as s:
        s.server.secrets = SecretStore(tmp_path / "s.yaml")
        s.server.project_root = repo
        (repo / ".adw").mkdir(exist_ok=True)
        (repo / ".adw/config.yaml").write_text("project: demo\n")
        body = (await s.client.get("/api/settings")).json()
        assert (await s.client.post("/api/settings", json={"config": body["config"]})).status_code == 200  # loopback
        s.server.host = "0.0.0.0"  # as if bound to the network with allowed_hosts (requests still use a loopback Host)
        assert (await s.client.get("/api/settings")).status_code == 200  # reads stay available
        res = await s.client.post("/api/settings", json={"config": body["config"]})
        assert res.status_code == 403 and "read-only" in res.json()["error"]
        res = await s.client.post("/api/secrets", json={"name": "ANTHROPIC_API_KEY", "value": "sk-0123456789abcdef"})
        assert res.status_code == 403 and not (tmp_path / "s.yaml").exists()


async def test_actions_on_a_network_dashboard_need_the_operator_token(repo, monkeypatch):
    """Bound to the network the dashboard has no authentication, yet starting a run spends the budget,
    `answer` can raise it and `cancel` stops work: every action needs the token of dashboard.token_env in
    X-ADW-Token there. Without the variable the network dashboard is read-only; loopback needs nothing."""
    monkeypatch.delenv("ADW_DASHBOARD_TOKEN", raising=False)
    async with _Server(repo) as s:
        s.server.host = "0.0.0.0"  # as if bound to the network with allowed_hosts (requests still use a loopback Host)
        assert (await s.client.get("/api/overview")).status_code == 200  # reads stay available
        res = await s.client.post("/api/runs", json={"base_branch": "main", "instruction": "x"})
        assert res.status_code == 403 and res.json()["token_required"] is True and "ADW_DASHBOARD_TOKEN" in res.json()["error"]
        assert (await s.client.post("/api/runs/refresh", json={})).status_code == 403
        assert (await s.client.post("/api/runs/r1/cancel", json={})).status_code == 403

        monkeypatch.setenv("ADW_DASHBOARD_TOKEN", "s3cret-token-0123456789")
        res = await s.client.post("/api/runs", json={"base_branch": "main", "instruction": "x"})
        assert res.status_code == 403 and res.json()["token_required"] is True  # no header
        res = await s.client.post("/api/runs", json={"base_branch": "main", "instruction": "x"},
                                  headers={"X-ADW-Token": "wrong"})
        assert res.status_code == 403
        res = await s.client.post("/api/runs", json={"base_branch": "main", "instruction": "x"},
                                  headers={"X-ADW-Token": "s3cret-token-0123456789"})
        assert res.status_code == 200 and res.json()["run"]
        # the configuration stays read-only from the network even with the token: it bounds what Workers run
        res = await s.client.post("/api/settings", json={"config": {}}, headers={"X-ADW-Token": "s3cret-token-0123456789"})
        assert res.status_code == 403 and "read-only" in res.json()["error"]

        s.server.host = "127.0.0.1"
        monkeypatch.delenv("ADW_DASHBOARD_TOKEN")
        res = await s.client.post("/api/runs", json={"base_branch": "main", "instruction": "y"})
        assert res.status_code == 200  # the operator's own machine


def test_a_network_dashboard_lists_its_token_among_the_secrets_and_validates_the_name():
    from src.config import AdwConfig
    from src.dashboard.settings import ConfigInvalid, validate_config
    from src.secrets import secret_names

    cfg = AdwConfig(project="p")
    assert "ADW_DASHBOARD_TOKEN" not in secret_names(cfg)  # loopback: no token is used
    cfg.dashboard.host = "0.0.0.0"
    assert secret_names(cfg)["ADW_DASHBOARD_TOKEN"] == ["dashboard (network actions)"]
    with pytest.raises(ConfigInvalid) as exc:
        validate_config({"project": "p", "dashboard": {"token_env": "PATH"}})
    assert [e["loc"] for e in exc.value.errors] == ["dashboard.token_env"]


async def test_the_overview_names_the_provider_a_run_waits_for(repo):
    async with _Server(repo, live=True) as s:
        await s.messenger.post(_directive("r1"))
        await s.messenger.post(_directive("r2"))
        await s.messenger.post(_directive("r3"))
        s.rt._pause_at("openai", time.time() + 3600, "usage_limit", 0, "r1")
        s.rt._pause_at("xai", time.time() + 600, "retry", 2, "r2")
        s.rt._pause_at("openai", time.time() + 3600, "usage_limit", 0, "r2")  # r2 waits for both: the first listed
        try:
            body = (await s.client.get("/api/overview")).json()
            health = body["health"]
            assert [p["provider"] for p in health["pauses"]] == ["openai", "xai"]
            assert health["pauses"][0] == {"provider": "openai", "kind": "usage_limit", "until": health["usage_limits"]["openai"],
                                           "attempt": 0, "runs": ["r1", "r2"]}
            assert health["pauses"][1]["kind"] == "retry" and health["pauses"][1]["attempt"] == 2
            assert health["paused_runs"] == ["r1", "r2"] and health["ledger_mirror"] is None
            rows = {r["run"]: r for r in body["runs"]}
            assert rows["r1"]["state"] == "paused_usage_limit" and rows["r1"]["paused_provider"] == "openai"
            assert rows["r2"]["state"] == "paused_usage_limit" and rows["r2"]["paused_provider"] == "openai"
            assert rows["r3"]["state"] == "in_progress" and rows["r3"]["paused_provider"] is None
            assert body["totals"]["waiting"] == 2
            s.rt._pause_at("openai", time.time() + 3600, "usage_limit", 0, "r3")
            await s.messenger.post(Envelope(run="r3", type=MsgType.QUESTION, sender="director", to="user", summary="?",
                                            payload={"kind": "clarification"}))
            rows = {r["run"]: r for r in (await s.client.get("/api/overview")).json()["runs"]}
            assert rows["r3"]["state"] == "waiting_answer" and rows["r3"]["paused_provider"] is None  # the question first
            assert (await s.client.get("/api/runs/r2")).json()["paused_provider"] == "openai"

            del s.rt._pauses["openai"]  # openai's reset: r2 still waits for xai's cooldown
            body = (await s.client.get("/api/overview")).json()
            rows = {r["run"]: r for r in body["runs"]}
            assert rows["r1"]["state"] == "in_progress" and rows["r1"]["paused_provider"] is None  # not the cached row
            assert rows["r2"]["state"] == "paused_provider_retry" and rows["r2"]["paused_provider"] == "xai"
            assert (await s.client.get("/api/runs/r2")).json()["state"] == "paused_provider_retry"
        finally:
            await s.rt.stop()  # cancels the pause timers


async def test_the_settings_form_offers_the_unattended_operation_fields(repo, tmp_path):
    async with _Server(repo) as s:
        s.server.project_root = repo
        (repo / ".adw").mkdir(exist_ok=True)
        (repo / ".adw/config.yaml").write_text("project: demo\nmessenger:\n  type: file\n")
        body = (await s.client.get("/api/settings")).json()
        fields = {f["path"]: f for section in body["form"] for f in section["fields"]}
        assert fields["messenger.type"]["choices"] == ["discord", "memory", "file"] and fields["messenger.type"]["value"] == "file"
        assert fields["messenger.file.mirror.enabled"]["type"] == "boolean" and fields["messenger.file.mirror.enabled"]["label"]
        assert fields["messenger.file.mirror.interval_seconds"]["type"] == "integer"
        assert fields["workflow.retry_backoff_minutes"]["type"] == "string_list" and fields["workflow.auto_resume"]["type"] == "boolean"
        assert fields["logging.level"]["choices"] == ["DEBUG", "INFO", "WARNING"] and fields["logging.trace_dir"]["nullable"]
        assert all(fields[p]["label"] != p.rsplit(".", 1)[-1] for p in fields if p.startswith(("messenger.file", "logging.", "workflow.")))
        cfg = body["config"]
        cfg["workflow"]["retry_backoff_minutes"] = ["0.5", "2"]  # the string_list widget posts strings
        cfg["messenger"]["file"]["mirror"] = {"enabled": True, "branch": "adw/ledger", "interval_seconds": 60, "push_branches": True}
        assert (await s.client.post("/api/settings", json={"config": cfg})).status_code == 200
        saved = yaml.safe_load((repo / ".adw/config.yaml").read_text())
        assert saved["workflow"]["retry_backoff_minutes"] == [0.5, 2.0] and saved["messenger"]["file"]["mirror"]["enabled"] is True
        cfg["messenger"]["file"]["mirror"]["branch"] = "main"
        res = await s.client.post("/api/settings", json={"config": cfg})
        assert res.status_code == 400 and "branch" in res.json()["error"]


async def test_a_run_with_only_dead_letters_is_blocked_and_one_without_pending_messages_is_stalled(repo):
    """The states the second test run had no name for: it showed "in progress" for runs that could not move."""
    async with _Server(repo, live=True) as s:
        rt = s.rt
        directive = _directive("r1")
        await s.messenger.post(directive)
        body = (await s.client.get("/api/overview")).json()
        assert body["runs"][0]["state"] == "in_progress" and body["runs"][0]["pending_messages"] == 1
        # every attempt at the DIRECTIVE failed: nothing else is pending
        await rt.send("r1", MsgType.ERROR, "runtime", "user", reply_to=directive.id,
                      payload={"kind": "handler", "attempt": 3, "dead_letter": True, "error": "boom"})
        row = (await s.client.get("/api/overview")).json()["runs"][0]
        assert row["state"] == "blocked" and row["dead_letters"] == 1 and row["pending_messages"] == 0
        detail = (await s.client.get("/api/runs/r1")).json()
        dead = detail["dead_letter_rows"]
        assert [(d["id"], d["attempts"], d["error"]) for d in dead] == [(directive.id, 1, "boom")]
        # redelivery is an action of the process that runs the agents
        class Accepts:
            async def handle(self, env):
                return None

        rt.handlers["director"] = Accepts()  # the cause is fixed: the next attempt goes through
        res = await s.client.post("/api/runs/r1/redeliver", json={"message_id": "nope"}, headers={"Sec-Fetch-Site": "same-origin"})
        assert res.status_code == 200 and "is not an undeliverable message" in res.json()["result"]
        res = await s.client.post("/api/runs/r1/redeliver", json={"message_id": directive.id}, headers={"Sec-Fetch-Site": "same-origin"})
        assert res.json()["result"] == "redelivered 1 message(s) of run `r1`"
        await rt.idle()
        # the message is processed now, and (with this stub) nothing followed: the run can never move again
        row = (await s.client.get("/api/overview")).json()["runs"][0]
        assert row["state"] == "stalled" and row["dead_letters"] == 0 and row["pending_messages"] == 0
        await rt.stop()
    async with _Server(repo) as observer:  # `adw dashboard` next to `adw serve` cannot redeliver
        await observer.messenger.post(_directive("r2"))
        res = await observer.client.post("/api/runs/r2/redeliver", json={}, headers={"Sec-Fetch-Site": "same-origin"})
        assert res.status_code == 409


async def test_the_overview_says_when_a_paused_run_resumes(repo):
    import time

    async with _Server(repo, live=True) as s:
        await s.messenger.post(_directive("r1"))
        s.rt._pause_at("fake", time.time() + 3600, "usage_limit", 0, "r1")
        body = (await s.client.get("/api/overview")).json()
        row = body["runs"][0]
        assert row["state"] == "paused_usage_limit" and row["paused_until"] == body["health"]["paused_until"]["r1"]
        assert (await s.client.get("/api/runs/r1")).json()["paused_until"] == row["paused_until"]
        page = (await s.client.get("/")).text
        assert "배달 실패 메시지" in page and "멈춤(대기 메시지 없음)" in page and 'data-action="redeliver"' in page
        s.rt._pauses["fake"].timer.cancel()

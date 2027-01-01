from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
import yaml

from src.config import AdwConfig
from src.dashboard import data, routes_models
from src.dashboard.hidden_runs import hidden_runs_path
from src.dashboard.server import DashboardServer
from src.dashboard.settings import ConfigInvalid, form_sections, validate_config
from src.domain.envelope import Envelope, MsgType, StoredMessage, Usage
from src.domain.org import REGISTRY_PATH
from src.domain.seed import default_registry
from src.domain.work import RunView
from src.i18n import t
from src.llm.base import LLMError
from src.llm.catalog import ModelCatalog, ModelInfo
from src.llm.claude_code_provider import ClaudeCodeProvider
from src.llm.router import ModelRouter
from tests.conftest import build_runtime, sh
from tests.wording import tooltip_faults


def _view(*envs: Envelope) -> RunView:
    return RunView(StoredMessage(envelope=e, message_id=str(i)) for i, e in enumerate(envs))


def _directive(run: str = "r1") -> Envelope:
    return Envelope(run=run, type=MsgType.DIRECTIVE, sender="user", to="director", summary="build it",
                    payload={"instruction": "build it", "base_branch": "main", "requested_by": "dashboard"})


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


def test_the_open_question_of_a_summary_says_its_kind():
    d = _directive()
    budget = Envelope(run="r1", type=MsgType.QUESTION, sender="director", to="user", summary="more budget?",
                      payload={"kind": "budget"})
    open_question = data.run_summary("r1", _view(d, budget))["open_question"]
    assert open_question["id"] == budget.id and open_question["kind"] == "budget"  # the page labels it by kind


@pytest.mark.parametrize(("pause", "state", "provider"), [
    (("anthropic", "usage_limit"), "paused_usage_limit", "anthropic"),
    (("openai", "retry"), "paused_provider_retry", "openai"),
    (("", "usage_limit"), "paused_usage_limit", None),  # paused, but no pause names the run
    (None, "in_progress", None),
])
def test_a_summary_names_the_provider_a_run_waits_for(pause, state, provider):
    row = data.run_summary("r1", _view(_directive()), pause=pause, paused_until="2026-12-27T04:00:00+00:00")
    assert (row["state"], row["paused_provider"]) == (state, provider)
    assert row["paused_until"] == ("2026-12-27T04:00:00+00:00" if pause else None)


def test_the_detail_of_a_run_adds_the_progress_to_what_a_client_of_the_previous_version_reads():
    order = Envelope(run="r1", type=MsgType.WORK_ORDER, sender="director", to="div:engineering", work_item="W1",
                     summary="do W1")
    done = Envelope(run="r1", type=MsgType.REVIEW, sender="director", to="div:engineering", work_item="W1",
                    payload={"verdict": "APPROVE"})
    detail = data.run_detail("r1", _view(_directive(), order, done), branches=[], org_summary=None)
    assert detail["progress"]["percent"] == 90 and [e["id"] for e in detail["progress"]["todo"]] == ["W1"]
    assert detail["work_items"] == {"total": 1, "approved": 1}
    assert [r["id"] for r in detail["work_item_rows"]] == ["W1"]
    assert detail["status_markdown"].startswith("# ADW run `r1`")  # the progress is not part of the document
    assert "progress" not in data.run_detail("r2", _view(), branches=[], org_summary=None)  # a run not loaded


def _notes(count: int, run: str = "r1", **fields) -> list[Envelope]:
    """``count`` messages whose summaries say their order, from ``note 0`` on."""
    note = {"type": MsgType.STATUS, "sender": "runtime", "to": "log", **fields}
    return [Envelope(run=run, summary=f"note {i}", **note) for i in range(count)]


def test_the_detail_of_a_run_counts_every_message_and_lists_the_newest():
    """The list is what a client of the previous version reads: the newest 200 messages, the oldest of them first."""
    view = _view(_directive(), *_notes(249))
    detail = data.run_detail("r1", view, branches=[], org_summary=None)
    assert detail["message_count"] == 250
    assert detail["messages"] == [data.envelope_row(e) for e in view.envelopes[50:]]
    fewer = data.run_detail("r1", view, branches=[], org_summary=None, message_limit=3)
    assert [m["summary"] for m in fewer["messages"]] == ["note 246", "note 247", "note 248"]
    none = data.run_detail("r1", view, branches=[], org_summary=None, message_limit=0)
    assert none["messages"] == [] and none["message_count"] == 250


@pytest.mark.parametrize(("page", "shown", "first", "last"), [
    (1, 1, "note 44", "note 25"), (2, 2, "note 24", "note 5"), (3, 3, "note 4", "note 0"),
    (4, 3, "note 4", "note 0"),  # past the end: the last page
])
def test_a_page_of_messages_is_newest_first(page, shown, first, last):
    found = data.message_page(_view(*_notes(45)), page=page, size=20)
    assert (found["page"], found["pages"], found["size"]) == (shown, 3, 20)
    assert (found["total"], found["matched"]) == (45, 45)
    assert (found["messages"][0]["summary"], found["messages"][-1]["summary"]) == (first, last)


def test_the_pages_of_messages_end_with_a_full_page_and_an_empty_run_has_one():
    full = data.message_page(_view(*_notes(40)), page=2, size=20)
    assert full["pages"] == 2 and len(full["messages"]) == 20
    empty = data.message_page(_view())
    assert (empty["page"], empty["pages"], empty["total"], empty["messages"], empty["types"]) == (1, 1, 0, [], [])


def test_a_type_and_a_search_text_narrow_all_messages_and_not_only_one_page():
    order = Envelope(run="r1", type=MsgType.WORK_ORDER, sender="director", to="div:engineering", work_item="W1/api",
                     summary="Build the LOGIN page")
    far = Envelope(run="r1", type=MsgType.STATUS, sender="runtime", to="log",
                   summary="x" * data.SUMMARY_CHARS + "not shown")
    view = _view(order, far, *_notes(300))  # the first message is on the last page

    def found(**narrow) -> list[str]:
        page = data.message_page(view, size=10, **narrow)
        assert page["total"] == 302 and page["types"] == ["STATUS", "WORK_ORDER"]  # of the run, not of what matched
        assert page["matched"] == len(page["messages"])
        return [m["id"] for m in page["messages"]]

    assert found(kind="WORK_ORDER") == [order.id]
    for text in ("login", "DIRECTOR", "div:eng", "w1/API"):  # the summary, the sender, the recipient, the work item
        assert found(text=text) == [order.id]
    assert found(kind="STATUS", text="login") == [] == found(kind="NO_SUCH_TYPE")
    assert found(text="not shown") == []  # only what the row shows is searched
    assert data.message_page(view, kind="STATUS", size=10)["pages"] == 31


def test_run_summary_names_the_cost_the_budget_leaves_out():
    """What was spent on a subscription login is part of the cost shown, and is named apart."""
    login = Envelope(run="r1", type=MsgType.WORK_ORDER, sender="director", to="div:engineering", work_item="W1",
                     usage=Usage(model="opus", usd=0.5, subscription_usd=0.5))
    key = Envelope(run="r1", type=MsgType.REVIEW, sender="ldr:develop/core", to="wkr:develop/core/alice",
                   work_item="W1/develop/core/K1", payload={"verdict": "APPROVE"}, usage=Usage(model="gpt", usd=0.25))
    summary = data.run_summary("r1", _view(_directive(), login, key))
    assert (summary["cost_usd"], summary["subscription_usd"]) == (0.75, 0.5)
    assert data.run_summary("r1", _view(_directive(), key))["subscription_usd"] == 0.0


def test_a_run_is_titled_by_its_instruction_and_shows_the_whole_of_it_rendered():
    """The instruction is Markdown: the row shows the text of its first line, the run's page all of it as HTML."""
    d = Envelope(run="r1", type=MsgType.DIRECTIVE, sender="user", to="director", summary="s",
                 payload={"instruction": "# Add a **login** page\n\n- form\n- session\n\n<script>alert(1)</script>",
                          "base_branch": "main", "requested_by": "dashboard"})
    summary = data.run_summary("r1", _view(d))
    assert summary["title"] == "Add a login page" and "directive" not in summary
    detail = data.run_detail("r1", _view(d), branches=[], org_summary=None)
    assert detail["title"] == "Add a login page"
    assert "<h1>Add a <strong>login</strong> page</h1>" in detail["instruction_html"]
    assert "<li>session</li>" in detail["instruction_html"] and "<script" not in detail["instruction_html"]
    long = Envelope(run="r2", type=MsgType.DIRECTIVE, sender="user", to="director", summary="s",
                    payload={"instruction": "z" * 900, "base_branch": "main"})
    assert data.run_summary("r2", _view(long))["title"] == "z" * data.SUMMARY_CHARS
    assert "instruction_html" not in data.run_detail("r3", _view(), branches=[], org_summary=None)  # not loaded


def test_envelope_rows_never_carry_secrets_or_full_payloads():
    env = Envelope(run="r1", type=MsgType.STATUS, sender="runtime", to="user", summary="x" * 900,
                   payload={"api_key": "sk-secret"})
    row = data.envelope_row(env)
    assert len(row["summary"]) == data.SUMMARY_CHARS and "payload" not in row and "sk-secret" not in str(row)


class _Server:
    """A dashboard over a runtime whose handlers are not started (like the observe mode of the application)."""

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
        assert page.status_code == 200 and "<title>ADW</title>" in page.text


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
        for not_a_number in ("much", [5], {"usd": 5}):  # refused as a bad request, and the question stays open
            res = await s.client.post(f"/api/runs/{run}/answer", json={"text": "yes", "budget_usd": not_a_number})
            assert res.status_code == 400 and "추가 예산은 숫자로 입력하세요" in res.json()["error"]
        assert (await s.messenger.history(run))[-1].envelope.id == question.id
        res = await s.client.post(f"/api/runs/{run}/answer", json={"text": "yes", "budget_usd": "5"})
        assert res.status_code == 200 and res.json()["result"] == t("commands.answer_recorded", run=run)
        answer = (await s.messenger.history(run))[-1].envelope
        assert answer.type == MsgType.ANSWER and answer.reply_to == question.id
        assert answer.payload["approve_budget_usd"] == 5.0

        res = await s.client.get(f"/api/runs/{run}")
        detail = res.json()
        assert detail["state"] == "in_progress" and detail["questions"][0]["answered"] is True
        res = await s.client.post(f"/api/runs/{run}/answer", json={"text": "again"})
        assert res.status_code == 409 and "답변을 기다리는 질문이 없습니다" in res.json()["error"]  # nothing posted, draft kept
        assert (await s.messenger.history(run))[-1].envelope.type == MsgType.ANSWER  # still the first answer
        # A form drawn for the (now answered) budget question must not answer a question opened since.
        second = Envelope(run=run, type=MsgType.QUESTION, sender="director", to="user", summary="proceed?",
                          payload={"kind": "clarification"})
        await s.messenger.post(second)
        res = await s.client.post(f"/api/runs/{run}/answer", json={"text": "yes", "budget_usd": "5", "question_id": question.id})
        assert res.status_code == 409 and "다른 질문이 열려 있습니다" in res.json()["error"]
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
        assert all(m["scores"] == {} for m in models["models"])  # the catalog of these tests has no score by area


def test_the_model_rows_carry_the_scores_by_area_a_model_has():
    rows = {r["id"]: r for r in data.catalog_rows(ModelCatalog.load(), {"anthropic"})}
    fable, sonnet = rows["claude-fable-5-2"], rows["claude-sonnet-4-6"]
    assert fable["score"] == 100 and set(fable["scores"]) == {"coding", "writing", "creativity", "speed"}
    assert all(0 <= value <= 100 for value in fable["scores"].values())
    assert "coding" not in sonnet["scores"] and sonnet["scores"]["writing"] == 78  # an area without a value
    assert rows["gpt-6.2-sol"]["available"] is False and rows["gpt-6.2-sol"]["price_in"] == 2.0


def _teams(org: dict) -> list[str]:
    return [t["id"] for d in org["divisions"] for p in d["departments"] for t in p["teams"]]


async def test_the_organization_of_a_run_is_answered_before_its_branch_is_merged(repo):
    async with _Server(repo) as s:
        for run in ("r1", "r2"):
            await s.messenger.post(_directive(run))
        changed = default_registry()
        changed.add_team("develop", "core", "Core", "core features")
        await s.rt.git.create_branch("adw/r1/_base", "main")  # as another process that runs the agents leaves it
        await s.rt.git.commit_file("adw/r1/_base", REGISTRY_PATH, changed.to_yaml(), "registry")

        org = (await s.client.get("/api/org", params={"run": "r1"})).json()
        assert _teams(org) == ["core"] and org["from_registry"] is True
        assert (org["run"], org["ref"]) == ("r1", "adw/r1/_base")
        project = (await s.client.get("/api/org")).json()  # without a run: the project's, as before
        assert _teams(project) == [] and (project["run"], project["ref"]) == (None, "HEAD")

        ctx = await s.rt.context("r1")  # the process that runs the agents: a change is answered as soon as it is applied
        await s.rt.apply_org(ctx, lambda o: o.add_team("qa", "e2e", "E2E", "end to end tests"), "team qa/e2e created")
        assert _teams((await s.client.get("/api/org", params={"run": "r1"})).json()) == ["core", "e2e"]


async def test_a_run_without_a_registry_is_answered_with_the_organization_of_the_project(repo):
    async with _Server(repo) as s:
        await s.messenger.post(_directive("r1"))
        org = (await s.client.get("/api/org", params={"run": "r1"})).json()
        assert org == {**(await s.client.get("/api/org")).json(), "run": "r1"}
        assert (await s.client.get("/api/org", params={"run": "r9"})).status_code == 404
        assert (await s.client.get("/api/org", params={"run": "--output=x"})).status_code == 400
        assert (await s.client.get("/api/org", params={"run": "r1", "ref": "-p"})).status_code == 400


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
        assert check["error"].startswith("사용할 수 있는 프로바이더(fake)의 모델로는 조직의 에이전트를 모두 배정할 수 없습니다")

        s.rt.router.available = set()  # a runtime that only observes, started without any API key
        check = (await s.client.get("/api/models/check")).json()
        assert check["ok"] is False and check["available"] == []
        assert check["error"].startswith("사용할 수 있는 프로바이더가 없습니다")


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
        return ["claude-opus-5-5", "new-a", "new-b"]  # the first one is in the packaged catalog, for this provider

    async def refused():
        raise LLMError("401 for key sk-must-not-appear")

    async def silent():
        await asyncio.sleep(3600)

    path = repo / ".adw" / "models.yaml"
    async with _Server(repo) as s:
        s.rt.executor.providers = {"anthropic": SimpleNamespace(list_models=listed),
                                   "local": SimpleNamespace(list_models=refused),
                                   "slow": SimpleNamespace(list_models=silent),
                                   "code": ClaudeCodeProvider(sdk=SimpleNamespace())}
        assert (await s.client.get("/api/models/sync")).status_code == 405  # an action, never a GET
        res = await s.client.post("/api/models/sync", json={})
        body = res.json()
        assert res.status_code == 200 and body["path"] == str(path) and body["restart_required"] is True
        assert body["added"] == [{"id": "new-a", "provider": "anthropic"}, {"id": "new-b", "provider": "anthropic"}]
        assert body["errors"] == {"local": "401 for key [redacted]", "slow": "0.05초 안에 응답하지 않았습니다",
                                  "code": "claude_code cannot list models; add them to the catalog by hand"}
        assert body["result"] == t("results.models_added", count=2, path=path)
        assert [m["id"] for m in yaml.safe_load(path.read_text(encoding="utf-8"))["models"]] == ["new-a", "new-b"]
        # the runtime keeps the catalog it started with: the new ids are listed after a restart
        assert "new-a" not in [m["id"] for m in (await s.client.get("/api/models")).json()["models"]]

        written = path.read_bytes()
        body = (await s.client.post("/api/models/sync", json={})).json()
        assert body["added"] == [] and body["restart_required"] is False and path.read_bytes() == written
        assert body["result"] == t("results.no_models_added", path=path)

        path.write_text("models: [unclosed\n", encoding="utf-8")
        res = await s.client.post("/api/models/sync", json={})
        assert res.status_code == 400 and str(path) in res.json()["error"]
        assert path.read_text(encoding="utf-8") == "models: [unclosed\n"  # an unreadable file is left as it is


async def test_model_sync_gives_a_login_provider_the_packaged_models_no_other_provider_serves(repo):
    """The providers of the runtime decide: a packaged model whose own provider serves is left to it."""
    async def listed():
        return ["gpt-6.2-sol", "gemini-helium"]

    async def none():
        return []

    path = repo / ".adw" / "models.yaml"
    async with _Server(repo) as s:
        s.rt.executor.providers = {"codex": SimpleNamespace(list_models=listed),
                                   "gemini": SimpleNamespace(list_models=none)}
        body = (await s.client.post("/api/models/sync", json={})).json()
        assert body["added"] == [{"id": "gpt-6.2-sol", "provider": "codex"}] and body["restart_required"] is True
        assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"models": [{"id": "gpt-6.2-sol", "provider": "codex"}]}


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


async def test_model_sync_writes_nothing_when_the_runtime_changed_while_the_providers_were_asked(repo, tmp_path):
    """A provider has ``_LIST_MODELS_TIMEOUT`` seconds to answer. A runtime stopped in the app panel by then was
    answered with a 500, and a runtime started for another project had the model ids the first project's
    providers listed written to its catalog file."""
    asked, answer = asyncio.Event(), asyncio.Event()

    async def listed():
        asked.set()
        await answer.wait()
        return ["new-a"]

    other = tmp_path / "other"
    other.mkdir()
    async with _Server(repo) as s:
        s.rt.executor.providers = {"fake": SimpleNamespace(list_models=listed)}

        async def sync_while(change) -> httpx.Response:
            asked.clear()
            answer.clear()
            pending = asyncio.create_task(s.client.post("/api/models/sync", json={}))
            await asyncio.wait_for(asked.wait(), 5)
            change()
            answer.set()
            return await pending

        res = await sync_while(s.server.detach)  # stopped in the app panel
        assert res.status_code == 409 and "저장한 내용이 없으므로" in res.json()["error"]
        s.server.attach(s.rt, live=False)
        replaced = SimpleNamespace(git=SimpleNamespace(repo=str(other)))  # the runtime of another project
        res = await sync_while(lambda: s.server.attach(replaced, live=False))
        assert res.status_code == 409 and "저장한 내용이 없으므로" in res.json()["error"]
        assert not (repo / ".adw" / "models.yaml").exists() and not (other / ".adw" / "models.yaml").exists()
        s.server.attach(s.rt, live=False)
        res = await sync_while(lambda: None)  # the runtime that was asked is still attached: written as before
        assert res.status_code == 200 and (repo / ".adw" / "models.yaml").exists()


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
        for host in ("evil.example:1", f"192.168.1.9:{s.server.port}"):  # a rebound name, this machine's LAN address
            res = await s.client.get("/api/overview", headers={"Host": host})
            assert res.status_code == 421 and "이 PC에서만 열 수 있습니다" in res.json()["error"], host
        # the names browsers use for this machine, in any case, with and without the port
        for host in (f"LocalHost:{s.server.port}", "127.0.0.1", f"[::1]:{s.server.port}"):
            assert (await s.client.get("/api/models", headers={"Host": host})).status_code == 200, host
        res = await s.client.post("/api/runs", content="instruction=x",
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert res.status_code == 415


async def test_the_markdown_preview_renders_the_text_it_is_sent_and_needs_no_runtime(repo):
    async with _Server(repo) as s:
        res = await s.client.post("/api/markdown", json={"text": "# Title\n<script>alert(1)</script>"})
        assert res.status_code == 200
        assert res.json() == {"html": "<h1>Title</h1>\n<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>\n"}
        assert (await s.client.post("/api/markdown", json={})).json() == {"html": ""}
        for not_text in (None, 5, ["# x"], {"a": 1}):
            res = await s.client.post("/api/markdown", json={"text": not_text})
            assert res.status_code == 400 and res.json()["error"] == "미리보기할 내용(text)은 문자열이어야 합니다.", not_text
        assert (await s.client.post("/api/markdown", json=["# x"])).status_code == 400
        res = await s.client.post("/api/markdown", content="text=x",
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert res.status_code == 415
        res = await s.client.post("/api/markdown", json={"text": "x"}, headers={"Sec-Fetch-Site": "cross-site"})
        assert res.status_code == 403
        assert await s.messenger.list_runs() == []  # a preview is not a message
        s.server.detach()  # the box is drawn from the page alone: its preview answers while the run API does not
        assert (await s.client.get("/api/overview")).status_code == 409
        assert (await s.client.post("/api/markdown", json={"text": "*x*"})).json() == {"html": "<p><em>x</em></p>\n"}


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
            assert res.status_code == 403 and "다른 사이트에서 보낸 요청" in res.json()["error"], site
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


async def test_the_server_listens_on_the_loopback_address_only_and_reports_its_url(repo):
    """The dashboard has no authentication: nothing but this machine may reach it."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    server = DashboardServer(rt, port=0)
    url = await server.start()
    try:
        assert server.port > 0 and url == f"http://127.0.0.1:{server.port}/"
        assert [address[0] for address in server._runner.addresses] == ["127.0.0.1"]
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
        assert res.status_code == 404 and "목록에 없는 run" in res.json()["error"]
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


async def test_the_messages_of_a_run_are_read_page_by_page(repo):
    async with _Server(repo) as s:
        for message in (_directive("r1"), *_notes(204)):
            await s.messenger.post(message)
        page = (await s.client.get("/api/runs/r1/messages")).json()
        assert (page["total"], page["page"], page["pages"], page["size"], len(page["messages"])) == (205, 1, 11, 20, 20)
        assert page["messages"][0]["summary"] == "note 203"
        asked = {"page": 2, "size": 10, "type": "STATUS", "search": "NOTE 1"}  # 1, 10 to 19 and 100 to 199
        page = (await s.client.get("/api/runs/r1/messages", params=asked)).json()
        assert (page["matched"], page["pages"], page["messages"][0]["summary"]) == (111, 12, "note 189")
        page = (await s.client.get("/api/runs/r1/messages", params={"size": 1000})).json()
        assert (page["size"], len(page["messages"])) == (100, 100)  # the largest page there is
        assert (await s.client.get("/api/runs/r20260926-999999/messages")).status_code == 404

        detail = (await s.client.get("/api/runs/r1")).json()
        assert detail["message_count"] == 205 and len(detail["messages"]) == 200  # as before without the parameter
        assert len((await s.client.get("/api/runs/r1?message_limit=1000")).json()["messages"]) == 200
        assert (await s.client.get("/api/runs/r1?message_limit=0")).json() == {**detail, "messages": []}


@pytest.mark.parametrize(("path", "name", "minimum"), [
    ("/messages?page=0", "page", 1), ("/messages?page=two", "page", 1), ("/messages?size=0", "size", 1),
    ("/messages?size=1.5", "size", 1), ("/messages?size=", "size", 1), ("?message_limit=-1", "message_limit", 0),
])
async def test_a_number_that_is_not_one_is_refused_with_a_sentence(repo, path, name, minimum):
    async with _Server(repo) as s:
        await s.messenger.post(_directive("r1"))
        res = await s.client.get("/api/runs/r1" + path)
        assert res.status_code == 400
        assert res.json() == {"error": f"{name} 값은 {minimum} 이상의 정수로 입력하세요."}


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


async def test_a_port_in_use_is_a_setup_error(repo):
    from src.errors import SetupError

    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    first = DashboardServer(rt, port=0)
    await first.start()
    try:
        second = DashboardServer(rt, port=first.port)  # e.g. a second adw-desktop on the same --port
        with pytest.raises(SetupError, match="--port 옵션으로 다른 포트를 지정하세요"):
            await second.start()
    finally:
        await first.stop()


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
        assert res.status_code == 400 and "'미러 브랜치' 항목" in res.json()["error"]


def test_every_setting_and_section_has_a_short_tooltip_in_plain_words():
    """The tooltips are written for an operator who knows nothing about the item: each item and each section of
    the form has one, a single short sentence in the polite form, and none sends the reader to a configuration
    path."""
    sections = form_sections(AdwConfig())
    helps = {section["path"] or section["label"]: section["help"] for section in sections}
    for section in sections:
        for field in section["fields"]:
            helps[field["path"]] = field["help"]
            helps.update({f"{field['path']}.*.{column['path']}": column["help"] for column in field.get("fields", [])})
    assert len(helps) > 70
    assert {path: faults for path, text in helps.items() if (faults := tooltip_faults(text))} == {}
    dotted = [path for path in helps if "." in path]
    assert [path for path, text in helps.items() if any(other in text for other in dotted)] == []
    # the name fields say where the value itself is entered
    for path in ("messenger.discord.token_env", "models.providers.*.api_key_env"):
        assert helps[path].endswith("'API 키·토큰'에 입력해주세요.")


def test_the_discord_category_is_an_optional_text_item_of_the_settings_form():
    fields = {f["path"]: f for section in form_sections(AdwConfig()) for f in section["fields"]}
    category = fields["messenger.discord.category"]
    assert (category["label"], category["type"], category["nullable"], category["value"]) == ("카테고리", "string", True, None)
    with pytest.raises(ConfigInvalid, match="'카테고리' 항목: 100자 이하로 입력하세요."):
        validate_config({"messenger": {"discord": {"category": "c" * 101}}})


def test_the_key_variable_name_is_checked_only_for_the_kinds_that_read_a_key():
    unused = "not a variable name"
    logins = {"anthropic": {"kind": "claude_code", "api_key_env": unused},
              "codex": {"kind": "codex", "api_key_env": unused},
              "antigravity": {"kind": "antigravity", "api_key_env": unused}}
    cfg = validate_config({"models": {"providers": logins}})  # a CLI login reads no key: the name is not checked
    assert cfg.models.providers["codex"].kind == "codex"
    assert cfg.models.providers["antigravity"].kind == "antigravity"
    keyed = {"local": {"kind": "openai_compat", "api_key_env": unused, "base_url": "http://localhost:1/v1"}}
    with pytest.raises(ConfigInvalid) as refused:
        validate_config({"models": {"providers": keyed}})
    assert [e["loc"] for e in refused.value.errors] == ["models.providers.local.api_key_env"]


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
        assert res.status_code == 200 and res.json()["result"] == t("commands.not_undeliverable", message="nope", run="r1")
        res = await s.client.post("/api/runs/r1/redeliver", json={"message_id": directive.id}, headers={"Sec-Fetch-Site": "same-origin"})
        assert res.json()["result"] == t("commands.redelivered", count=1, run="r1")
        await rt.idle()
        # the message is processed now, and (with this stub) nothing followed: the run can never move again
        row = (await s.client.get("/api/overview")).json()["runs"][0]
        assert row["state"] == "stalled" and row["dead_letters"] == 0 and row["pending_messages"] == 0
        await rt.stop()
    async with _Server(repo) as observer:  # an observing process next to the serving one cannot redeliver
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
        assert 'tx("run.dead_letters")' in page and 'stalled: "abnormal"' in page and 'data-action="redeliver"' in page
        assert t("run.dead_letters") == "배달 실패" and t("states.stalled.label") == "멈춤"
        s.rt._pauses["fake"].timer.cancel()


# ---------------------------------------------------------------------------- diagnosed problems
_OUTDATED = ("director failed: claude code success: API Error: 400 Claude Code 2.1.251 does not support this model; "
             "version 2.1.290 or newer is required")


def _stopped(directive: Envelope, to: str, record: object, error: str = _OUTDATED) -> tuple[Envelope, Envelope]:
    """A message to ``to`` and the ERROR that left it undeliverable with the diagnosis ``record``."""
    message = Envelope(run=directive.run, type=MsgType.WORK_ORDER, sender="director", to=to, summary="do it")
    failed = Envelope(run=directive.run, type=MsgType.ERROR, sender="runtime", to="user", reply_to=message.id,
                      payload={"kind": "handler", "attempt": 1, "dead_letter": True, "error": error, "diagnosis": record})
    return message, failed


def test_stopped_messages_with_a_diagnosis_are_shown_by_problem_with_their_remedies():
    """One entry for the messages that stopped for the same reason: its remedies apply to all of them."""
    d = _directive()
    outdated = {"code": "claude_code_outdated", "values": {"installed": "2.1.251", "required": "2.1.290"}}
    first, second = _stopped(d, "div:engineering", outdated), _stopped(d, "div:research", outdated)
    done = Envelope(run="r1", type=MsgType.ERROR, sender="runtime", to="user", reply_to=d.id,
                    payload={"kind": "handler", "attempt": 1, "dead_letter": True, "error": _OUTDATED, "diagnosis": outdated})
    view = _view(d, done, *first, *second)
    detail = data.run_detail("r1", view, branches=[], org_summary=None)
    assert detail["state"] == "blocked" and detail["action_needed"] is True and detail["dead_letters"] == 3
    assert detail["dead_letter_rows"] == []  # nothing is left for the list of unexplained failures
    [problem] = detail["problems"]
    assert problem["title"] == "Claude Code 버전이 낮습니다" and problem["detail"] == _OUTDATED
    assert problem["cause"] == "이 PC에 설치된 Claude Code는 2.1.251입니다. 이 모델을 사용하려면 2.1.290 이상이 필요합니다."
    assert [a["id"] for a in problem["actions"]] == ["claude_update", "settings_models", "retry"]
    assert [(m["to"], m["attempts"]) for m in problem["messages"]] == [("director", 1), ("div:engineering", 1), ("div:research", 1)]
    assert data.run_summary("r1", view)["action_needed"] is True


def test_problems_with_different_causes_are_separate_and_an_unexplained_failure_keeps_the_run_blocked():
    d = _directive()
    opus = _stopped(d, "div:engineering", {"code": "model_unavailable", "values": {"model": "claude-opus-9"}}, "no such model")
    haiku = _stopped(d, "div:research", {"code": "model_unavailable", "values": {"model": "claude-haiku-9"}}, "no such model")
    done = Envelope(run="r1", type=MsgType.STATUS, sender="director", to="user", reply_to=d.id, summary="planned")
    view = RunView([StoredMessage(envelope=d, message_id="0", acked=True),
                    *(StoredMessage(envelope=e, message_id=str(i)) for i, e in enumerate((done, *opus, *haiku), 1))])
    detail = data.run_detail("r1", view, branches=[], org_summary=None)
    assert [p["cause"].split("(")[1].split(")")[0] for p in detail["problems"]] == ["claude-opus-9", "claude-haiku-9"]
    assert detail["action_needed"] is True
    # a record this version has no rule for (written by a newer one) and a failure without a record are listed as
    # before, and the run is then shown as blocked: its cause is not known
    unknown = _stopped(d, "hr", {"code": "from_a_newer_version", "values": {}}, "strange")
    plain = _stopped(d, "div:design", None, "boom")
    mixed = RunView([*view.messages, *(StoredMessage(envelope=e, message_id=str(i)) for i, e in enumerate((*unknown, *plain), 10))])
    detail = data.run_detail("r1", mixed, branches=[], org_summary=None)
    assert len(detail["problems"]) == 2 and [(r["to"], r["error"]) for r in detail["dead_letter_rows"]] == [("hr", "strange"), ("div:design", "boom")]
    assert detail["action_needed"] is False and detail["state"] == "blocked"


def test_a_run_that_waits_for_an_answer_or_has_ended_is_not_marked_as_needing_a_remedy():
    d = _directive()
    stopped = _stopped(d, "div:engineering", {"code": "claude_code_login", "values": {}}, "Not logged in")
    question = Envelope(run="r1", type=MsgType.QUESTION, sender="director", to="user", summary="which db?",
                        payload={"kind": "clarification"})
    waiting = data.run_summary("r1", _view(d, *stopped, question))
    assert waiting["state"] == "waiting_answer" and waiting["action_needed"] is False
    cancel = Envelope(run="r1", type=MsgType.CANCEL, sender="user", to="director")
    assert data.run_summary("r1", _view(d, *stopped, cancel))["action_needed"] is False
    # other work of the run goes on: the stopped part still needs the operator
    working = data.run_summary("r1", _view(d, *stopped))
    assert working["state"] == "in_progress" and working["action_needed"] is True


def test_the_new_run_dialog_offers_the_branches_of_the_repository_and_names_one_without_a_commit():
    offered = data.new_run(["adw/r1/_base", "dev", "main"], "dev", has_commits=True)
    assert offered == {"branches": ["dev", "main"], "base_branch": "dev", "problem": None}  # the runtime's own are left out
    assert data.new_run(["dev", "main"], None, has_commits=True)["base_branch"] == "dev"  # a detached HEAD: the first one
    assert data.new_run(["dev", "main"], "adw/r1/_base", has_commits=True)["base_branch"] == "dev"
    empty = data.new_run([], "main", has_commits=False)
    assert empty["branches"] == [] and empty["base_branch"] is None
    assert empty["problem"]["title"] == "이 저장소에는 아직 커밋이 없습니다"
    assert [a["id"] for a in empty["problem"]["actions"]] == ["git_first_commit"]  # no "try again": the dialog stays open


async def test_the_new_run_route_reads_the_branches_and_the_missing_first_commit_from_the_repository(repo, tmp_path):
    sh("git", "branch", "adw/r1/_base", cwd=repo)
    sh("git", "switch", "-q", "-c", "dev", cwd=repo)
    async with _Server(repo) as s:
        assert (await s.client.get("/api/new-run")).json() == {"branches": ["dev", "main"], "base_branch": "dev", "problem": None}
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=fresh)
    async with _Server(fresh) as s:
        body = (await s.client.get("/api/new-run")).json()
        assert body["branches"] == [] and body["base_branch"] is None and body["problem"]["code"] == "repo_without_commit"
        s.server.detach()  # without a runtime there is no repository to read
        assert (await s.client.get("/api/new-run")).status_code == 409


async def test_a_hidden_run_stays_in_the_overview_marked_and_counted_apart(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    async with _Server(repo) as s:  # a dashboard that only observes hides and shows as well
        for run in ("r1", "r2"):
            await s.messenger.post(_directive(run))
        body = (await s.client.get("/api/overview")).json()
        assert [r["hidden"] for r in body["runs"]] == [False, False]
        assert body["totals"]["runs"] == 2 and body["hidden_totals"]["runs"] == 0

        res = await s.client.post("/api/runs/r1/hide", json={})
        assert res.status_code == 200 and res.json()["hidden"] is True
        body = (await s.client.get("/api/overview")).json()
        assert {r["run"]: r["hidden"] for r in body["runs"]} == {"r1": True, "r2": False}
        assert body["totals"] == {"runs": 1, "cost_usd": 0, "in_progress": 1, "waiting": 0, "finished": 0}
        assert body["hidden_totals"] == {"runs": 1, "cost_usd": 0, "in_progress": 1, "waiting": 0, "finished": 0}
        assert (await s.client.get("/api/runs/r1")).json()["hidden"] is True
        assert (await s.client.get("/api/runs/r2")).json()["hidden"] is False
        assert json.loads(hidden_runs_path(repo).read_text(encoding="utf-8")) == ["r1"]
        assert len(await s.messenger.history("r1")) == 1  # hiding posts nothing into the run

        res = await s.client.post("/api/runs/r1/unhide", json={})
        assert res.status_code == 200 and res.json()["hidden"] is False
        body = (await s.client.get("/api/overview")).json()
        assert [r["hidden"] for r in body["runs"]] == [False, False] and body["hidden_totals"]["runs"] == 0

        for action in ("hide", "unhide"):  # a run that is not listed is refused before anything is written
            assert (await s.client.post(f"/api/runs/r9/{action}", json={})).status_code == 404
        assert json.loads(hidden_runs_path(repo).read_text(encoding="utf-8")) == []


async def test_a_hidden_list_that_cannot_be_saved_is_reported_in_words(repo, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "hidden-runs").write_text("a file where the directory belongs", encoding="utf-8")
    monkeypatch.setenv("ADW_HOME", str(home))
    async with _Server(repo) as s:
        await s.messenger.post(_directive("r1"))
        res = await s.client.post("/api/runs/r1/hide", json={})
        assert res.status_code == 500
        assert res.json()["error"].startswith(f"숨김 목록을 저장하지 못했습니다({hidden_runs_path(repo)}). ")
        assert "Errno" not in res.json()["error"]  # the cause is worded, not the exception
        assert (await s.client.get("/api/overview")).json()["runs"][0]["hidden"] is False


async def test_a_dashboard_that_only_observes_deletes_no_run(repo):
    async with _Server(repo) as s:
        await s.messenger.post(_directive("r1"))
        await s.rt.cancel("r1")
        res = await s.client.post("/api/runs/r1/delete", json={})
        assert res.status_code == 409 and "'에이전트 실행'인 프로그램의 화면을 사용하세요" in res.json()["error"]
        assert [m.envelope.type for m in await s.messenger.history("r1")] == [MsgType.DIRECTIVE, MsgType.CANCEL]
        assert [r["run"] for r in (await s.client.get("/api/overview")).json()["runs"]] == ["r1"]


async def test_deleting_a_run_takes_it_off_the_list_and_refuses_one_in_progress(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    async with _Server(repo, live=True) as s:
        for run in ("r1", "r2"):
            await s.messenger.post(_directive(run))
        for run in ("r1", "r2"):
            assert (await s.client.post(f"/api/runs/{run}/hide", json={})).status_code == 200
        sh("git", "branch", "adw/r1/_base", cwd=repo)
        assert len((await s.client.get("/api/overview")).json()["runs"]) == 2  # the rows are cached from here on

        res = await s.client.post("/api/runs/r1/delete", json={})
        assert res.status_code == 409 and res.json()["error"].startswith("진행 중인 run은 삭제할 수 없습니다.")
        assert sh("git", "branch", "--list", "adw/r1/*", cwd=repo) and len(await s.messenger.history("r1")) == 1

        await s.rt.cancel("r1")
        res = await s.client.post("/api/runs/r1/delete", json={})
        assert res.status_code == 200, res.text
        assert sh("git", "branch", "--list", "adw/r1/*", cwd=repo) == "" and await s.messenger.history("r1") == []
        body = (await s.client.get("/api/overview")).json()
        assert [r["run"] for r in body["runs"]] == ["r2"] and body["hidden_totals"]["runs"] == 1
        assert (await s.client.get("/api/runs/r1")).status_code == 404
        assert json.loads(hidden_runs_path(repo).read_text(encoding="utf-8")) == ["r2"]  # the id of the run went with it
        assert (await s.client.post("/api/runs/r1/delete", json={})).status_code == 404


async def test_a_deleted_run_stays_off_the_list_while_a_scan_still_names_it(repo):
    async with _Server(repo, live=True) as s:
        s.server.run_list.runs_min_refresh = 0.0  # every forced scan below reads the messenger
        await s.messenger.post(_directive("r1"))
        await s.rt.cancel("r1")
        assert await s.server.run_list.run_ids() == ["r1"]
        listed_before = s.messenger.list_runs

        async def stale():  # Discord's thread list names a deleted post until the gateway event arrives
            return ["r1"]

        assert (await s.client.post("/api/runs/r1/delete", json={})).status_code == 200
        s.messenger.list_runs = stale
        assert await s.server.run_list.run_ids(force=True) == []
        s.messenger.list_runs = listed_before
        assert await s.server.run_list.run_ids(force=True) == []
        await s.messenger.post(_directive("r1"))  # the messenger lists the id again: the deletion is not remembered
        assert await s.server.run_list.run_ids(force=True) == ["r1"]


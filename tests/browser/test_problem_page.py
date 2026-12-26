"""Diagnosed problems on the page: the action-needed panel of a run, the problem bars of the runtime, the remedy
buttons, and the new-run popup's base branch and missing first commit."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import yaml

from src.config import CONFIG_PATH
from src.dashboard.server import DashboardServer
from src.domain.envelope import Envelope, MsgType
from src.llm.fake_provider import FakeProvider
from tests.browser.conftest import DesktopApp, open_project
from tests.conftest import build_runtime, fake_catalog, sh, stand_in_program

RUN, OTHER = "r20261222-000001", "r20261222-000002"
RAW = ("director failed: claude code success: API Error: 400 Claude Code 2.1.251 does not support this model; "
       "version 2.1.290 or newer is required")
CAUSE = "이 PC에 설치된 Claude Code는 2.1.251입니다. 이 모델을 사용하려면 2.1.290 이상이 필요합니다."
UPDATED = "Claude Code를 업데이트했습니다(2.1.251 → 2.1.330). 멈춘 작업을 다시 시도합니다."
FIX = "**/api/app/fix"


class StoppedRuns:
    """A live dashboard over two runs whose DIRECTIVE is undeliverable: one stopped for a diagnosed problem (an
    outdated Claude Code), the other for a failure no rule names."""

    def __init__(self, repo: Path):
        self.rt, self.messenger, _, _ = build_runtime(repo, lambda *_: None)
        self.server = DashboardServer(self.rt, port=0, live=True)
        self.url = ""

    async def __aenter__(self):
        self.url = await self.server.start()
        outdated = {"code": "claude_code_outdated", "values": {"installed": "2.1.251", "required": "2.1.290"}}
        for run, failure in ((RUN, {"error": RAW, "diagnosis": outdated}), (OTHER, {"error": "boom"})):
            directive = Envelope(run=run, type=MsgType.DIRECTIVE, sender="user", to="director", summary="d",
                                 payload={"instruction": "do it", "base_branch": "main", "requested_by": "x"})
            await self.messenger.post(directive)
            await self.messenger.post(Envelope(run=run, type=MsgType.ERROR, sender="runtime", to="user", reply_to=directive.id,
                                               payload={"kind": "handler", "attempt": 1, "dead_letter": True, **failure}))
        return self

    async def __aexit__(self, *exc):
        await self.server.stop()


@pytest.fixture
async def stopped(repo) -> AsyncIterator[StoppedRuns]:
    async with StoppedRuns(repo) as d:
        yield d


async def test_a_run_stopped_for_a_diagnosed_problem_shows_the_cause_and_its_remedies(page, stopped):
    await page.goto(f"{stopped.url}#/runs/{RUN}")
    panel = page.locator(".detail .ask .diag")
    await panel.wait_for()
    assert await page.inner_text(".detail .ask h3") == "조치 필요"
    assert await panel.locator(".what").inner_text() == "Claude Code 버전이 낮습니다"
    assert CAUSE in await panel.inner_text()
    assert await panel.locator("code").all_inner_texts() == ["director"]  # whose message stopped
    assert await panel.locator("button").all_inner_texts() == ["Claude Code 업데이트", "모델 변경", "다시 시도"]
    assert await panel.locator("button.primary").all_inner_texts() == ["Claude Code 업데이트"]
    # the error as the provider reported it is a tooltip, not text of the page; so is what each button does
    assert await panel.locator(".tip:has-text('오류 원문')").get_attribute("data-tip") == RAW
    assert RAW not in await page.inner_text(".detail .ask")
    update_tip = await panel.locator("[data-fix='claude_update']").get_attribute("data-tip")
    assert update_tip == "Claude Code를 업데이트한 뒤 작업을 다시 시도합니다."
    # the run is marked as waiting for the operator (blue), in its header and in the list, without the red count
    assert await page.inner_text(".detail .meta .chip.mandatory") == "조치 필요"
    item = page.locator(f".item[data-run='{RUN}']")
    assert await item.locator(".chip").all_inner_texts() == ["조치 필요"]
    assert "t-mandatory" in await item.get_attribute("class")
    assert await page.locator(".detail .alert").count() == 0  # nothing is left for the list of unexplained failures

    # a failure no rule names keeps the list it had, with the error text and the redelivery button
    await page.click(f".item[data-run='{OTHER}']")
    await page.wait_for_selector(f".detail[data-run='{OTHER}'] .alert")
    assert await page.locator(".detail .ask").count() == 0
    assert await page.inner_text(".detail .meta .chip.fault") == "배달 실패로 정지"
    assert "boom" in await page.inner_text(".detail .alert") and await page.locator("[data-action='redeliver']").count() == 1


async def test_a_remedy_asks_first_shows_its_progress_and_reports_what_it_did(page, stopped):
    sent: list[dict] = []
    release = asyncio.Event()

    async def remedy(route, request):
        sent.append(json.loads(request.post_data))
        await release.wait()
        await route.fulfill(json={"result": UPDATED})

    await page.route(FIX, remedy)
    await page.goto(f"{stopped.url}#/runs/{RUN}")
    update = page.locator(".diag [data-fix='claude_update']")
    await update.click()
    # a remedy that changes something outside ADW says what it will do and waits for the operator
    await page.wait_for_selector(".dialog:has-text('이 PC의 Claude Code를 최신 버전으로 업데이트합니다.')")
    await page.click("#confirm-cancel")
    await page.wait_for_selector(".dialog", state="detached")
    assert sent == []
    await update.click()
    await page.click("#confirm-ok")
    # while it runs: the progress on its button, and no second remedy
    await page.wait_for_selector(".diag button.busy:has-text('업데이트하는 중')")
    assert await page.locator(".diag button:disabled").count() == 3
    assert sent == [{"id": "claude_update", "run": RUN, "code": "claude_code_outdated"}]  # ids only: no command, no path
    release.set()
    await page.wait_for_selector(f".msg.ok:has-text('{UPDATED}')")
    await page.wait_for_selector(".diag button:not(:disabled):has-text('Claude Code 업데이트')")
    # a remedy that leads to a settings screen opens it without a question
    await page.click(".diag [data-fix='settings_models']")
    await page.wait_for_function("location.hash === '#/settings/models'")
    assert len(sent) == 1


async def test_the_reason_of_a_remedy_that_did_not_work_stays_until_it_is_dismissed(page, stopped):
    """This dashboard has no application behind it (no controller), so the remedy is refused: the reason is shown as
    the server worded it and is still there after the next reload of the page's data."""
    await page.goto(f"{stopped.url}#/runs/{RUN}")
    await page.click(".diag [data-fix='retry']")  # "try again" changes nothing outside ADW: no question
    failure = page.locator("#toast .msg.err[data-dismiss='failure']")
    await failure.wait_for()
    assert (await failure.inner_text()).startswith("이 화면에서는 프로젝트와 런타임을 변경할 수 없습니다.")
    async with page.expect_response("**/api/overview"):
        await page.click("[data-refresh]")
    await page.wait_for_selector(".diag button:not(:disabled):has-text('다시 시도')")
    assert await failure.count() == 1  # the panel is as it was, and the reason has not gone with the reload
    await failure.click()
    assert await failure.count() == 0


def _project(root: Path, config: dict) -> None:
    (root / CONFIG_PATH).write_text(yaml.safe_dump({"project": "demo", **config}, allow_unicode=True), encoding="utf-8")


async def test_start_problems_are_listed_with_their_remedies_and_a_warning_clears_when_checked_again(page, tmp_path, monkeypatch):
    """The whole path through the application: a start that ends with two problems (red, each with its remedies),
    the restart from the bar once they are resolved, the login warning of the running runtime (yellow) and the
    check that clears it."""
    answers = [(1, '{"loggedIn": false, "authMethod": "none"}')]

    async def claude(argv, timeout):  # stands for the `claude` program: nothing is run on this machine
        return answers[-1]

    for name in ("ANTHROPIC_API_KEY", "DISCORD_BOT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    provider = FakeProvider(lambda *_: (_ for _ in ()).throw(AssertionError))  # no agent turn runs here
    monkeypatch.setattr("src.agents.factory.load_catalog", lambda cfg, root: fake_catalog())
    monkeypatch.setattr("src.agents.factory.build_providers", lambda cfg, catalog: {"anthropic": provider, "fake": provider})
    async with DesktopApp(tmp_path, programs=claude) as desktop:
        _project(desktop.bravo, {"messenger": {"type": "discord"}})
        await page.goto(desktop.url)
        await page.wait_for_selector("#open-form")
        await open_project(page, desktop.bravo)
        await page.select_option("#rt-mode", "serve")
        await page.click("#rt-start")
        bars = page.locator("#bar .msg.err.need")
        await bars.first.wait_for(timeout=15000)
        titles = await bars.locator(".what").all_inner_texts()
        assert titles == ["런타임을 시작하지 못했습니다: Discord 서버에 접근할 수 없습니다",
                          "런타임을 시작하지 못했습니다: Discord 봇 토큰이 없습니다"]
        token = bars.nth(1)
        assert "설정의 'API 키·토큰'에서 봇 토큰을 저장하세요." in await token.locator(".why").inner_text()
        assert await token.locator("button").all_inner_texts() == ["API 키·토큰 설정 열기", "다시 시작"]
        assert await page.locator("#bar .msg:not(.need)").count() == 0  # the one-line start failure is not repeated
        await token.locator("[data-fix='settings_secrets']").click()
        await page.wait_for_function("location.hash === '#/settings/secrets'")

        # the problems are resolved in the file; "restart" on the bar starts the runtime again
        cli = stand_in_program(tmp_path / "tools", "claude")  # the start checks refuse a path that starts no program
        _project(desktop.bravo, {"messenger": {"type": "memory"},
                                 "models": {"providers": {"anthropic": {"kind": "claude_code", "cli_path": cli}}}})
        await bars.first.locator("[data-fix='restart']").click()
        await page.wait_for_selector("#rt-state:has-text('에이전트 실행')", timeout=15000)
        warning = page.locator("#bar .msg.warn.need")
        await warning.wait_for(timeout=15000)
        assert await bars.count() == 0
        assert await warning.locator(".what").inner_text() == "Claude Code 로그인이 필요합니다"
        assert "claude auth login을 실행해 로그인하세요." in await warning.locator(".why").inner_text()
        assert await warning.locator("button").all_inner_texts() == ["다시 확인"]
        await warning.locator("button").click()
        await page.wait_for_selector(".msg.ok:has-text('문제가 아직 남아 있습니다.')")
        answers.append((0, '{"loggedIn": true, "authMethod": "claude.ai"}'))
        await warning.locator("button").click()
        await page.wait_for_selector(".msg.ok:has-text('문제가 해결되었습니다.')")
        await warning.wait_for(state="detached")


async def _new_run_dialog(page) -> None:
    await page.wait_for_selector("#runs-new")
    await page.click("#runs-new")
    await page.wait_for_selector("#start-form")


async def test_the_base_branch_of_a_new_run_is_chosen_among_the_branches_of_the_repository(page, repo):
    sh("git", "branch", "dev", cwd=repo)
    sh("git", "branch", "adw/r1/_base", cwd=repo)  # a branch of the runtime's own: never a base
    async with StoppedRuns(repo) as live:
        await page.goto(f"{live.url}#/runs")
        await _new_run_dialog(page)
        await page.wait_for_selector("#start-base option", state="attached")
        assert await page.locator("#start-base option").all_inner_texts() == ["dev", "main"]
        assert await page.input_value("#start-base") == "main"  # the branch that is checked out
        assert await page.get_attribute("#start-form label .tip", "data-tip") == "작업의 출발점이 되는 브랜치입니다."
        await page.select_option("#start-base", "dev")
        await page.fill("#start-instruction", "add a page")
        await page.click("#start-instruction-preview")  # the popup is drawn again: the choice stays
        await page.wait_for_selector(".md .mdview")
        assert await page.input_value("#start-base") == "dev"
        await page.click("#start-form button[type=submit]")
        await page.wait_for_function("location.hash.startsWith('#/runs/r') && !location.hash.endsWith('000001')")
        run = (await page.evaluate("location.hash")).rsplit("/", 1)[1]
        assert (await live.rt.loaded_view(run)).directive.payload["base_branch"] == "dev"


async def test_a_repository_without_a_commit_offers_the_first_commit_in_the_new_run_popup(page, desktop):
    fresh = desktop.root / "fresh"
    fresh.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=fresh, check=True)
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, fresh)
    await page.select_option("#rt-mode", "observe")
    await page.click("#rt-start")
    await page.wait_for_function("location.hash === '#/runs'", timeout=15000)
    await _new_run_dialog(page)
    bar = page.locator(".dialog .msg.warn.need")
    await bar.wait_for()
    assert await bar.locator(".what").inner_text() == "이 저장소에는 아직 커밋이 없습니다"
    assert "커밋이 하나 이상 필요합니다." in await bar.locator(".why").inner_text()
    assert await bar.locator("button").all_inner_texts() == ["첫 커밋 만들기"]
    assert await page.locator("#start-base option").count() == 0
    assert await page.is_disabled("#start-form button[type=submit]")
    await page.fill("#start-instruction", "add a page")
    await bar.locator("button").click()
    await page.wait_for_selector(".dialog:has-text('이 저장소에 빈 커밋을 하나 만듭니다. 파일은 변경하지 않습니다.')")
    await page.click("#confirm-ok")
    await page.wait_for_selector(".msg.ok:has-text('빈 커밋을 만들었습니다. 이제 run을 시작할 수 있습니다.')")
    # the popup is back with what was written in it, the branch the commit created, and a start that is possible
    await page.wait_for_selector("#start-base option", state="attached")
    assert await page.locator("#start-base option").all_inner_texts() == ["main"]
    assert await page.input_value("#start-instruction") == "add a page"
    assert await bar.count() == 0 and await page.is_enabled("#start-form button[type=submit]")
    assert subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=fresh, check=True, capture_output=True,
                          text=True).stdout.strip() == "1"

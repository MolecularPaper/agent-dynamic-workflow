"""The update screen of the desktop page: the versions beside their changes, the newer build, and an update from
the button to the page of the new program."""

from __future__ import annotations

import asyncio
import json

import pytest

from src.desktop import app, updater
from src.desktop.controller import AppController
from src.desktop.handover import Ticket
from src.desktop.history import Change, Version
from src.desktop.updater import Updater
from src.secrets import SecretStore
from tests.browser.conftest import open_project, tooltip_faults_on
from tests.updates import Installed, Source, build

_VERSIONS = [
    Version(version="0.8.0", date="2026-12-27", released=False, changes=[Change(number=57, title="진행도 요약 추가", kind="feat")]),
    Version(version="0.8.0", date="2026-12-27", changes=[
        Change(number=54, title="메시지 탭에 페이지 크기 선택 추가", kind="feat"),
        Change(number=51, title="조직 화면이 갱신되지 않는 오류 수정", kind="fix"),
        Change(number=53, title="<b>호환성 규칙</b> 정리", kind="docs")]),
    Version(version="0.7.0", date="2026-12-26", changes=[Change(number=45, title="빌드 타입 선택 추가", kind="feat")]),
]
_NEWER = [Version(version="0.9.0", date="2026-12-31", changes=[
    Change(number=60, title="무중단 업데이트 추가", kind="feat"), Change(number=59, title="다운로드 속도 개선", kind="perf")]), *_VERSIONS]


@pytest.fixture
def installed(desktop, monkeypatch) -> Installed:
    """The program of ``desktop`` is build 17, and build 18 with two more changes is there to be found."""
    monkeypatch.setattr(updater, "load", lambda: _VERSIONS)
    kit = Installed(desktop.ctl, desktop.root)
    kit.source.versions = _NEWER
    return kit


async def _texts(page, selector: str) -> list[str]:
    return [text.strip() for text in await page.locator(selector).all_inner_texts()]


async def test_the_versions_are_listed_beside_their_changes(page, desktop, installed):
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await page.click("#app-update")  # no project is open: the screen is reached from the first page
    await page.wait_for_selector("#update-check")
    assert await page.evaluate("location.hash") == "#/update"
    assert await _texts(page, "#nav a") == ["프로젝트", "업데이트"]
    assert await page.inner_text(".side .sum") == "현재 빌드: 0.8.0-17"
    assert await page.get_attribute(".side .sum", "data-tip") == (
        "브랜치: dev\n커밋: c0ffee\n빌드 타입: Release\n빌드 시각: 2026-12-30 05:30:00Z")
    # the versions in the list, the newest first and opened; what was merged after a version was set is "<version> 이후"
    assert await _texts(page, ".side .list .item .ttl") == ["0.8.0 이후", "0.8.0", "0.7.0"]
    assert await page.inner_text(".pane h2") == "0.8.0 이후"
    assert await _texts(page, ".pane .tabbody h3") == ["새 기능"] and "진행도 요약 추가 #57" in await page.inner_text(".pane .tabbody")

    await page.click(".side .list .item:has-text('0.7.0')")
    await page.wait_for_function("document.querySelector('.pane h2')?.textContent === '0.7.0'")
    assert await page.evaluate("location.hash") == "#/update/0.7.0"
    await page.click(".side .list .item >> nth=1")  # 0.8.0: its changes by kind, a title shown as text
    await page.wait_for_function("document.querySelector('.pane h2')?.textContent === '0.8.0'")
    assert await _texts(page, ".pane .tabbody h3") == ["새 기능", "버그 수정", "기타"]
    assert await _texts(page, ".pane .tabbody li") == ["메시지 탭에 페이지 크기 선택 추가 #54", "조직 화면이 갱신되지 않는 오류 수정 #51",
                                                         "<b>호환성 규칙</b> 정리 #53"]
    assert await page.locator(".pane .tabbody li b").count() == 0
    assert await page.locator("#update-start").count() == 0  # nothing newer was found yet

    await page.uncheck("#update-auto")
    await page.wait_for_selector(".msg.ok:has-text('자동 확인이 꺼졌습니다.')")
    assert json.loads(desktop.ctl.state_path.read_text())["update_check"] is False and not await page.is_checked("#update-auto")
    assert await tooltip_faults_on(page) == {}
    await page.click("#nav a:has-text('프로젝트')")
    await page.wait_for_selector("#open-form")


async def test_a_newer_build_is_offered_and_its_update_is_followed(page, desktop, installed):
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.bravo)
    await page.click("#nav a:has-text('업데이트')")
    await page.wait_for_selector("#update-check")
    assert await page.locator("#nav .chip").count() == 0
    await page.click("#update-check")
    await page.wait_for_selector(".msg.ok:has-text('새 빌드를 찾았습니다.')")
    # the menu marks the newer build; it heads the list and is opened with what it adds to this build
    assert await page.inner_text("#nav a.active .chip") == "새 빌드"
    assert (await _texts(page, ".side .list .item .ttl"))[0] == "새 빌드: 0.9.0-18"
    assert await page.inner_text(".pane h2") == "새 빌드: 0.9.0-18"
    assert await _texts(page, ".pane .tabbody h3") == ["새 기능", "성능 개선"]
    assert await _texts(page, ".pane .tabbody li") == ["무중단 업데이트 추가 #60", "다운로드 속도 개선 #59"]
    assert "마지막으로 확인했습니다." in await page.get_attribute("#update-check", "data-tip")
    assert await tooltip_faults_on(page) == {}

    installed.source.finish.clear()  # the download does not end by itself
    await page.click("#update-start")
    await page.wait_for_selector(".msg.ok:has-text('업데이트가 시작되었습니다.')")
    await page.wait_for_selector(".pane .todo .what.active:has-text('다운로드')")
    assert await _texts(page, ".pane .todo .ttl") == ["다운로드", "검증", "턴 대기", "전환"]
    assert await page.inner_text("#nav a.active .chip") == "다운로드"
    assert await page.is_disabled("#update-check") and await page.locator("#update-start").count() == 0
    await page.click("#update-cancel")
    # the report is named after the button that was pressed
    await page.wait_for_selector(".msg.ok:has-text('취소: 업데이트가 취소되었습니다.')")
    await page.wait_for_selector("#update-start")
    assert installed.launched == [] and await page.locator(".pane .todo").count() == 0

    # a build that is not the one asked for: the reason is on the screen, and the update can be asked for again
    installed.source.finish.set()
    installed.answers = build(99)
    await page.click("#update-start")
    await page.wait_for_selector(".pane .msg.err:has-text('요청한 빌드가 아닙니다')")
    await page.wait_for_selector("#update-start")


async def test_an_entry_that_left_the_list_gives_way_to_the_first_one(page, desktop, installed):
    """The address still names the newer build when that build is gone (the update to it ended, or it was withdrawn):
    the screen shows the first entry of the list, not an empty pane."""
    await installed.updater.check()
    await page.goto(desktop.url + "#/update/new")
    await page.wait_for_function("document.querySelector('.pane h2')?.textContent === '새 빌드: 0.9.0-18'")
    installed.source.candidate = None
    await page.click("#update-check")
    await page.wait_for_function("document.querySelector('.pane h2')?.textContent === '0.8.0 이후'")
    assert await page.evaluate("location.hash") == "#/update/new"
    assert await _texts(page, ".side .list .item.active .ttl") == ["0.8.0 이후"]
    await page.goto(desktop.url + "#/update/9.9.9")  # a version the list does not hold
    await page.wait_for_function("document.querySelector('.side .list .item.active .ttl')?.textContent === '0.8.0 이후'")
    assert await page.inner_text(".pane h2") == "0.8.0 이후"


async def test_the_turns_that_run_are_ended_only_after_a_question(page, desktop, installed):
    """While an update waits for the turns that run, the screen says how many and offers to go on without them."""
    asked: list[str] = []

    async def waiting(route) -> None:
        response = await route.fetch()
        status = await response.json()
        status["update"].update(phase="waiting", waiting=2, candidate={
            "number": 18, "version": "0.9.0", "branch": "dev", "commit": "abc1234", "built_at": "2026-12-31T00:00:00Z",
            "label": "0.9.0-18"})
        await route.fulfill(response=response, json=status)

    async def switch(route) -> None:
        asked.append(route.request.post_data or "")
        await route.fulfill(json={"error": "not in this test"}, status=400)

    await installed.updater.check()
    await page.route("**/api/app/status", waiting)
    await page.route("**/api/app/update/switch", switch)
    await page.goto(desktop.url + "#/update")
    await page.wait_for_selector("#update-switch")
    assert await page.inner_text(".pane .todo .what.active .ttl") == "턴 대기"
    assert "2개 진행 중" in await page.inner_text(".pane .todo")
    assert await page.locator(".pane .todo .what.done").count() == 2  # downloaded and checked
    assert await page.inner_text("#nav a.active .chip") == "턴 대기" and await page.locator("#update-cancel").count() == 1
    assert await tooltip_faults_on(page) == {}
    await page.click("#update-switch")
    await page.wait_for_selector(".dialog")
    assert await page.text_content(".dialog p") == "진행 중인 턴 2개를 중단하고 지금 전환합니까?"
    await page.click("#confirm-cancel")
    await page.wait_for_function("() => !document.querySelector('.dialog')")
    assert asked == []
    await page.click("#update-switch")
    await page.click("#confirm-ok")
    await page.wait_for_function("() => !document.querySelector('.dialog')")
    for _ in range(100):
        if asked:
            break
        await asyncio.sleep(0.02)
    assert asked == ["{}"]


async def test_the_page_goes_on_with_the_new_program(page, desktop, installed, tmp_path):
    """The update from the button to its end: the program is replaced under the page that is open, at the same
    address, and the page reads itself again from the new build and says so."""
    new: dict = {}

    def start_the_new_program(ticket, port):
        ctl = AppController(state_path=desktop.ctl.state_path, secrets=SecretStore(tmp_path / "home/secrets.yaml"))
        ctl.load_state()
        # the new program is build 18 and finds nothing newer
        ctl.updater = Updater(ctl, source=Source(None), build=build(18), executable=installed.executable,  # type: ignore[arg-type]
                              folder=installed.folder)
        new.update(ctl=ctl, url=asyncio.create_task(app.start_all(ctl, port, Ticket.take(ticket))))
        return installed.process

    installed.on_launch = start_the_new_program
    quits: list[int] = []
    desktop.ctl.quit = lambda: quits.append(1)
    desktop.ctl.auto_start = False
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.bravo)
    await page.click("#nav a:has-text('업데이트')")
    await page.click("#update-check")
    await page.wait_for_selector("#update-start")
    try:
        await page.click("#update-start")
        await page.wait_for_selector(".msg.ok:has-text('프로그램이 0.8.0-18 빌드로 업데이트되었습니다.')", timeout=20000)
        assert quits == [1] and desktop.ctl.handed_over is True
        assert await page.evaluate("location.hash") == "#/update"  # the screen that was open
        assert await page.inner_text(".side .sum") == "현재 빌드: 0.8.0-18"
        assert await page.locator("#nav .chip").count() == 0 and await page.locator("#update-start").count() == 0
        assert await page.inner_text("#hdr-project") == "bravo"  # the project the old program had open
        assert (await asyncio.wait_for(new["url"], 5)).rstrip("/") == desktop.url.rstrip("/")
    finally:
        if "ctl" in new:
            if not new["url"].done():
                new["url"].cancel()
            await new["ctl"].shutdown()
            if new["ctl"].server is not None:
                await new["ctl"].server.stop()

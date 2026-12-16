"""The run page of a live dashboard: answer drafts, run switching and late responses."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

import pytest

from src.dashboard.server import DashboardServer
from src.domain.envelope import Envelope, MsgType
from tests.conftest import build_runtime

A, B = "r20260926-000001", "r20260926-000002"


class LiveDashboard:
    def __init__(self, repo):
        self.rt, self.messenger, _, _ = build_runtime(repo, lambda *_: None)
        self.server = DashboardServer(self.rt, port=0, live=True)
        self.url = ""

    async def __aenter__(self):
        self.url = await self.server.start()
        for run, summary in ((A, "d"), (B, "d2")):
            await self.messenger.post(Envelope(run=run, type=MsgType.DIRECTIVE, sender="user", to="director", summary=summary,
                                               payload={"instruction": "do it", "base_branch": "main", "requested_by": "x"}))
            await self.messenger.post(Envelope(run=run, type=MsgType.QUESTION, sender="director", to="user",
                                               summary="need budget", payload={"kind": "budget"}))
        return self

    async def __aexit__(self, *exc):
        await self.server.stop()


@pytest.fixture
async def live(repo) -> AsyncIterator[LiveDashboard]:
    async with LiveDashboard(repo) as d:
        yield d


async def _go(page, hash_: str, selector: str) -> None:
    await page.evaluate("(h) => { location.hash = h; }", hash_)
    await page.wait_for_selector(selector)


async def _draft(page) -> tuple[str, str]:
    return await page.input_value("#answer-text"), await page.input_value("#answer-budget")


async def test_answer_drafts_are_kept_per_run_and_question(page, live):
    await page.goto(f"{live.url}#/runs/{A}")
    await page.wait_for_selector("#answer-budget")
    await page.fill("#answer-text", "for A")
    await page.fill("#answer-budget", "12.5")
    await page.click(f".item[data-run='{B}']")
    await page.wait_for_selector(f"#answer-form[data-run='{B}']")
    assert await _draft(page) == ("", "")  # B never sees A's draft
    await page.fill("#answer-text", "for B")
    await _go(page, "#/org", ".org .division")
    await _go(page, f"#/runs/{A}", f"#answer-form[data-run='{A}']")
    assert await _draft(page) == ("for A", "12.5")  # a detour to another page keeps A's draft
    await _go(page, "#/models", "#models-check")
    await _go(page, f"#/runs/{B}", f"#answer-form[data-run='{B}']")
    assert await _draft(page) == ("for B", "")


async def test_a_late_detail_response_does_not_overwrite_the_current_run(page, live):
    async def delay(route, request):
        await asyncio.sleep(3)
        await route.continue_()

    await page.route(f"**/api/runs/{A}", delay)
    await page.goto(f"{live.url}#/runs/{A}")
    await page.wait_for_timeout(300)
    await page.evaluate("(h) => { location.hash = h; }", f"#/runs/{B}")
    await page.wait_for_selector(f".detail[data-run='{B}']")
    await page.wait_for_timeout(4000)  # A's delayed response has arrived by now
    shown = await page.locator(".detail").evaluate_all("(els) => els.map((el) => el.dataset.run)")
    assert shown == [B]


async def test_no_answer_form_is_shown_while_the_next_run_is_still_loading(page, live):
    posts: list[str] = []

    async def delay(route, request):
        await asyncio.sleep(3)
        await route.continue_()

    async def record(route, request):
        posts.append(request.url)
        await route.continue_()

    await page.route(f"**/api/runs/{B}", delay)
    await page.route("**/api/runs/*/answer", record)
    await page.goto(f"{live.url}#/runs/{A}")
    await page.wait_for_selector("#answer-budget")
    await page.fill("#answer-text", "for A")
    await page.fill("#answer-budget", "12.5")
    await page.click(f".item[data-run='{B}']")
    await page.wait_for_timeout(1000)  # B's detail is still loading
    assert await page.evaluate("location.hash") == f"#/runs/{B}"
    assert await page.locator("#answer-form").count() == 0  # A's form (with A's draft) must not be submittable for B
    assert posts == []


async def test_the_next_question_gets_an_empty_form(page, live):
    await page.goto(f"{live.url}#/runs/{A}")
    await page.wait_for_selector("#answer-form")
    await page.fill("#answer-text", "for q1")
    await page.fill("#answer-budget", "12.5")
    await page.evaluate("document.activeElement.blur()")  # so the 5-second auto refresh runs
    await live.rt.answer(A, "answered on discord")
    await live.messenger.post(Envelope(run=A, type=MsgType.QUESTION, sender="director", to="user",
                                       summary="second question", payload={"kind": "clarification"}))
    await page.wait_for_selector(".ask pre:has-text('second question')", timeout=20000)
    assert await _draft(page) == ("", "")  # the draft belonged to the answered question


async def test_a_paused_provider_is_shown_on_the_run_list_and_in_the_runtime_panel(page, live):
    """The states are marked with the colors of IEC 60073: a run that waits for the operator's answer is blue
    (mandatory action), one held by a provider's pause yellow (abnormal), one in progress green (normal)."""
    question = next(m.envelope for m in await live.messenger.history(B) if m.envelope.type == MsgType.QUESTION)
    await live.messenger.post(Envelope(run=B, type=MsgType.ANSWER, sender="user", to="director", summary="ok",
                                       reply_to=question.id, payload={"kind": "budget", "approved_usd": 5}))
    live.rt._pause_at("openai", time.time() + 3600, "usage_limit", 0, B)  # B now only waits for openai
    live.rt._pause_at("xai", time.time() + 600, "retry", 3, A)
    try:
        await page.goto(f"{live.url}#/")
        await page.wait_for_selector(f".item[data-run='{B}'] .chip.abnormal")
        assert await page.inner_text(f".item[data-run='{B}'] .chip") == "사용량 한도 정지 (openai)"
        # A still waits for its budget answer: that, not xai's cooldown, is its state
        assert await page.inner_text(f".item[data-run='{A}'] .chip.mandatory") == "예산 승인 대기"
        fill = "(sel) => getComputedStyle(document.querySelector(sel)).backgroundColor"
        assert await page.evaluate(fill, f".item[data-run='{A}'] .chip") == "rgb(0, 73, 255)"
        assert await page.evaluate(fill, f".item[data-run='{B}'] .chip") == "rgb(245, 184, 0)"
        assert await page.locator("#rt-state .sq.abnormal").count() == 1
        await page.click("#rt-state")
        panel = await page.inner_text("#rt-pop dl")
        assert "openai 사용량 한도" in panel and "xai 재시도 3회차" in panel and B in panel
        await page.keyboard.press("Escape")
        del live.rt._pauses["openai"]  # the provider's reset: the next poll shows B in progress again
        await page.click(f".item[data-run='{B}']")
        await page.wait_for_selector(f"button[data-action='resume'][data-run='{B}']")
        await page.evaluate("() => { location.hash = '#/'; }")
        await page.wait_for_selector(f".item[data-run='{B}'] .chip.normal")
        assert await page.inner_text(f".item[data-run='{B}'] .chip") == "진행 중"
        assert await page.evaluate(fill, f".item[data-run='{B}'] .chip") == "rgb(21, 128, 61)"
    finally:
        await live.rt.stop()


async def test_the_runtime_mark_follows_the_health_on_every_screen(page, live):
    """The top bar's mark is on every screen, so it reads the runtime's health there too: a pause shows yellow on a
    screen opened first, and its end turns the mark green again on a screen other than the run list."""
    live.rt._pause_at("openai", time.time() + 3600, "usage_limit", 0, B)
    try:
        await page.goto(f"{live.url}#/runs")
        await page.wait_for_selector("#rt-state .sq.abnormal")
        await _go(page, "#/org", ".org .division")
        del live.rt._pauses["openai"]  # the provider's reset, seen by the next poll of this screen
        await page.wait_for_selector("#rt-state .sq.normal")
        live.rt._pause_at("openai", time.time() + 3600, "usage_limit", 0, B)
        await page.reload()  # a screen opened first, before the run list was ever shown
        await page.wait_for_selector(".org .division")
        await page.wait_for_selector("#rt-state .sq.abnormal")
    finally:
        await live.rt.stop()


async def test_an_error_message_is_marked_red_in_the_message_tab(page, live):
    """An ERROR message is a fault in the colors of IEC 60073: its chip in the message tab is filled red."""
    await live.messenger.post(Envelope(run=A, type=MsgType.ERROR, sender="runtime", to="user", summary="boom"))
    try:
        await page.goto(f"{live.url}#/runs")
        await page.click(f".item[data-run='{A}']")
        await page.click(".detail [data-tab='messages']")
        chip = page.locator(".detail .chip.fault", has_text="ERROR")
        await chip.wait_for()
        assert await chip.evaluate("(el) => getComputedStyle(el).backgroundColor") == "rgb(217, 45, 32)"
    finally:
        await live.rt.stop()


async def test_a_failing_run_scan_leaves_the_settings_screen_usable(page, live):
    """The run scan behind the top bar's mark fails (the messenger's REST calls do): the error is shown, and the
    settings screen still shows its form, the place the operator fixes the messenger in."""
    async def failing_scan():
        raise RuntimeError("messenger unreachable")

    live.rt.messenger.list_runs = failing_scan
    try:
        await page.goto(f"{live.url}#/settings")
        await page.wait_for_selector("#toast .msg.err:has-text('messenger unreachable')")
        await page.wait_for_selector("#settings-save")
        assert await page.locator("#rt-state .sq.normal").count() == 0  # no health read: no green
    finally:
        await live.rt.stop()


async def test_the_run_list_keeps_its_scroll_position_across_refreshes(page, live):
    """The run list scrolls in its own region: the redraw of the refresh every 5 seconds keeps the operator's
    position in it instead of moving it back to the top, and keeps the tooltip of the run under the pointer."""
    for i in range(3, 41):
        await live.messenger.post(Envelope(run=f"r20260926-{i:06d}", type=MsgType.DIRECTIVE, sender="user",
                                           to="director", summary=f"d{i}",
                                           payload={"instruction": "do it", "base_branch": "main", "requested_by": "x"}))
    try:
        await page.goto(f"{live.url}#/runs")
        await page.wait_for_selector(".item[data-run='r20260926-000040']")
        top = await page.evaluate("""() => { const list = document.querySelector('.list');
            list.scrollTop = list.scrollHeight; list._old = true; return list.scrollTop; }""")
        assert top > 0
        await page.wait_for_function("() => !document.querySelector('.list')._old")  # the next refresh drew it anew
        assert await page.evaluate("document.querySelector('.list').scrollTop") == top
        # the tooltip of the run under the pointer stays: the restored position is not a scroll of the operator's
        await page.hover(".item[data-run='r20260926-000040']")
        await page.wait_for_selector("#tipbox:not([hidden])")
        await page.evaluate("() => { document.querySelector('.list')._old = true; }")
        await page.wait_for_function("() => !document.querySelector('.list')._old")
        await page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
        assert await page.locator("#tipbox").is_visible()
    finally:
        await live.rt.stop()


async def test_the_runtime_popup_keeps_its_scroll_position_across_refreshes(page, live):
    """The runtime popup scrolls on its own in a low window: the refresh that redraws it keeps the position."""
    await page.set_viewport_size({"width": 1280, "height": 260})
    try:
        await page.goto(f"{live.url}#/runs")
        await page.wait_for_selector("#runs-new")
        await page.click("#rt-state")
        await page.wait_for_selector("#rt-pop dl")
        top = await page.evaluate("""() => { const pop = document.querySelector('#rt-pop');
            pop.scrollTop = pop.scrollHeight; pop._old = true; return pop.scrollTop; }""")
        assert top > 0
        await page.wait_for_function("() => !document.querySelector('#rt-pop')._old")  # the next refresh drew it anew
        assert await page.evaluate("document.querySelector('#rt-pop').scrollTop") == top
    finally:
        await live.rt.stop()

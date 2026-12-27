"""The run page of a live dashboard: answer drafts, run switching, late responses, and the Markdown input box
of an instruction and an answer."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator
from urllib.parse import parse_qs, urlsplit

import pytest

from src.dashboard.server import DashboardServer
from src.domain.envelope import Envelope, MsgType, Usage
from tests.browser.conftest import tooltip_faults_on
from tests.conftest import build_runtime

A, B = "r20260926-000001", "r20260926-000002"
# an instruction in Markdown; the tag in it must reach the screen as text, never as an element that loads or runs
INSTRUCTION = ("# Add a **login** page\n\n## Work\n- form\n- session\n\n"
               '<img src="/missing.png" onerror="window.tagRan = true">')
HEIGHT = "(el) => el.getBoundingClientRect().height"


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

    await page.route(f"**/api/runs/{A}?message_limit=0", delay)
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

    await page.route(f"**/api/runs/{B}?message_limit=0", delay)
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


async def test_the_cost_of_a_run_names_the_part_the_budget_leaves_out(page, live):
    """The cost shown counts the turns on a Claude Code login at list price. Its tooltip names the part the run
    budget does not count, and says nothing of it for a run that has none."""
    await live.messenger.post(Envelope(run=A, type=MsgType.STATUS, sender="runtime", to="log",
                                       usage=Usage(model="opus", usd=1.25, subscription_usd=1.0)))
    await live.messenger.post(Envelope(run=B, type=MsgType.STATUS, sender="runtime", to="log",
                                       usage=Usage(model="gpt", usd=0.5)))
    cost = ".head .meta > span.tip:not(.chip)"
    await page.goto(f"{live.url}#/runs/{A}")
    await page.wait_for_selector(f"#answer-form[data-run='{A}']")
    assert await page.inner_text(cost) == "$1.2500"
    assert "예산에서 제외한 구독 로그인 사용분 $1.0000" in await page.get_attribute(cost, "data-tip")
    await page.click(f".item[data-run='{B}']")
    await page.wait_for_selector(f"#answer-form[data-run='{B}']")
    assert await page.inner_text(cost) == "$0.5000"
    assert "예산에서 제외한" not in await page.get_attribute(cost, "data-tip")


async def test_the_tooltips_of_a_run_are_one_sentence_in_the_polite_form(page, live):
    """The run list, the head of a run and each of its tabs: a tooltip is one sentence in the polite form or
    lines that only name facts (times, counts, a branch)."""
    await page.goto(f"{live.url}#/runs/{A}")
    await page.wait_for_selector(f"#answer-form[data-run='{A}']")
    # the question asks for a budget: what the state means, then on the next line what the operator does
    budget = "정해진 예산이 모두 소진되었습니다.\n계속하려면 작업의 '예산 승인' 항목에서 예산을 늘려주세요."
    assert await page.get_attribute(".head .meta .chip", "data-tip") == budget
    refreshed = await page.get_attribute("[data-refresh]", "data-tip")  # the sentence, then the age on the next line
    assert re.fullmatch(r"작업 목록을 새로고침 합니다\.\n\d+초 전에 새로고침되었습니다\.", refreshed)
    tabs = await page.locator(".tabs [data-tab]").evaluate_all("(tabs) => tabs.map((tab) => tab.dataset.tab)")
    assert "messages" in tabs
    for tab in tabs:
        await page.click(f".tabs [data-tab='{tab}']")
        await page.wait_for_selector(f".tabs [data-tab='{tab}'].active")
        assert await tooltip_faults_on(page) == {}
    await page.click(".tabs [data-tab='messages']")
    await page.select_option("#type-filter", "QUESTION")
    await page.wait_for_selector("#message-total.tip")
    assert await page.get_attribute("#message-total", "data-tip") == "조건에 맞는 메시지는 1건입니다."
    assert await tooltip_faults_on(page) == {}


async def _post_notes(live, count: int, start: int = 0) -> None:
    for i in range(start, start + count):
        await live.messenger.post(Envelope(run=A, type=MsgType.STATUS, sender="runtime", to="log", summary=f"note {i}"))


async def _open_messages(page, live) -> None:
    await page.goto(f"{live.url}#/runs/{A}")
    await page.click(".detail [data-tab='messages']")
    await page.wait_for_selector("#message-total")


async def _shown(page) -> tuple[int, str, str]:
    """How many messages are on the page, and the summaries of the first and the last of them."""
    rows = await page.locator(".tabbody tbody tr td:last-child").all_text_contents()
    return len(rows), rows[0], rows[-1]


async def test_the_message_tab_pages_through_every_message(page, live):
    await _post_notes(live, 248)  # with the DIRECTIVE and the QUESTION of the run: 250
    await _open_messages(page, live)
    assert await page.inner_text(".tabs [data-tab='messages'] .n") == "99+"
    assert await page.inner_text("#message-total") == "총 250건"
    assert await page.locator("#page-size option").all_text_contents() == ["10개씩", "20개씩", "50개씩", "100개씩"]
    assert await page.input_value("#page-size") == "20"
    controls = await page.locator(".tabbody .toolbar > *").evaluate_all("(els) => els.map((el) => el.id)")
    assert controls == ["page-size", "type-filter", "search", "message-total"]
    assert await _shown(page) == (20, "note 247", "note 228")
    assert await page.locator(".pager").count() == 2  # above and below the list
    assert await page.locator(".pager").first.locator("button, span").all_text_contents() == ["이전", "1", "2", "…", "13", "다음"]
    assert await page.is_disabled("#page-top-previous") and await page.is_disabled("#page-bottom-previous")

    await page.click("#page-bottom-next")
    await page.wait_for_selector("#page-top-2[aria-current]")
    assert await _shown(page) == (20, "note 227", "note 208")
    assert await page.evaluate("document.activeElement.id") == "page-bottom-next"  # ready for the next click
    await page.click("#page-top-13")
    await page.wait_for_selector("#page-top-13[aria-current]")
    assert await _shown(page) == (10, "note 7", "d")  # the oldest message is within reach
    assert await page.is_disabled("#page-top-next")

    await page.select_option("#page-size", "100")  # another size starts from the newest message again
    await page.wait_for_selector("#page-top-1[aria-current]")
    assert await _shown(page) == (100, "note 247", "note 148")
    assert await page.locator(".pager").first.locator("button").all_text_contents() == ["이전", "1", "2", "3", "다음"]


@pytest.mark.parametrize(("messages", "title"), [(98, "98"), (99, "99+")])
async def test_the_title_of_the_message_tab_counts_to_98(page, live, messages, title):
    await _post_notes(live, messages - 2)
    await _open_messages(page, live)
    assert await page.inner_text(".tabs [data-tab='messages'] .n") == title
    assert await page.inner_text("#message-total") == f"총 {messages}건"


async def test_a_type_and_a_search_find_messages_on_every_page(page, live):
    await _post_notes(live, 60)
    await _open_messages(page, live)
    assert await page.locator(".pager").first.locator("button, span").all_text_contents() == ["이전", "1", "2", "3", "4", "다음"]
    await page.click("#page-top-3")
    await page.wait_for_selector("#page-top-3[aria-current]")
    await page.select_option("#type-filter", "DIRECTIVE")  # the oldest message: on the last page of the list
    await page.wait_for_selector(".tabbody tbody tr:only-child")
    assert await _shown(page) == (1, "d", "d")
    assert await page.locator(".pager").count() == 0  # one page: nothing to turn
    assert await page.inner_text("#message-total") == "총 62건"  # what is filtered out still counts
    await page.select_option("#type-filter", "")
    searched = set()
    page.on("request", lambda request: searched.update(parse_qs(urlsplit(request.url).query).get("search", [])))
    await page.type("#search", "NOTE 5")  # 5 and 50 to 59
    await page.wait_for_selector("#message-total[data-tip*='11건']")
    assert searched == {"NOTE 5"}  # one request for the text, not one per character
    assert await _shown(page) == (11, "note 59", "note 5")
    assert await page.input_value("#search") == "NOTE 5"
    assert await page.evaluate("document.activeElement.id") == "search"


async def test_the_messages_keep_coming_in_after_a_choice_and_during_a_search(page, live):
    """The count must not look stuck while the run goes on: a filter just used does not stop the 5-second refresh."""
    async def arrives_by_itself(asked: str, choose, total: int) -> None:
        """Post a message only after the list asked for by ``choose`` was answered: the refresh has to bring it."""
        async with page.expect_response(lambda answer: asked in answer.url):
            await choose()
        await _post_notes(live, 1)
        await page.wait_for_selector(f"#message-total:has-text('총 {total}건')", timeout=8000)

    async def pick(box: str, value: str) -> None:
        await page.focus(box)  # as a click does; select_option alone leaves the focus where it is
        await page.select_option(box, value)

    await _open_messages(page, live)
    await arrives_by_itself("type=QUESTION", lambda: pick("#type-filter", "QUESTION"), 3)
    await arrives_by_itself("size=50", lambda: pick("#page-size", "50"), 4)
    await arrives_by_itself("search=need", lambda: page.type("#search", "need"), 5)
    assert await page.evaluate("document.activeElement.id") == "search"
    assert await page.input_value("#search") == "need"
    assert await _shown(page) == (1, "need budget", "need budget")


async def test_a_page_that_arrives_late_does_not_replace_the_one_asked_for_after_it(page, live):
    await _post_notes(live, 98)
    await _open_messages(page, live)
    arrived = asyncio.Event()

    async def delay(route, request):
        await asyncio.sleep(1)
        await route.continue_()
        arrived.set()

    await page.route("**/messages?page=2&*", delay)
    await page.click("#page-top-2")
    await page.click("#page-top-5")
    await page.wait_for_selector("#page-top-5[aria-current]")
    await asyncio.wait_for(arrived.wait(), 5)
    await page.wait_for_timeout(500)
    assert await _shown(page) == (20, "note 17", "d")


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


async def test_the_work_item_tab_starts_with_the_progress_and_follows_the_run(page, live):
    """The first entry of the tab is the percent, the todo list and the current work. A title an agent wrote is
    text on the page, and the next poll shows an approval."""
    async def post(type_: MsgType, to: str, item: str | None = None, sender: str = "director", **payload) -> None:
        await live.messenger.post(Envelope(run=A, type=type_, sender=sender, to=to, work_item=item, payload=payload))

    login, docs = 'Build the login <img src="/missing.png" onerror="window.tagRan = true">', "Write the guide"
    await post(MsgType.DISPATCH_PLAN, "log", work_orders=[
        {"id": "W1", "division": "engineering", "objective": login},
        {"id": "W2", "division": "governance", "objective": docs}])
    await post(MsgType.WORK_ORDER, "div:engineering", "W1")
    await page.goto(f"{live.url}#/runs/{A}")
    await page.click(".detail [data-tab='items']")
    await page.wait_for_selector(".progress .todo")
    assert await page.evaluate("document.querySelector('.tabbody').firstElementChild.className") == "progress"
    shown = """() => [document.querySelector('.progress .total b').innerText,
        ...[...document.querySelector('.progress .todo').querySelectorAll('.what')].map((el) =>
            [el.className.replace('what ', ''), el.innerText.trim(), el.nextElementSibling.nextElementSibling.innerText])]"""
    report = ["planned", "최종 검증과 보고서 작성", ""]
    assert await page.evaluate(shown) == ["0%", ["active", login, "0%"], ["planned", docs, "0%"], report]
    current = page.locator(".progress .todo").nth(1)
    assert (await current.inner_text()).split("\n") == ["지시 분석", "director", "계획 수립", login, "W1", "div:engineering"]
    assert await page.evaluate("window.tagRan") is None and await page.locator(".progress img").count() == 0
    await post(MsgType.REVIEW, "div:engineering", "W1", verdict="APPROVE")
    await page.wait_for_selector(".progress .what.done", timeout=20000)
    assert await page.evaluate(shown) == ["45%", ["done", login, "100%"], ["planned", docs, "0%"], report]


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


async def _new_run_dialog(page, live) -> None:
    await page.goto(f"{live.url}#/runs")
    await page.click("#runs-new")
    await page.wait_for_selector("#start-instruction")


async def test_the_instruction_box_is_as_tall_as_its_lines(page, live):
    """The box grows and shrinks with the text; past a share of the window it scrolls instead, so that the
    dialog's buttons stay on screen."""
    await _new_run_dialog(page, live)
    box = page.locator("#start-instruction")
    assert await page.evaluate("document.activeElement.id") == "start-instruction"
    empty = await box.evaluate(HEIGHT)
    await box.fill("\n".join(f"line {i}" for i in range(10)))
    ten = await box.evaluate(HEIGHT)
    assert ten > empty and await box.evaluate("(el) => el.scrollHeight <= el.clientHeight")  # every line shows
    await box.press("Control+End")
    await box.press("Enter")  # typing grows it like any other input
    assert await box.evaluate(HEIGHT) > ten
    await box.fill("\n".join(f"line {i}" for i in range(300)))
    capped = await box.evaluate(HEIGHT)
    window = await page.evaluate("innerHeight")
    assert ten < capped <= window * 0.55 + 1 and await box.evaluate("(el) => el.scrollHeight > el.clientHeight")
    submit = await page.locator("#start-form button[type=submit]").bounding_box()
    assert submit["y"] + submit["height"] <= window
    await box.fill("one line")
    assert await box.evaluate(HEIGHT) == empty


async def test_the_preview_tab_shows_the_text_rendered_and_keeps_what_was_written(page, live):
    await _new_run_dialog(page, live)
    await page.click("#start-instruction-preview")  # nothing written yet
    await page.wait_for_selector(".dialog .mdview .muted")
    await page.click("#start-instruction-write")
    assert await page.evaluate("document.activeElement.id") == "start-instruction"  # back in the box, ready to type
    await page.fill("#start-instruction", INSTRUCTION)
    await page.click("#start-instruction-preview")
    await page.wait_for_selector(".dialog .mdview h1")
    assert await page.inner_text(".dialog .mdview h1") == "Add a login page"
    assert await page.inner_text(".dialog .mdview h1 strong") == "login"
    assert await page.locator(".dialog .mdview li").all_inner_texts() == ["form", "session"]
    assert await page.locator("#start-instruction").is_hidden()
    assert "active" in await page.get_attribute("#start-instruction-preview", "class")
    # the tag is text: no element was made of it and its handler did not run
    assert await page.locator(".dialog .mdview img").count() == 0
    assert "<img" in await page.inner_text(".dialog .mdview")
    assert await page.evaluate("window.tagRan") is None
    await page.keyboard.press("Escape")  # closing the dialog keeps the draft; it opens on the write tab again
    await page.click("#runs-new")
    assert await page.locator("#start-instruction").is_visible()
    assert await page.input_value("#start-instruction") == INSTRUCTION


async def test_a_run_started_in_markdown_is_titled_by_its_first_line_and_shows_the_instruction(page, live):
    await _new_run_dialog(page, live)
    await page.fill("#start-instruction", INSTRUCTION)
    await page.click("#start-instruction-preview")  # started from the preview tab: the text of the box is sent
    await page.wait_for_selector(".dialog .mdview h1")
    await page.click("#start-form button[type=submit]")
    await page.wait_for_selector(".detail .head h2")
    assert await page.inner_text(".detail .head h2") == "Add a login page"
    run = await page.get_attribute(".detail", "data-run")
    assert run not in (A, B)
    assert await page.inner_text(f".item[data-run='{run}'] .ttl") == "Add a login page"
    directive = (await live.messenger.history(run))[0].envelope
    assert directive.payload["instruction"] == INSTRUCTION  # the agents get the text as it was written
    await page.click(".detail [data-tab='instruction']")
    assert await page.inner_text(".detail .mdview h2") == "Work"
    assert await page.locator(".detail .mdview li").all_inner_texts() == ["form", "session"]
    assert await page.locator(".detail .mdview img").count() == 0 and await page.evaluate("window.tagRan") is None
    await page.click("#runs-new")  # the next run starts from an empty box
    assert await page.input_value("#start-instruction") == ""
    assert await page.locator("#start-instruction").is_visible()


async def test_an_answer_in_markdown_keeps_its_tab_and_height_and_is_sent_as_written(page, live):
    text = "1. keep the sessions in **Redis**\n2. approved\n\n" + "\n".join(f"- note {i}" for i in range(8))
    await page.goto(f"{live.url}#/runs/{A}")
    await page.wait_for_selector("#answer-text")
    empty = await page.locator("#answer-text").evaluate(HEIGHT)
    await page.fill("#answer-text", text)
    tall = await page.locator("#answer-text").evaluate(HEIGHT)
    assert tall > empty
    await _go(page, "#/org", ".org .division")
    await _go(page, f"#/runs/{A}", f"#answer-form[data-run='{A}']")
    assert await page.locator("#answer-text").evaluate(HEIGHT) == tall  # the redrawn box fits the draft again
    await page.click("#answer-text-preview")
    await page.wait_for_selector(".ask .mdview strong")
    await _go(page, "#/org", ".org .division")
    await _go(page, f"#/runs/{A}", f"#answer-form[data-run='{A}']")
    assert await page.inner_text(".ask .mdview strong") == "Redis"  # still on the preview tab
    await page.click(f".item[data-run='{B}']")
    await page.wait_for_selector(f"#answer-form[data-run='{B}']")
    assert await page.locator("#answer-text").is_visible() and await _draft(page) == ("", "")  # B's own box
    await page.click(f".item[data-run='{A}']")
    await page.wait_for_selector(f"#answer-form[data-run='{A}'] .mdview strong")
    await page.click("#answer-form button[type=submit]")
    await page.wait_for_selector("#answer-form", state="detached")
    answer = (await live.messenger.history(A))[-1].envelope
    assert answer.type == MsgType.ANSWER and answer.payload["text"] == text


async def _add_department(live, run: str, name: str) -> None:
    """An organization change of ``run`` as the runtime applies it: on the branch of the run."""
    ctx = await live.rt.context(run)
    await live.rt.apply_org(ctx, lambda org: org.add_department(name, name, "a new department", "engineering"), name)


async def _departments(page) -> list[str]:
    return await page.locator(".org .dept h3").all_text_contents()


async def test_the_org_screen_follows_the_newest_run_until_another_organization_is_picked(page, live):
    await _add_department(live, A, "Archive")
    await page.goto(f"{live.url}#/org")
    await page.wait_for_selector(".org .division")
    options = await page.locator("#org-source option").evaluate_all("(els) => els.map((el) => el.value)")
    assert options == ["", B, A] and await page.input_value("#org-source") == B  # the newest run first
    assert not {"Security", "Archive"} & set(await _departments(page))  # B has not changed the organization yet
    assert await tooltip_faults_on(page) == {}

    await _add_department(live, B, "Security")
    await page.wait_for_selector(".org .dept h3:has-text('Security')", timeout=8000)  # by the refresh alone

    await page.select_option("#org-source", A)
    await page.wait_for_selector(".org .dept h3:has-text('Archive')")
    assert "Security" not in await _departments(page)
    await _add_department(live, A, "Backup")
    await page.wait_for_selector(".org .dept h3:has-text('Backup')", timeout=8000)  # a pick does not stop the refresh

    await page.select_option("#org-source", "")
    await page.wait_for_selector(".org .division")
    assert not {"Security", "Archive"} & set(await _departments(page))  # the project has the changes after a merge

    await live.messenger.post(Envelope(run=B, type=MsgType.CANCEL, sender="user", to="director"))
    await page.reload()  # nothing is picked: the newest run that is not cancelled
    await page.wait_for_selector(".org .dept h3:has-text('Archive')")
    assert await page.input_value("#org-source") == A


async def test_an_organization_that_arrives_late_is_not_shown_under_another_pick(page, live):
    await _add_department(live, B, "Security")
    asked = asyncio.Event()

    async def delay(route, request):
        asked.set()
        await asyncio.sleep(1)
        await route.continue_()

    await page.goto(f"{live.url}#/org")
    await page.wait_for_selector(".org .dept h3:has-text('Security')")
    await page.route(f"**/api/org?run={B}", delay)
    await asyncio.wait_for(asked.wait(), 8)  # a refresh asks for B's organization once more
    await page.select_option("#org-source", "")
    await page.wait_for_selector(".org .division", timeout=4000)  # right after B's answer, not at the next refresh
    assert "Security" not in await _departments(page)


async def test_the_org_screen_offers_no_choice_while_there_is_no_run(page, repo):
    rt = build_runtime(repo, lambda *_: None)[0]
    server = DashboardServer(rt, port=0, live=True)
    try:
        await page.goto(f"{await server.start()}#/org")
        await page.wait_for_selector(".org .division")
        assert await page.locator("#org-source").count() == 0
    finally:
        await server.stop()


async def test_enter_continues_a_list_and_tab_indents_it(page, live):
    await _new_run_dialog(page, live)
    box = page.locator("#start-instruction")

    async def typed(keys: list[str]) -> str:
        for key in keys:
            await (page.keyboard.press(key) if key in ("Enter", "Tab", "Shift+Tab") else page.keyboard.type(key))
        return await box.input_value()

    assert await typed(["- one", "Enter", "two"]) == "- one\n- two"  # the next item gets the marker
    assert await typed(["Tab"]) == "- one\n    - two"  # one level in, the caret stays behind the text
    assert await typed(["Enter", "three", "Shift+Tab"]) == "- one\n    - two\n- three"
    assert await typed(["Enter", "Enter"]) == "- one\n    - two\n- three\n"  # an empty item ends the list
    assert await typed(["9. nine", "Enter", "ten"]) == "- one\n    - two\n- three\n9. nine\n10. ten"
    await box.fill("")
    assert await typed(["- [x] done", "Enter", "next"]) == "- [x] done\n- [ ] next"  # a task item starts unchecked
    await box.fill("")
    assert await typed(["> quoted", "Enter", "more"]) == "> quoted\n> more"
    await box.fill("")
    assert await typed(["plain", "Enter", "text"]) == "plain\ntext"  # outside a list Enter is only a line break
    await box.fill("- one\n- two")
    await box.press("Control+a")
    assert await typed(["Tab"]) == "    - one\n    - two"  # every line of the selection moves
    assert await typed(["Shift+Tab"]) == "- one\n- two"
    assert await page.evaluate("document.activeElement.id") == "start-instruction"


async def test_keys_the_box_does_not_use_keep_their_usual_meaning(page, live):
    """Tab outside a list moves the focus as on any form, and an Enter that belongs to an input method (the one
    that ends the composition of a Korean syllable) is not taken for a new list item."""
    await _new_run_dialog(page, live)
    box = page.locator("#start-instruction")
    await box.fill("plain text")
    await page.keyboard.press("Tab")
    assert await page.evaluate("document.activeElement.id") == "start-base"
    await page.keyboard.press("Shift+Tab")
    assert await page.evaluate("document.activeElement.id") == "start-instruction"
    await box.fill("- one")
    await page.keyboard.press("Shift+Tab")  # nothing to move out: the focus goes to the control before the box
    assert await page.evaluate("document.activeElement.id") == "start-instruction-preview"
    assert await box.input_value() == "- one"
    await box.focus()
    await box.press("Control+End")
    # dispatchEvent returns false when the page cancelled the key
    key = """([init]) => document.querySelector('#start-instruction').dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, ...init }))"""
    assert await page.evaluate(key, [{"isComposing": True}]) is True
    # the key that ends a composition can arrive with isComposing already false; its keyCode is still 229
    assert await page.evaluate(key, [{"keyCode": 229}]) is True
    assert await box.input_value() == "- one"
    assert await page.evaluate(key, [{}]) is False and await box.input_value() == "- one\n- "


async def test_the_write_tab_says_how_the_box_helps_without_explaining_markdown(page, live):
    await _new_run_dialog(page, live)
    await page.hover("#start-instruction-write")
    await page.wait_for_selector("#tipbox:not([hidden])")
    assert await page.inner_text("#tipbox") == ("Markdown 서식으로 작성합니다.\n"
                                                "- 목록에서 Enter: 다음 항목\n- 목록에서 Tab: 들여쓰기")

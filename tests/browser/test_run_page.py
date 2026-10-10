"""The run page of a live dashboard: answer drafts, run switching and late responses."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from adw.dashboard.server import DashboardServer
from adw.domain.envelope import Envelope, MsgType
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
    await page.click(f"tr.row[data-run='{B}']")
    await page.wait_for_selector(f"#answer-form[data-run='{B}']")
    assert await _draft(page) == ("", "")  # B never sees A's draft
    await page.fill("#answer-text", "for B")
    await _go(page, "#/org", "section.panel")
    await _go(page, f"#/runs/{A}", f"#answer-form[data-run='{A}']")
    assert await _draft(page) == ("for A", "12.5")  # a detour to another page keeps A's draft
    await _go(page, "#/models", "section.panel")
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
    await page.wait_for_selector(f"section.panel h2:has-text('{B}')")
    await page.wait_for_timeout(4000)  # A's delayed response has arrived by now
    headings = await page.locator("section.panel h2").all_inner_texts()
    assert any(B in h for h in headings) and not any(A in h for h in headings)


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
    await page.click(f"tr.row[data-run='{B}']")
    await page.wait_for_timeout(1000)  # B's detail is still loading
    assert await page.evaluate("location.hash") == f"#/runs/{B}"
    assert await page.locator("#answer-form").count() == 0  # A's form (with A's draft) must not be submittable for B
    assert posts == []


async def test_the_next_question_gets_an_empty_form(page, live):
    await page.goto(f"{live.url}#/runs/{A}")
    await page.wait_for_selector("#answer-form")
    await page.fill("#answer-text", "for q1")
    await page.fill("#answer-budget", "12.5")
    await page.click("body")  # blur, so the 5-second auto refresh runs
    await live.rt.answer(A, "answered on discord")
    await live.messenger.post(Envelope(run=A, type=MsgType.QUESTION, sender="director", to="user",
                                       summary="second question", payload={"kind": "clarification"}))
    await page.wait_for_selector("section.panel pre:has-text('second question')", timeout=20000)
    assert await _draft(page) == ("", "")  # the draft belonged to the answered question

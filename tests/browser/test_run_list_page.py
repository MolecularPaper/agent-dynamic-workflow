"""The run list of a live dashboard: picking runs, hiding them, showing them again and deleting them."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import pytest

from src.dashboard.hidden_runs import hidden_runs_path
from tests.browser.conftest import tooltip_faults_on
from tests.browser.test_run_page import A, B, LiveDashboard


@pytest.fixture
async def live(repo, tmp_path, monkeypatch) -> AsyncIterator[LiveDashboard]:
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))  # where the hidden runs of the project are kept
    async with LiveDashboard(repo) as d:
        yield d


async def _listed(page) -> list[str]:
    """The runs of the tab on display, top to bottom, whether the list opens them or picks them."""
    return await page.locator(".side .list .item").evaluate_all(
        "(items) => items.map((item) => item.dataset.run || item.querySelector('[data-pick]').dataset.pick)")


async def _pick(page, run: str) -> None:
    await page.click(f"#pick-{run}")
    await page.wait_for_selector(f"#pick-{run}:checked")


async def test_picked_runs_are_hidden_and_shown_again_from_the_tab_of_the_hidden_runs(page, live, repo):
    await page.goto(f"{live.url}#/runs")
    await page.wait_for_selector(f".item[data-run='{A}']")
    assert await page.locator(".side .tabs").count() == 0  # no tab while no run is hidden
    assert await page.text_content(".side .sum") == "run 2개 · $0.0000"

    await page.click("#runs-pick")
    await page.wait_for_selector(f"#pick-{A}")
    assert await page.text_content(".side .sum") == "0개 선택"
    assert await page.is_disabled("[data-bulk='hide']") and await page.locator("[data-bulk='unhide']").count() == 0
    await _pick(page, A)
    assert await page.text_content(".side .sum") == "1개 선택" and await page.locator(".item.pick.on").count() == 1
    await page.click("[data-bulk='hide']")
    await page.wait_for_selector("#toast .msg.ok:has-text('run 1개를 숨겼습니다.')")
    await page.wait_for_selector("#runs-pick")  # the selection ends with the action
    assert await _listed(page) == [B]
    assert await page.locator(".side .tabs button").all_text_contents() == ["목록1", "숨김1"]
    assert json.loads(hidden_runs_path(repo).read_text(encoding="utf-8")) == [A]
    assert len(await live.messenger.history(A)) == 2  # nothing was posted into the run

    await page.reload()  # the choice is kept on this machine, not in the page
    await page.wait_for_selector("[data-list='hidden']")
    await page.click("[data-list='hidden']")
    await page.wait_for_selector("[data-list='hidden'].active")
    assert await _listed(page) == [A] and await page.text_content(".side .sum") == "run 1개 · $0.0000"
    await page.click(f".item[data-run='{A}']")
    await page.wait_for_selector(".head .meta .chip:has-text('숨김')")
    assert await page.get_attribute(".head .meta .chip:has-text('숨김')", "data-tip") == "목록에서 숨긴 run입니다."

    await page.click("#runs-pick")
    await page.wait_for_selector("[data-bulk='unhide']")
    assert await page.locator("[data-bulk='hide']").count() == 0  # a hidden run is shown again, not hidden twice
    await page.click("#runs-pick-all")
    await page.wait_for_selector(f"#pick-{A}:checked")
    assert await page.text_content("#runs-pick-all") == "선택 해제"
    await page.click("[data-bulk='unhide']")
    await page.wait_for_selector("#toast .msg.ok:has-text('run 1개를 목록에 다시 표시했습니다.')")
    await page.wait_for_function("() => !document.querySelector('.side .tabs')")  # the last hidden run left the tab
    assert sorted(await _listed(page)) == [A, B]
    assert await page.locator(".head .meta .chip:has-text('숨김')").count() == 0


async def test_the_button_of_a_running_action_counts_the_runs_done_and_holds_the_others(page, live):
    gate = asyncio.Event()

    async def hold(route):
        await gate.wait()
        await route.continue_()

    await page.route("**/api/runs/*/hide", hold)
    await page.goto(f"{live.url}#/runs")
    await page.wait_for_selector("#runs-pick")
    await page.click("#runs-pick")
    await page.click("#runs-pick-all")
    await page.wait_for_selector(f"#pick-{A}:checked")
    assert await page.text_content(".side .sum") == "2개 선택"
    await page.click("[data-bulk='hide']")
    await page.wait_for_selector("[data-bulk='hide'].busy")
    assert await page.text_content("[data-bulk='hide']") == "숨기는 중 0/2"
    for held in ("[data-bulk='hide']", "[data-bulk='delete']", "#runs-pick-end", "#runs-pick-all", f"#pick-{A}"):
        assert await page.is_disabled(held), held
    gate.set()
    await page.wait_for_selector("#toast .msg.ok:has-text('run 2개를 숨겼습니다.')")
    assert await _listed(page) == []  # every run is hidden: the list tab is empty and the tab of the hidden runs is offered
    assert await page.locator(".side .tabs button").all_text_contents() == ["목록0", "숨김2"]


async def test_picked_runs_are_deleted_after_the_question_and_a_run_in_progress_is_reported(page, live):
    await live.rt.cancel(A)  # A is over; B still waits for an answer
    await page.goto(f"{live.url}#/runs/{A}")
    await page.wait_for_selector(".head h2")
    await page.click("#runs-pick")
    await page.click("#runs-pick-all")
    await page.wait_for_selector(f"#pick-{A}:checked")
    await page.click("[data-bulk='delete']")
    await page.wait_for_selector(".dialog.danger")
    assert await page.text_content(".dialog p") == ("run 2개를 삭제합니까?\n"
                                                    "메시지 이력, 브랜치, worktree, 트레이스가 삭제되고 복구할 수 없습니다.\n"
                                                    "진행 중인 run은 삭제되지 않습니다.")
    await page.click("#confirm-cancel")
    await page.wait_for_function("() => !document.querySelector('.dialog')")
    assert len(await live.messenger.history(A)) == 3 and await page.text_content(".side .sum") == "2개 선택"

    await page.click("[data-bulk='delete']")
    await page.click("#confirm-ok")
    await page.wait_for_selector("#toast .msg.ok:has-text('run 1개를 삭제했습니다.')")
    error = await page.text_content("#toast .msg.err")
    assert error == ("run 1개를 삭제하지 못했습니다. 진행 중인 run은 삭제할 수 없습니다. run 화면의 'run 취소'로 run을 취소한 뒤 "
                     "다시 삭제하세요.")
    await page.wait_for_selector("#runs-pick")
    assert await _listed(page) == [B]
    assert await live.messenger.history(A) == [] and len(await live.messenger.history(B)) == 2
    # the run on display was deleted: the page leaves it instead of asking for a run that is gone
    assert await page.evaluate("location.hash") == "#/runs" and await page.locator(".head h2").count() == 0


async def test_a_dashboard_that_only_observes_offers_no_deletion(page, live):
    live.server.live = False
    await page.goto(f"{live.url}#/runs")
    await page.wait_for_selector("#runs-pick")
    assert await page.get_attribute("#runs-pick", "data-tip") == "숨길 run을 선택합니다."
    await page.click("#runs-pick")
    await page.wait_for_selector("[data-bulk='hide']")
    assert await page.locator("[data-bulk='delete']").count() == 0


async def test_the_tooltips_of_the_selection_are_one_sentence_in_the_polite_form(page, live):
    await page.goto(f"{live.url}#/runs")
    await page.wait_for_selector("#runs-pick")
    assert await page.get_attribute("#runs-pick", "data-tip") == "숨기거나 삭제할 run을 선택합니다."
    await page.click("#runs-pick")
    await page.wait_for_selector("[data-bulk='delete']")
    assert await page.get_attribute("[data-bulk='hide']", "data-tip") == "선택한 run을 목록에서 숨깁니다."
    assert await page.get_attribute("[data-bulk='delete']", "data-tip") == ("선택한 run을 삭제합니다.\n"
                                                                            "삭제한 run은 복구할 수 없습니다.")
    assert await tooltip_faults_on(page) == {}
    await _pick(page, A)
    await page.click("[data-bulk='hide']")
    await page.wait_for_selector("[data-list='hidden']")
    await page.click("[data-list='hidden']")
    await page.wait_for_selector("[data-list='hidden'].active")
    assert await page.get_attribute("#runs-pick", "data-tip") == "목록에 다시 표시하거나 삭제할 run을 선택합니다."
    await page.click("#runs-pick")
    await page.wait_for_selector("[data-bulk='unhide']")
    assert await page.get_attribute("[data-bulk='unhide']", "data-tip") == "선택한 run을 목록에 다시 표시합니다."
    assert await tooltip_faults_on(page) == {}

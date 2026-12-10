"""The desktop app's pages: project selection, the settings form, secrets and runtime control."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import yaml

from src.config import CONFIG_PATH, MODELS_PATH
from tests.browser.conftest import open_project


async def open_settings(page, group: str, selector: str) -> None:
    """Open one entry of the settings menu and wait for an element of its form."""
    await page.click(f".side a[href='#/settings/{group}']")
    await page.wait_for_selector(selector)


async def test_project_setup_settings_secrets_and_runtime_flow(page, desktop):
    await page.goto(desktop.url)
    await page.wait_for_selector("text=선택되지 않음")
    # open a repository through the folder browser (no native dialog outside pywebview)
    await page.fill("#app-project-path", str(desktop.root))
    await page.click("#app-pick")
    await page.wait_for_selector(".browse")
    names = await page.locator("[data-browse]").all_inner_texts()
    assert any("alpha" in n for n in names) and any("bravo" in n for n in names)
    await page.click("[data-browse]:has-text('alpha')")
    await page.wait_for_selector("#browse-choose:not([disabled])")
    await page.click("#browse-choose")
    await page.wait_for_selector("text=새로 만들었습니다")  # .adw/config.yaml + registry were created
    assert (desktop.alpha / CONFIG_PATH).exists()

    # settings: edit fields of several types, add a provider, save, reload shows the saved values
    # (the form shows one menu entry at a time; edits made under one entry are kept while another is open)
    await page.click("a[href='#/settings']")
    await page.wait_for_selector("#settings-save")
    await open_settings(page, "messenger", "#f-messenger-discord-guild_id")
    await page.fill("#f-messenger-discord-guild_id", "123456789012345678")  # > 2^53: must survive as a string
    await open_settings(page, "workflow", "#f-workflow-budget_usd")
    await page.fill("#f-workflow-budget_usd", "42.5")
    await open_settings(page, "checks", "#f-checks-commands")
    await page.fill("#f-checks-commands", "pytest -q\nruff check")
    await open_settings(page, "models", "#f-models-strategy")
    await page.select_option("#f-models-strategy", "quality_first")
    await page.fill("#prov-new-name", "deepseek")
    await page.select_option("#prov-new-kind", "openai_compat")
    await page.click("#prov-add")
    await page.wait_for_selector("#prov-deepseek-base_url")
    await page.fill("#prov-deepseek-base_url", "https://api.deepseek.com")
    assert "5건 변경" in await page.inner_text("#settings-save")
    await page.click("#settings-save")
    await page.wait_for_selector(".msg.ok:has-text('saved')")
    await page.wait_for_function("document.querySelector('#f-models-strategy').value === 'quality_first'")
    await open_settings(page, "messenger", "#f-messenger-discord-guild_id")
    assert await page.input_value("#f-messenger-discord-guild_id") == "123456789012345678"
    await open_settings(page, "workflow", "#f-workflow-budget_usd")
    assert await page.input_value("#f-workflow-budget_usd") == "42.5"
    await open_settings(page, "checks", "#f-checks-commands")
    assert await page.input_value("#f-checks-commands") == "pytest -q\nruff check"
    saved = yaml.safe_load((desktop.alpha / CONFIG_PATH).read_text(encoding="utf-8"))
    assert saved["messenger"]["discord"]["guild_id"] == 123456789012345678
    assert saved["models"]["providers"]["deepseek"]["base_url"] == "https://api.deepseek.com"

    # an invalid value: nothing is written; saved from another entry, the page opens the entry of the rejected
    # field, shows the error at the field and counts it in the menu
    before = (desktop.alpha / CONFIG_PATH).read_text(encoding="utf-8")
    await open_settings(page, "messenger", "#f-messenger-discord-guild_id")
    await page.fill("#f-messenger-discord-guild_id", "1.5")
    await open_settings(page, "workflow", "#f-workflow-budget_usd")
    await page.click("#settings-save")
    await page.wait_for_selector(".ferr")
    assert await page.evaluate("location.hash") == "#/settings/messenger"
    assert "integer" in (await page.locator(".ferr").first.inner_text())
    assert "오류 1" in await page.inner_text(".side a[href='#/settings/messenger']")
    assert (desktop.alpha / CONFIG_PATH).read_text(encoding="utf-8") == before
    await page.click("#settings-reset")
    assert "오류" not in await page.inner_text(".side")

    # a secret: saved to the store, shown as set with a hint, never echoed into the page
    await open_settings(page, "secrets", ".secret-row")
    assert "DEEPSEEK_API_KEY" in await page.locator(".secret-row td:first-child").all_inner_texts()
    await page.fill("#sec-DEEPSEEK_API_KEY", "sk-deepseek-0123456789abcdef")
    await page.click("[data-secret-save='DEEPSEEK_API_KEY']")
    await page.wait_for_selector(".msg.ok:has-text('DEEPSEEK_API_KEY saved')")
    row = page.locator(".secret-row:has(code:text-is('DEEPSEEK_API_KEY'))")
    assert re.search(r"저장됨 …cdef", await row.locator(".chip.ok").inner_text())
    assert await row.locator("input").input_value() == ""
    assert "sk-deepseek-0123456789abcdef" not in await page.content()
    assert desktop.ctl.secrets.load() == {"DEEPSEEK_API_KEY": "sk-deepseek-0123456789abcdef"}

    # runtime: start in observe mode, the run page appears, stop returns to the setup panel
    await page.click("a[href='#/overview']")
    await page.wait_for_selector("#rt-start")
    await page.select_option("#rt-mode", "observe")
    await page.click("#rt-start")
    await page.wait_for_selector("text=관찰 전용", timeout=15000)
    await page.wait_for_selector("#start-form", timeout=15000)
    assert "alpha" in await page.inner_text("#hdr-project")
    await page.click("#rt-stop")
    await page.wait_for_selector("#rt-start")
    assert await page.locator("#start-form").count() == 0


async def test_runtime_screens_are_in_the_menu_only_while_a_runtime_is_running(page, desktop):
    """Without a runtime the run, org and model screens have nothing to show: their menu entries are hidden and
    their addresses lead to the overview."""
    await page.goto(desktop.url + "#/models")
    await page.wait_for_selector("#app-project-path")  # the overview's panel instead of an empty model screen
    await page.wait_for_function("location.hash === '#/overview'")
    assert await page.locator("#nav a").all_inner_texts() == ["개요", "설정"]
    await open_project(page, desktop.alpha)
    assert await page.locator("#nav a").all_inner_texts() == ["개요", "설정"]

    await page.select_option("#rt-mode", "observe")
    await page.click("#rt-start")
    await page.wait_for_selector("#start-form", timeout=15000)
    assert await page.locator("#nav a").all_inner_texts() == ["개요", "실행", "조직", "모델", "설정"]
    await page.click("a[href='#/org']")
    await page.wait_for_selector(".tree")

    await desktop.ctl.stop_runtime()  # stopped while the org screen is open: the next poll shows the overview
    await page.wait_for_selector("#rt-start", timeout=15000)
    assert await page.evaluate("location.hash") == "#/overview"
    assert await page.locator("#nav a").all_inner_texts() == ["개요", "설정"]


async def test_unsaved_settings_edits_do_not_carry_over_to_another_project(page, desktop):
    """Edits made for project A must neither show in project B's form nor be written to B's file
    (regression: the provider table used to be replaced wholesale, deleting B's own providers)."""
    await page.goto(desktop.url)
    await page.wait_for_selector("#app-project-path")
    await open_project(page, desktop.alpha)
    await page.click("a[href='#/settings']")
    await page.wait_for_selector("#settings-save")
    await open_settings(page, "workflow", "#f-workflow-max_rejects")
    assert await page.input_value("#f-workflow-max_rejects") == "2"
    await page.fill("#f-workflow-max_rejects", "9")
    await open_settings(page, "models", "#prov-new-name")
    await page.fill("#prov-new-name", "alphallm")
    await page.click("#prov-add")
    await page.wait_for_selector("#prov-alphallm-base_url")
    assert "2건 변경" in await page.inner_text("#settings-save")

    await open_project(page, desktop.bravo)
    await page.click("a[href='#/settings']")
    await page.wait_for_selector("#settings-save")
    await page.wait_for_function("document.body.innerText.includes('bravo/.adw/config.yaml')")
    await open_settings(page, "models", "table.prov")
    providers = await page.locator("table.prov tbody tr td:first-child code").all_inner_texts()
    assert "bravo_llm" in providers and "alphallm" not in providers
    assert await page.locator("#settings-save").is_disabled()
    await open_settings(page, "workflow", "#f-workflow-max_rejects")
    assert await page.input_value("#f-workflow-max_rejects") == "2"

    await page.fill("#f-workflow-budget_usd", "7")
    await page.click("#settings-save")
    await page.wait_for_selector(".msg.ok:has-text('saved')")
    bravo = yaml.safe_load((desktop.bravo / CONFIG_PATH).read_text(encoding="utf-8"))
    assert bravo["workflow"]["budget_usd"] == 7 and bravo["workflow"].get("max_rejects", 2) == 2
    assert "bravo_llm" in bravo["models"]["providers"] and "alphallm" not in bravo["models"]["providers"]
    alpha = (desktop.alpha / CONFIG_PATH).read_text(encoding="utf-8")
    assert "alphallm" not in alpha and not re.search(r"max_rejects:\s*9\b", alpha)


async def test_page_survives_a_malformed_hash_and_reserved_provider_names(page, desktop):
    """`#/runs/100%` used to stop the first render with 'URI malformed'; a provider called `constructor`
    used to be reported as existing (an inherited Object property)."""
    await page.goto(desktop.url + "#/runs/100%")
    await page.wait_for_selector("#app-project-path")
    await open_project(page, desktop.alpha)
    await page.click("a[href='#/settings']")
    await page.wait_for_selector("#settings-save")
    await open_settings(page, "models", "#prov-new-name")
    await page.fill("#prov-new-name", "constructor")
    await page.click("#prov-add")
    await page.wait_for_selector("#prov-constructor-base_url")
    assert "이미 있습니다" not in await page.inner_text("body")


async def test_model_screen_checks_the_assignment_and_adds_listed_models_to_the_catalog(page, desktop):
    """The two buttons of the model screen: the check shows why the organization cannot be staffed or what it
    assigned, and the sync asks before it rewrites the operator's catalog file."""
    await page.goto(desktop.url)
    await page.wait_for_selector("#app-project-path")
    await open_project(page, desktop.alpha)
    await page.select_option("#rt-mode", "observe")
    await page.click("#rt-start")
    await page.wait_for_selector("#start-form", timeout=15000)
    await page.click("a[href='#/models']")
    await page.wait_for_selector("#models-check")
    await page.click("#models-check")
    await page.wait_for_selector("#models-check-result.err:has-text('배정 불가')")  # no API key: no provider

    async def listed() -> list[str]:
        return ["claude-opus-5-5", "new-<b>model</b>"]  # the first one is in the packaged catalog

    runtime = desktop.server.rt
    runtime.router.available = {"anthropic"}
    runtime.executor.providers = {"anthropic": SimpleNamespace(list_models=listed)}
    await page.click("#models-check")
    await page.wait_for_selector("#models-check-result.ok:has-text('계층 위반 없음')")
    assert "div:engineering -> claude-opus-5-5" in await page.inner_text("main")

    catalog = desktop.alpha / MODELS_PATH
    await page.click("#models-sync")  # Playwright dismisses the confirmation: nothing is requested or written
    assert await page.locator("#models-sync-result").count() == 0 and not catalog.exists()
    page.once("dialog", lambda dialog: asyncio.ensure_future(dialog.accept()))
    await page.click("#models-sync")
    await page.wait_for_selector("#models-sync-result:has-text('모델 1개를 추가했습니다')")
    assert "new-<b>model</b> (anthropic)" in await page.inner_text("main")  # shown as text, not as markup
    assert yaml.safe_load(catalog.read_text(encoding="utf-8")) == {
        "models": [{"id": "new-<b>model</b>", "provider": "anthropic", "performance_score": None}]}
    assert await page.locator("#models-check-result").count() == 1  # the check's answer stays beside the sync's

    await page.click("a[href='#/org']")  # the answers describe this visit of the screen: they go with it
    await page.wait_for_selector(".tree")
    await page.click("a[href='#/models']")
    await page.wait_for_selector("#models-check")
    assert await page.locator("#models-check-result").count() == 0
    assert await page.locator("#models-sync-result").count() == 0

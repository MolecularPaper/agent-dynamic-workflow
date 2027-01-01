"""The desktop app's pages: project selection, the settings form, secrets and runtime control."""

from __future__ import annotations

import re
from types import SimpleNamespace

import yaml

from src.config import CONFIG_PATH, MODELS_PATH
from tests.browser.conftest import open_project, tooltip_faults_on


async def open_settings(page, group: str, selector: str) -> None:
    """Open one entry of the settings menu and wait for an element of its form."""
    await page.click(f".side a[href='#/settings/{group}']")
    await page.wait_for_selector(selector)


async def test_project_setup_settings_secrets_and_runtime_flow(page, desktop):
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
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

    # settings, the screen an open project without a runtime lands on: edit fields of several types, add a
    # provider, save, reload shows the saved values (the form shows one menu entry at a time; edits made under one
    # entry are kept while another is open)
    await page.wait_for_selector("#settings-save")
    assert await page.evaluate("location.hash") == "#/settings"
    await open_settings(page, "messenger", "#f-messenger-discord-guild_id")
    await page.fill("#f-messenger-discord-guild_id", "123456789012345678")  # > 2^53: must survive as a string
    await open_settings(page, "workflow", "#f-workflow-budget_usd")
    await page.fill("#f-workflow-budget_usd", "42.5")
    await open_settings(page, "tools", "#f-tools-allowed_commands")
    await page.fill("#f-tools-allowed_commands", "pytest -q\nruff check")
    await open_settings(page, "models", "#f-models-strategy")
    await page.select_option("#f-models-strategy", "quality_first")
    await page.fill("#prov-new-name", "deepseek")
    await page.select_option("#prov-new-kind", "openai_compat")
    await page.click("#prov-add")
    await page.wait_for_selector("#prov-deepseek-base_url")
    await page.fill("#prov-deepseek-base_url", "https://api.deepseek.com")
    # a provider that runs a logged-in CLI is added without an API key variable; the others get one named after them
    await page.fill("#prov-new-name", "codex")
    await page.select_option("#prov-new-kind", "codex")
    await page.click("#prov-add")
    await page.wait_for_selector("#prov-codex-cli_path")
    assert await page.input_value("#prov-codex-api_key_env") == ""
    assert await page.input_value("#prov-deepseek-api_key_env") == "DEEPSEEK_API_KEY"
    assert await page.inner_text("#settings-save .n") == "5"
    await page.click("#settings-save")
    await page.wait_for_selector(".msg.ok:has-text('저장이 완료되었습니다')")
    await page.wait_for_function("document.querySelector('#f-models-strategy').value === 'quality_first'")
    await open_settings(page, "messenger", "#f-messenger-discord-guild_id")
    assert await page.input_value("#f-messenger-discord-guild_id") == "123456789012345678"
    await open_settings(page, "workflow", "#f-workflow-budget_usd")
    assert await page.input_value("#f-workflow-budget_usd") == "42.5"
    await open_settings(page, "tools", "#f-tools-allowed_commands")
    assert await page.input_value("#f-tools-allowed_commands") == "pytest -q\nruff check"
    saved = yaml.safe_load((desktop.alpha / CONFIG_PATH).read_text(encoding="utf-8"))
    assert saved["messenger"]["discord"]["guild_id"] == 123456789012345678
    assert saved["models"]["providers"]["deepseek"]["base_url"] == "https://api.deepseek.com"
    assert saved["models"]["providers"]["codex"]["kind"] == "codex"
    assert saved["models"]["providers"]["codex"].get("api_key_env") is None

    # an invalid value: nothing is written; saved from another entry, the page opens the entry of the rejected
    # field, shows the error at the field and counts it in the menu
    before = (desktop.alpha / CONFIG_PATH).read_text(encoding="utf-8")
    await open_settings(page, "messenger", "#f-messenger-discord-guild_id")
    await page.fill("#f-messenger-discord-guild_id", "1.5")
    await open_settings(page, "workflow", "#f-workflow-budget_usd")
    await page.click("#settings-save")
    await page.wait_for_selector(".ferr")
    assert await page.evaluate("location.hash") == "#/settings/messenger"
    assert "정수를 입력하세요." in (await page.locator(".ferr").first.inner_text())
    assert "오류 1" in await page.inner_text(".side a[href='#/settings/messenger']")
    assert (desktop.alpha / CONFIG_PATH).read_text(encoding="utf-8") == before
    await page.click("#settings-reset")
    assert "오류" not in await page.inner_text(".side")

    # a secret: saved to the store, shown as set with a hint, never echoed into the page
    await open_settings(page, "secrets", ".secret-row")
    assert "DEEPSEEK_API_KEY" in await page.locator(".secret-row td:first-child").all_inner_texts()
    await page.fill("#sec-DEEPSEEK_API_KEY", "sk-deepseek-0123456789abcdef")
    await page.click("[data-secret-save='DEEPSEEK_API_KEY']")
    await page.wait_for_selector(".msg.ok:has-text('DEEPSEEK_API_KEY 항목이 저장되었습니다')")
    row = page.locator(".secret-row:has(code:text-is('DEEPSEEK_API_KEY'))")
    assert re.search(r"저장됨 …cdef", await row.locator(".chip.normal").inner_text())
    assert await row.locator("input").input_value() == ""
    assert "sk-deepseek-0123456789abcdef" not in await page.content()
    assert desktop.ctl.secrets.load() == {"DEEPSEEK_API_KEY": "sk-deepseek-0123456789abcdef"}

    # runtime: started in observe mode from the top bar, the run screen opens once it runs; a stop returns to the
    # settings
    await page.select_option("#rt-mode", "observe")
    await page.click("#rt-start")
    await page.wait_for_selector("#rt-state:has-text('관찰 전용')", timeout=15000)
    await page.wait_for_function("location.hash === '#/runs'", timeout=15000)
    await page.wait_for_selector("#runs-new")
    assert await page.inner_text("#hdr-project") == "alpha"
    await page.click("#rt-stop")
    await page.wait_for_selector("#rt-start", timeout=15000)
    await page.wait_for_function("location.hash === '#/settings'")
    assert await page.locator("#runs-new").count() == 0


async def test_the_menu_appears_with_a_project_and_runtime_screens_while_a_runtime_runs(page, desktop):
    """Before a project is open the page is the project picker alone: no top bar, no menu and no error of the
    settings endpoints (which answer 409 without a project). With a project the menu holds the settings; the run,
    org and model screens have nothing to show without a runtime, so they join the menu only while one runs and
    their addresses (and the removed overview's) lead to the screen the state calls for."""
    await page.goto(desktop.url + "#/models")
    await page.wait_for_selector("#open-form")
    assert await page.inner_html("#top") == "" and await page.locator("#nav").count() == 0
    assert "열려 있는 프로젝트가 없습니다" not in await page.inner_text("body")
    await open_project(page, desktop.alpha)
    await page.wait_for_function("location.hash === '#/settings'")
    assert await page.locator("#nav a").all_inner_texts() == ["설정", "업데이트"]

    await page.select_option("#rt-mode", "observe")
    await page.click("#rt-start")
    await page.wait_for_function("location.hash === '#/runs'", timeout=15000)
    assert await page.locator("#nav a").all_inner_texts() == ["실행", "조직", "모델", "설정", "업데이트"]
    await page.evaluate("() => { location.hash = '#/overview'; }")
    await page.wait_for_function("location.hash === '#/runs'")
    await page.click("a[href='#/org']")
    await page.wait_for_selector(".org .division")

    await desktop.ctl.stop_runtime()  # stopped while the org screen is open: the next poll shows the settings
    await page.wait_for_selector("#rt-start", timeout=15000)
    await page.wait_for_function("location.hash === '#/settings'")
    assert await page.locator("#nav a").all_inner_texts() == ["설정", "업데이트"]


async def test_settings_menu_shows_one_entry_and_the_search_every_matching_field(page, desktop):
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.alpha)
    await page.wait_for_selector("#settings-save")
    entries = await page.locator(".side a").evaluate_all("(els) => els.map((el) => el.getAttribute('href').split('/').pop())")
    assert entries[0] == "general" and entries[-2:] == ["secrets", "language"]
    assert {"messenger", "models", "workflow", "git", "tools", "rules", "logging"} <= set(entries)
    # The form is loaded once: another entry is drawn from it without a request. A response that redraws the
    # form a moment later would discard what the operator has started to type (the name of a new provider).
    await page.click("#rt-state")  # the refresh switch is in the runtime panel
    await page.uncheck("#auto")  # no periodic refresh while the requests are counted
    await page.keyboard.press("Escape")
    await page.wait_for_load_state("networkidle")  # the panel's own load has finished
    reloads: list[str] = []
    page.on("request", lambda request: reloads.append(request.url) if request.url.endswith("/api/settings") else None)

    # without an entry in the address the first one is open; only the open entry's fields are in the page
    assert await page.locator("#f-project").count() == 1 and await page.locator("#f-workflow-budget_usd").count() == 0
    await open_settings(page, "workflow", "#f-workflow-budget_usd")
    assert await page.locator("#f-project").count() == 0
    assert "active" in (await page.get_attribute(".side a[href='#/settings/workflow']", "class") or "")

    # a search text: the matching fields of every entry, their number beside the entry, the caret stays in the box
    await page.type("#settings-search", "PUSH")
    await page.wait_for_selector("#f-git-push")
    assert await page.locator("#f-messenger-file-mirror-push_branches").count() == 1
    assert await page.locator("#f-workflow-budget_usd").count() == 0
    assert (await page.inner_text(".side a[href='#/settings/git']")).split() == ["Git", "1"]
    assert "dim" in (await page.get_attribute(".side a[href='#/settings/workflow']", "class") or "")
    assert await page.evaluate("document.activeElement.id") == "settings-search"
    await page.fill("#settings-search", "discord_bot")  # the name of a secret's variable
    await page.wait_for_selector(".secret-row")
    assert await page.locator(".secret-row td:first-child").all_inner_texts() == ["DISCORD_BOT_TOKEN"]
    assert await page.locator(".fields").count() == 0
    await page.fill("#settings-search", "no such setting")
    await page.wait_for_selector("text=일치하는 설정이 없습니다.")

    # an edit made among the search results is kept; a menu entry leaves the search
    await page.fill("#settings-search", "budget_usd")
    await page.wait_for_selector("#f-workflow-budget_usd")
    await page.fill("#f-workflow-budget_usd", "33")
    await page.click(".side a[href='#/settings/git']")
    await page.wait_for_selector("#f-git-remote")
    assert await page.input_value("#settings-search") == ""
    assert await page.inner_text("#settings-save .n") == "1"
    await open_settings(page, "workflow", "#f-workflow-budget_usd")
    assert await page.input_value("#f-workflow-budget_usd") == "33"

    # the smallest window of the desktop program: the provider table scrolls inside its panel, not the page
    await page.set_viewport_size({"width": 900, "height": 600})
    await open_settings(page, "models", "table.prov")
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert reloads == []


async def test_explanations_are_hover_tooltips_not_text_in_the_page(page, desktop):
    """An element that needs an explanation shows it in the tooltip box while the pointer is on it, also after the
    automatic refresh has redrawn the page; the page body carries no explanatory text."""
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.alpha)
    assert await page.locator("#rt-mode option").all_inner_texts() == ["에이전트 실행", "관찰 전용"]
    assert await page.is_hidden("#tipbox")
    await page.hover("label.mode")
    await page.wait_for_selector("#tipbox:not([hidden])")
    assert await page.inner_text("#tipbox") == ("런타임의 실행 방식을 선택합니다.\n"
                                                "- 에이전트 실행: 에이전트가 작업을 처리\n- 관찰 전용: 진행 상황만 표시")

    await open_settings(page, "workflow", "#f-workflow-budget_usd")
    assert await page.locator(".fields label small").count() == 0
    budget = "label[for='f-workflow-budget_usd'] .tip"
    assert await page.get_attribute(budget, "data-tip") == "작업 한 건에 사용할 수 있는 금액입니다."
    await page.hover(budget)
    await page.wait_for_function("document.querySelector('#tipbox').textContent.startsWith('작업 한 건에 사용할 수 있는 금액')")
    await page.evaluate("""() => { window.redrawn = 0;
        new MutationObserver(() => { window.redrawn += 1; }).observe(document.querySelector('#main'), { childList: true }); }""")
    await page.wait_for_function("window.redrawn > 0", timeout=15000)  # the 5-second refresh replaced the label
    assert await page.is_visible("#tipbox") and "사용할 수 있는 금액입니다." in await page.inner_text("#tipbox")
    # every item is explained, and so is the section; the tooltip of a section does not show its configuration path
    assert await page.locator(".fields label").count() == await page.locator(".fields label .tip").count()
    section = await page.get_attribute(".panel h2 .tip", "data-tip")
    assert section == "작업을 진행하는 방식과 한도를 정합니다."


async def test_every_tooltip_is_one_sentence_in_the_polite_form(page, desktop):
    """The tooltips of every settings entry and of the run, organization and model screens keep the wording rule:
    one sentence in the polite form, beside lines that only name facts (a path, an address)."""
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.bravo)
    await page.wait_for_selector("#settings-save")
    entries = await page.locator(".side .menu a").evaluate_all("(links) => links.map((a) => a.getAttribute('href'))")
    assert len(entries) > 8
    for href in entries:
        await page.click(f".side a[href='{href}']")
        await page.wait_for_selector(f".side a.active[href='{href}']")
        assert await page.locator(".pane .tip").count() > 0 and await tooltip_faults_on(page) == {}

    await page.select_option("#rt-mode", "observe")
    await page.click("#rt-start")
    await page.wait_for_function("location.hash === '#/runs'", timeout=15000)
    await page.wait_for_selector("#runs-new")
    assert await page.locator("#main [data-tip]").count() > 0 and await tooltip_faults_on(page) == {}
    for href, selector in (("#/org", ".org .agent"), ("#/models", "#models-check")):
        await page.click(f"a[href='{href}']")
        await page.wait_for_selector(selector)
        assert await tooltip_faults_on(page) == {}


async def _shown_texts(page) -> list[str]:
    """Every text of the screen: what is drawn, the tooltips and the hints of empty inputs."""
    return await page.evaluate("""() => [document.body.innerText, document.title,
        ...[...document.querySelectorAll('[data-tip]')].map((el) => el.dataset.tip),
        ...[...document.querySelectorAll('[placeholder]')].map((el) => el.placeholder)]""")


async def test_the_language_chosen_in_the_settings_applies_at_once_and_is_kept(page, desktop):
    """The language is a choice for the program, not for a project: it changes every text on the screen without
    a reload or a save, and the next page load and the next project show the same language."""
    hangul = re.compile("[가-힣]")
    state = desktop.ctl.state_path
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.bravo)
    await open_settings(page, "language", "#app-language")
    assert await page.locator("#app-language option").all_inner_texts() == ["한국어", "English"]
    assert await page.input_value("#app-language") == "ko"
    assert await page.title() == "ADW 관리자 대시보드" and await page.evaluate("document.documentElement.lang") == "ko"
    assert await page.get_attribute("label[for='app-language'] .tip", "data-tip") == (
        "화면에 표시할 언어를 선택합니다.\n선택한 언어가 모든 프로젝트에 바로 적용됩니다.")
    assert await page.locator("#settings-save").is_disabled()  # nothing to save: the choice is not of the project

    await page.select_option("#app-language", "en")
    await page.wait_for_selector(".msg.ok:has-text('Language: changed to English')")
    assert await page.locator("#nav a").all_inner_texts() == ["Settings", "Update"]
    assert await page.inner_text(".side a.active") == "Language" and await page.inner_text("#rt-start") == "Start"
    assert await page.title() == "ADW Admin Dashboard" and await page.evaluate("document.documentElement.lang") == "en"
    assert await page.input_value("#app-language") == "en" and '"language": "en"' in state.read_text(encoding="utf-8")
    # the texts the server words (the settings form) and the ones the page words, on every entry of the menu
    entries = await page.locator(".side .menu a").evaluate_all("(links) => links.map((a) => a.getAttribute('href'))")
    for href in entries:
        await page.click(f".side a[href='{href}']")
        await page.wait_for_selector(f".side a.active[href='{href}']")
        korean = [text for text in await _shown_texts(page) if hangul.search(text.replace("한국어", ""))]
        assert korean == [], href
    await open_settings(page, "general", "#f-project")
    assert await page.inner_text("label[for='f-project']") == "Project name"

    await page.reload()  # a new page load asks the program for its language
    await page.wait_for_selector("#settings-save")
    assert await page.locator("#nav a").all_inner_texts() == ["Settings", "Update"]
    await open_project(page, desktop.alpha)  # and another project does not change it
    await page.wait_for_selector(".msg.ok:has-text('was newly created.')")
    assert await page.inner_text("#settings-save") == "Save"

    await open_settings(page, "language", "#app-language")
    await page.select_option("#app-language", "ko")
    await page.wait_for_selector(".msg.ok:has-text('언어: 화면 언어가 한국어로 변경되었습니다.')")
    assert await page.locator("#nav a").all_inner_texts() == ["설정", "업데이트"] and '"language": "ko"' in state.read_text(encoding="utf-8")


async def test_unsaved_settings_edits_do_not_carry_over_to_another_project(page, desktop):
    """Edits made for project A must neither show in project B's form nor be written to B's file
    (regression: the provider table used to be replaced wholesale, deleting B's own providers)."""
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.alpha)
    await page.wait_for_selector("#settings-save")
    await open_settings(page, "workflow", "#f-workflow-max_rejects")
    assert await page.input_value("#f-workflow-max_rejects") == "2"
    await page.fill("#f-workflow-max_rejects", "9")
    await open_settings(page, "models", "#prov-new-name")
    await page.fill("#prov-new-name", "alphallm")
    await page.click("#prov-add")
    await page.wait_for_selector("#prov-alphallm-base_url")
    assert await page.inner_text("#settings-save .n") == "2"

    await open_project(page, desktop.bravo)
    await page.wait_for_function("document.querySelector('#settings-save').dataset.tip.includes('bravo/.adw/config.yaml')")
    await open_settings(page, "models", "table.prov")
    providers = await page.locator("table.prov tbody tr td:first-child code").all_inner_texts()
    assert "bravo_llm" in providers and "alphallm" not in providers
    assert await page.locator("#settings-save").is_disabled()
    await open_settings(page, "workflow", "#f-workflow-max_rejects")
    assert await page.input_value("#f-workflow-max_rejects") == "2"

    await page.fill("#f-workflow-budget_usd", "7")
    await page.click("#settings-save")
    await page.wait_for_selector(".msg.ok:has-text('저장이 완료되었습니다')")
    bravo = yaml.safe_load((desktop.bravo / CONFIG_PATH).read_text(encoding="utf-8"))
    assert bravo["workflow"]["budget_usd"] == 7 and bravo["workflow"].get("max_rejects", 2) == 2
    assert "bravo_llm" in bravo["models"]["providers"] and "alphallm" not in bravo["models"]["providers"]
    alpha = (desktop.alpha / CONFIG_PATH).read_text(encoding="utf-8")
    assert "alphallm" not in alpha and not re.search(r"max_rejects:\s*9\b", alpha)


async def test_page_survives_a_malformed_hash_and_reserved_provider_names(page, desktop):
    """`#/runs/100%` used to stop the first render with 'URI malformed'; a provider called `constructor`
    used to be reported as existing (an inherited Object property)."""
    await page.goto(desktop.url + "#/runs/100%")
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.alpha)
    await page.wait_for_selector("#settings-save")
    await open_settings(page, "models", "#prov-new-name")
    await page.fill("#prov-new-name", "constructor")
    await page.click("#prov-add")
    await page.wait_for_selector("#prov-constructor-base_url")
    assert "이미 있습니다" not in await page.inner_text("body")


async def test_model_screen_checks_the_assignment_and_adds_listed_models_to_the_catalog(page, desktop):
    """The two buttons of the model screen: the check shows why the organization cannot be staffed or what it
    assigned, and the sync asks in a popup of the page before it rewrites the operator's catalog file."""
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.alpha)
    await page.select_option("#rt-mode", "observe")
    await page.click("#rt-start")
    await page.wait_for_function("location.hash === '#/runs'", timeout=15000)
    await page.click("a[href='#/models']")
    await page.wait_for_selector("#models-check")
    await page.click("#models-check")
    await page.wait_for_selector("#models-check-result.err:has-text('배정 불가')")  # no API key: no provider
    await page.keyboard.press("Escape")

    async def listed() -> list[str]:
        return ["claude-opus-5-5", "new-<b>model</b>"]  # the first one is in the packaged catalog

    runtime = desktop.server.rt
    runtime.router.available = {"anthropic"}
    runtime.executor.providers = {"anthropic": SimpleNamespace(list_models=listed)}
    await page.click("#models-check")
    await page.wait_for_selector("#models-check-result.ok:has-text('계층 위반 없음')")
    assert "div:engineering -> claude-opus-5-5" in await page.inner_text("#layer")
    await page.keyboard.press("Escape")

    catalog = desktop.alpha / MODELS_PATH
    await page.click("#models-sync")
    await page.click("#confirm-cancel")  # declined: nothing is requested or written
    assert await page.locator("#models-sync-result").count() == 0 and not catalog.exists()
    await page.click("#models-sync")
    await page.click("#confirm-ok")
    await page.wait_for_selector("#models-sync-result:has-text('모델 1개를 추가했습니다')")
    assert "new-<b>model</b> (anthropic)" in await page.inner_text("#layer")  # shown as text, not as markup
    assert yaml.safe_load(catalog.read_text(encoding="utf-8")) == {
        "models": [{"id": "new-<b>model</b>", "provider": "anthropic", "performance_score": None}]}

    await page.keyboard.press("Escape")
    await page.click("a[href='#/org']")  # the answers describe this visit of the screen: they go with it
    await page.wait_for_selector(".org .division")
    await page.click("a[href='#/models']")
    await page.wait_for_selector("#models-check")
    assert await page.locator("#models-check-result").count() == 0
    assert await page.locator("#models-sync-result").count() == 0


async def test_model_screen_shows_the_overall_score_and_the_scores_by_area(page, desktop):
    """The model table has a column for the overall score and one for each area; a cell of an area the model has no
    score in is empty, and every column title explains itself in a tooltip."""
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    await open_project(page, desktop.alpha)
    await page.select_option("#rt-mode", "observe")
    await page.click("#rt-start")
    await page.wait_for_function("location.hash === '#/runs'", timeout=15000)
    await page.click("a[href='#/models']")
    await page.wait_for_selector("#models-check")

    titles = page.locator("#main section.grp").first.locator("thead th")
    assert await titles.all_inner_texts() == [
        "모델", "종합", "코딩", "문서 작성", "창의성", "응답 속도", "입력 $/MTok", "출력 $/MTok", "컨텍스트"]
    await titles.nth(2).locator(".tip").hover()
    await page.wait_for_selector("#tipbox:not([hidden]):has-text('코드 작성 능력')")

    async def cells(model: str) -> list[str]:
        return await page.locator(f"#main tr:has(code:text-is('{model}')) td.num").all_inner_texts()

    catalog = desktop.server.rt.catalog
    for model in ("gemini-helium", "claude-sonnet-4-6"):  # the second one has no coding score
        info = catalog.get(model)
        areas = [format(info.scores[a], "g") if a in info.scores else ""
                 for a in ("coding", "writing", "creativity", "speed")]
        assert (await cells(model))[:5] == [format(info.performance_score, "g"), *areas]
    assert (await cells("claude-sonnet-4-6"))[1] == ""


async def test_every_corner_is_square_and_the_background_follows_the_color_scheme(page, desktop):
    """No element has rounded corners, on the picker, a settings form and a popup; the page is white in the light
    scheme and black in the dark one (the operating system's choice, prefers-color-scheme)."""
    rounded = """() => [...document.querySelectorAll('*')].filter((el) => { const c = getComputedStyle(el);
        return [c.borderTopLeftRadius, c.borderTopRightRadius, c.borderBottomLeftRadius, c.borderBottomRightRadius]
          .some((r) => r !== '0px'); }).map((el) => el.tagName + (el.id ? '#' + el.id : ''))"""
    background = "getComputedStyle(document.body).backgroundColor"
    await page.emulate_media(color_scheme="light")
    await page.goto(desktop.url)
    await page.wait_for_selector("#open-form")
    assert await page.evaluate(background) == "rgb(255, 255, 255)"
    assert await page.evaluate(rounded) == []
    await open_project(page, desktop.alpha)
    await open_settings(page, "models", "table.prov")
    await page.click("#hdr-project")
    await page.wait_for_selector("#layer .dialog")
    assert await page.evaluate(rounded) == []
    await page.emulate_media(color_scheme="dark")
    assert await page.evaluate(background) == "rgb(0, 0, 0)"

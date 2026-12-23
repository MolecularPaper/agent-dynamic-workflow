"""Headless-browser tests of the dashboard page (``src/resources/dashboard.html``).

The page's JavaScript cannot be covered by the HTTP-level tests in ``tests/unit``; these tests drive it in a
real Chromium through Playwright (``uv sync --extra browser`` and ``uv run playwright install chromium``).
Without the ``playwright`` package or a launchable browser the whole directory is skipped, so the default
``pytest`` run stays dependency-free. ``ADW_TEST_CHROMIUM=/path/to/chrome`` points the tests at an existing
Chromium when Playwright's own download is unavailable (offline machines, a bundled browser of another version).
``ADW_REQUIRE_BROWSER=1`` (the browser check in CLAUDE.md) turns both skips into failures: a run whose purpose
is to run these tests in a real Chromium must go red, not green, when it cannot.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, NoReturn

import pytest
import yaml

from src.config import CONFIG_PATH
from src.dashboard.server import DashboardServer
from src.desktop.controller import AppController
from src.messaging.memory_transport import InMemoryMessenger
from src.project import init_project
from src.secrets import SecretStore
from tests.wording import tooltip_faults


def _unavailable(reason: str) -> NoReturn:
    """Skip by default; fail where the environment promises a browser (``ADW_REQUIRE_BROWSER=1``).

    ``NoReturn`` keeps pyright's narrowing: the except blocks that call this never fall through, so
    ``async_playwright`` and the browser are known to be bound afterwards."""
    if os.environ.get("ADW_REQUIRE_BROWSER"):
        pytest.fail(f"ADW_REQUIRE_BROWSER is set but {reason}", pytrace=False)
    pytest.skip(reason)


@pytest.fixture
async def browser() -> AsyncIterator[Any]:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        _unavailable("browser tests need the 'browser' extra (uv sync --extra browser)")
    async with async_playwright() as p:
        override = os.environ.get("ADW_TEST_CHROMIUM")
        try:
            # two explicit calls instead of a **kwargs dict: a dict[str, str] spread into launch()'s typed
            # keyword parameters makes pyright report every other parameter as mistyped
            b = await (p.chromium.launch(executable_path=override) if override else p.chromium.launch())
        except Exception as exc:  # no browser downloaded for this playwright version
            _unavailable(f"no Chromium available for Playwright ({str(exc).splitlines()[0][:120]}); "
                         "run `playwright install chromium` or set ADW_TEST_CHROMIUM")
        try:
            yield b
        finally:
            await b.close()


@pytest.fixture
async def page(browser: Any) -> AsyncIterator[Any]:
    pg = await browser.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    yield pg
    await pg.close()
    assert not errors, f"uncaught page errors: {errors}"


def git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "t@example.com"],
                ["git", "config", "user.name", "tester"]):
        subprocess.run(cmd, cwd=path, check=True)
    (path / "README.md").write_text("# demo\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


class DesktopApp:
    """A desktop-mode dashboard (no runtime until the page starts one) over two repositories. ``controller``
    are further arguments of the ``AppController`` (the stand-in of a program it would run)."""

    def __init__(self, tmp_path: Path, **controller: Any):
        self.root = tmp_path
        self.alpha = git_repo(tmp_path / "alpha")
        self.bravo = git_repo(tmp_path / "bravo")
        init_project(self.bravo)
        cfg = self.bravo / CONFIG_PATH
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        data.setdefault("models", {}).setdefault("providers", {})["bravo_llm"] = {
            "kind": "openai_compat", "api_key_env": "BRAVO_API_KEY", "base_url": "http://h"}
        cfg.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        self.ctl = AppController(state_path=tmp_path / "home/desktop.json",
                                 secrets=SecretStore(tmp_path / "home/secrets.yaml"),
                                 messenger_factory=lambda cfg, mode: InMemoryMessenger(), **controller)
        self.server = DashboardServer(None, port=0, live=False, controller=self.ctl)
        self.ctl.server = self.server
        self.url = ""

    async def __aenter__(self):
        self.url = await self.server.start()
        return self

    async def __aexit__(self, *exc):
        await self.ctl.shutdown()
        await self.server.stop()


@pytest.fixture
async def desktop(tmp_path: Path, monkeypatch) -> AsyncIterator[DesktopApp]:
    # The packaged model catalog stays in use: observe mode validates the configuration (management model is a
    # Claude model) but needs no API key, so the runtime starts without any provider credentials.
    for name in ("ANTHROPIC_API_KEY", "DISCORD_BOT_TOKEN", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    async with DesktopApp(tmp_path) as app:
        yield app


async def tooltip_faults_on(page: Any) -> dict[str, list[str]]:
    """The tooltips on the page that break the wording rule, each with what it breaks. A line that only names
    facts (a path, an address, counts) is no sentence of a tooltip."""
    tips = await page.evaluate("[...document.querySelectorAll('[data-tip]')].map((el) => el.dataset.tip)")
    return {tip: faults for tip in tips if (faults := tooltip_faults(tip, facts=True))}


async def open_project(page: Any, path: Path) -> None:
    """Open a repository: from the picker that is the whole page before a project is open, or from the popup of the
    top bar's project name once one is."""
    if await page.locator("#hdr-project").count():
        await page.click("#hdr-project")
    await page.fill("#app-project-path", str(path))
    await page.click("#app-open")
    await page.wait_for_function("(p) => document.querySelector('#hdr-project')?.dataset.tip === p", arg=str(path))

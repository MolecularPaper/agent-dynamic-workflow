"""Remedies the operator picks for a diagnosed problem, carried out by the application.

The page sends the id of a remedy (``src/diagnosis.py``) and, for a problem of a run, the run and the problem's
code. What is run comes from the table here and from the configuration: no command, address or path is taken
from the request. Every remedy that changes something outside ADW (the Claude Code installation, the Discord
application, the repository) is one the operator confirmed on the page.

A remedy returns the sentence the page shows; ``RemedyFailed`` carries the sentence for a remedy that did not
work, with the reason and what the operator can do instead.
"""

from __future__ import annotations

import asyncio
import logging
import re
import webbrowser
from collections.abc import Awaitable, Callable, Iterable
from http import HTTPStatus
from typing import Any, Protocol

import httpx

from src.diagnosis import (
    CLAUDE_UPDATE,
    DISCORD_ENABLE_INTENT,
    GIT_FIRST_COMMIT,
    OPEN_CLAUDE_INSTALL,
    OPEN_DISCORD_PORTAL,
    OPEN_GIT_DOWNLOAD,
    RECHECK,
    REQUIRED,
    RESTART,
    RETRY,
)
from src.gitops.service import GitError
from src.llm.base import KIND_CLAUDE_CODE
from src.paths import bundled_claude_cli, claude_cli
from src.problems import CLAUDE_CODE_BELOW_POLICY, CLAUDE_CODE_OUTDATED
from src.tools.shell import TIMEOUT_EXIT_CODE, ProgramRunner, run_program

log = logging.getLogger(__name__)
# Pages opened in the operator's browser.
_CLAUDE_INSTALL_URL = "https://code.claude.com/docs/en/setup"
_DISCORD_PORTAL_URL = "https://discord.com/developers/applications"
_GIT_DOWNLOAD_URL = "https://git-scm.com/downloads"
_PAGES = {OPEN_CLAUDE_INSTALL: _CLAUDE_INSTALL_URL, OPEN_DISCORD_PORTAL: _DISCORD_PORTAL_URL,
          OPEN_GIT_DOWNLOAD: _GIT_DOWNLOAD_URL}
_VERSION_ARGS = ("--version",)
_UPDATE_ARGS = ("update",)
_VERSION_TIMEOUT = 20  # seconds `claude --version` gets
_UPDATE_TIMEOUT = 600  # seconds `claude update` gets (it downloads the new program)
_VERSION = re.compile(r"\d+(?:\.\d+)+")
_OUTPUT_CHARS = 600  # of a failed command's output shown on the page (its end)
_VERSION_PROBLEMS = (CLAUDE_CODE_OUTDATED, CLAUDE_CODE_BELOW_POLICY)  # what an update of Claude Code resolves
# Discord: the application of the bot (https://docs.discord.com/developers/resources/application, read
# 2026-12-21). Its ``flags`` can be edited by the bot itself for the limited intents only, which is what an
# application in fewer than 100 servers has.
_DISCORD_APPLICATION_URL = "https://discord.com/api/v10/applications/@me"
_MESSAGE_CONTENT_LIMITED = 1 << 19  # GATEWAY_MESSAGE_CONTENT_LIMITED
_DISCORD_TIMEOUT = 20.0  # seconds one request to Discord gets
_DISCORD_REASON_CHARS = 200  # of the reason Discord gave that is shown

# (method, bot token, body) -> (status, JSON answer): one request to the bot's application.
DiscordApplication = Callable[[str, str, dict[str, Any] | None], Awaitable[tuple[int, Any]]]


class RemedyFailed(ValueError):
    """A remedy did not work; the message is the sentence for the operator."""


class _App(Protocol):
    """What a remedy needs of the application (``AppController``)."""

    runtime: Any

    def serving(self) -> bool: ...
    def discord_token(self) -> str | None: ...
    async def restart_runtime(self) -> dict[str, Any]: ...
    async def check_runtime(self) -> dict[str, Any]: ...


async def _discord_application(method: str, token: str, body: dict[str, Any] | None) -> tuple[int, Any]:
    async with httpx.AsyncClient(timeout=_DISCORD_TIMEOUT) as client:
        answer = await client.request(method, _DISCORD_APPLICATION_URL, json=body,
                                      headers={"Authorization": f"Bot {token}"})
    try:
        return answer.status_code, answer.json()
    except ValueError:
        return answer.status_code, None


class Remedies:
    def __init__(self, app: _App, *, programs: ProgramRunner = run_program,
                 open_page: Callable[[str], bool] = webbrowser.open,
                 discord: DiscordApplication = _discord_application) -> None:
        self._app = app
        self._programs = programs
        self._open_page = open_page
        self._discord = discord
        self._busy = asyncio.Lock()  # one remedy at a time: two updates must not run side by side
        self._table: dict[str, Callable[[str | None, str | None], Awaitable[str]]] = {
            CLAUDE_UPDATE: self._update_claude,
            DISCORD_ENABLE_INTENT: self._enable_intent,
            GIT_FIRST_COMMIT: self._first_commit,
            RETRY: self._retry,
            RESTART: self._restart,
            RECHECK: self._recheck,
            **{action: self._page(url) for action, url in _PAGES.items()},
        }

    def known(self) -> frozenset[str]:
        """The ids of the remedies this application carries out."""
        return frozenset(self._table)

    async def apply(self, action: str, run: str | None = None, code: str | None = None) -> str:
        """Carry out the remedy ``action`` (for the problem ``code`` of ``run``, when it belongs to a run) and
        return the sentence the page shows."""
        remedy = self._table.get(action)
        if remedy is None:
            raise RemedyFailed("알 수 없는 조치입니다. 화면을 새로 연 뒤 다시 선택하세요.")
        if self._busy.locked():
            raise RemedyFailed("다른 조치를 실행하는 중입니다. 끝난 뒤 다시 선택하세요.")
        async with self._busy:
            return await remedy(run, code)

    # ------------------------------------------------------------------ the stopped messages of a run
    def _runtime(self, *, serving: bool = True) -> Any:
        """The running runtime; with ``serving``, only one whose agents run in this application."""
        if self._app.runtime is None:
            raise RemedyFailed("런타임이 실행 중일 때만 할 수 있는 조치입니다. 런타임을 시작한 뒤 다시 선택하세요.")
        if serving and not self._app.serving():
            raise RemedyFailed("런타임이 에이전트 실행 방식으로 실행 중일 때만 할 수 있는 조치입니다. 실행 방식을 "
                               "'에이전트 실행'으로 선택해 런타임을 시작한 뒤 다시 선택하세요.")
        return self._app.runtime

    async def _stopped(self, run: str | None, codes: Iterable[str | None]) -> list[tuple[str, dict[str, Any]]]:
        """``(message id, diagnosis record)`` of the dead letters of ``run`` that were stopped for one of
        ``codes``."""
        if not run:
            raise RemedyFailed("어느 run의 작업인지 알 수 없습니다. run 화면에서 다시 선택하세요.")
        wanted = set(codes)
        try:
            view = await self._runtime().loaded_view(run)
        except KeyError as exc:
            raise RemedyFailed(f"run을 찾을 수 없습니다({run}).") from exc
        failures = view.failures()
        found = []
        for stored in view.dead_letters():
            record = failures.get(stored.envelope.id, {}).get("diagnosis")
            if isinstance(record, dict) and record.get("code") in wanted:
                found.append((stored.envelope.id, record))
        return found

    async def _redeliver(self, run: str, stopped: list[tuple[str, dict[str, Any]]]) -> int:
        runtime = self._runtime()
        return sum([await runtime.redeliver(run, message_id) for message_id, _ in stopped])

    async def _retry(self, run: str | None, code: str | None) -> str:
        stopped = await self._stopped(run, [code])
        if not stopped or run is None:
            raise RemedyFailed("다시 시도할 작업이 없습니다. 화면을 새로 열어 상태를 확인하세요.")
        return f"멈춘 작업 {await self._redeliver(run, stopped)}건을 다시 시도합니다."

    # ------------------------------------------------------------------ Claude Code
    def _claude(self) -> str:
        """The ``claude`` program the provider runs, when ``claude update`` is what updates it."""
        providers = [p for p in self._runtime().cfg.models.providers.values() if p.enabled and p.kind == KIND_CLAUDE_CODE]
        if not providers:
            raise RemedyFailed("Claude Code를 사용하는 프로바이더가 설정에 없습니다. 설정의 모델 화면을 확인하세요.")
        configured = providers[0].cli_path
        if configured is None and bundled_claude_cli() is not None:
            raise RemedyFailed("ADW가 claude-agent-sdk 패키지에 포함된 Claude Code를 사용하고 있어 claude update로 "
                               "업데이트할 수 없습니다. claude-agent-sdk 패키지를 업데이트한 뒤 프로그램을 다시 시작하세요.")
        cli = claude_cli(configured)
        if cli is None:
            raise RemedyFailed("이 PC에서 claude 프로그램을 찾을 수 없습니다. Claude Code를 설치한 뒤 다시 선택하세요.")
        return cli

    async def _run(self, argv: list[str], timeout: int) -> tuple[int, str]:
        try:
            return await self._programs(argv, timeout)
        except OSError as exc:
            raise RemedyFailed(f"프로그램을 실행하지 못했습니다({argv[0]}). 프로그램의 위치와 실행 권한을 확인하세요.") from exc

    async def _claude_version(self, cli: str) -> str | None:
        code, output = await self._run([cli, *_VERSION_ARGS], _VERSION_TIMEOUT)
        found = _VERSION.search(output) if code == 0 else None
        return found.group(0) if found else None

    async def _update_claude(self, run: str | None, code: str | None) -> str:
        stopped = await self._stopped(run, _VERSION_PROBLEMS) if run else []
        cli = self._claude()
        before = await self._claude_version(cli)
        exit_code, output = await self._run([cli, *_UPDATE_ARGS], _UPDATE_TIMEOUT)
        if exit_code == TIMEOUT_EXIT_CODE:
            raise RemedyFailed(f"Claude Code 업데이트가 {_UPDATE_TIMEOUT // 60}분 안에 끝나지 않아 중단했습니다. 네트워크 "
                               "연결을 확인한 뒤 다시 선택하거나, 명령 프롬프트에서 claude update를 직접 실행하세요.")
        if exit_code != 0:
            raise RemedyFailed(f"Claude Code 업데이트에 실패했습니다(종료 코드 {exit_code}). 명령 프롬프트에서 claude "
                               f"update를 직접 실행해 확인하세요. 명령의 출력: {output.strip()[-_OUTPUT_CHARS:] or '없음'}")
        after = await self._claude_version(cli)
        required = max((_numbers(str(record.get("values", {}).get(REQUIRED, ""))) for _, record in stopped), default=())
        if after is not None and required and _numbers(after) < required:
            raise RemedyFailed(
                f"Claude Code를 업데이트했지만 버전({after})이 필요한 버전({'.'.join(map(str, required))})보다 낮습니다. "
                "릴리스 채널이 stable이면 최신 버전을 받지 못합니다. Claude Code 설정의 autoUpdatesChannel을 latest로 "
                "변경한 뒤 다시 선택하세요.")
        done = (f"Claude Code가 이미 최신 버전({after})입니다." if before and before == after
                else f"Claude Code를 업데이트했습니다({before} → {after})." if before and after
                else "Claude Code를 업데이트했습니다.")
        if stopped and run is not None:
            await self._redeliver(run, stopped)
            return f"{done} 멈춘 작업을 다시 시도합니다."
        return done

    # ------------------------------------------------------------------ Discord
    async def _enable_intent(self, run: str | None, code: str | None) -> str:
        token = self._app.discord_token()
        if not token:
            raise RemedyFailed("Discord 봇 토큰이 없습니다. 설정의 'API 키·토큰'에서 봇 토큰을 저장하세요.")
        try:
            status, application = await self._discord("GET", token, None)
            if status == HTTPStatus.OK and isinstance(application, dict):
                flags = int(application.get("flags") or 0) | _MESSAGE_CONTENT_LIMITED
                status, application = await self._discord("PATCH", token, {"flags": flags})
        except httpx.HTTPError as exc:
            raise RemedyFailed("Discord에 연결하지 못했습니다. 네트워크 연결을 확인한 뒤 다시 선택하세요.") from exc
        if status != HTTPStatus.OK:
            said = application.get("message") if isinstance(application, dict) else None
            reason = f" Discord의 응답: {str(said)[:_DISCORD_REASON_CHARS]}" if said else ""
            raise RemedyFailed(f"Discord가 요청을 거부했습니다(HTTP {status}).{reason} 'Discord 개발자 포털 열기'를 선택해 "
                               "Bot 메뉴의 Message Content Intent를 직접 켜세요.")
        await self._app.restart_runtime()
        return "Discord 봇의 Message Content Intent를 켰습니다. 런타임을 다시 시작합니다."

    # ------------------------------------------------------------------ the repository, the runtime, pages
    async def _first_commit(self, run: str | None, code: str | None) -> str:
        try:
            await self._runtime(serving=False).git.create_first_commit()  # a run can be started while observing
        except GitError as exc:
            raise RemedyFailed(f"첫 커밋을 만들지 못했습니다. git의 응답: {exc.said[:_OUTPUT_CHARS]}") from exc
        return "빈 커밋을 만들었습니다. 이제 run을 시작할 수 있습니다."

    async def _restart(self, run: str | None, code: str | None) -> str:
        await self._app.restart_runtime()
        return "런타임을 다시 시작합니다."

    async def _recheck(self, run: str | None, code: str | None) -> str:
        status = await self._app.check_runtime()
        return "문제가 아직 남아 있습니다." if status["runtime"]["problems"] else "문제가 해결되었습니다."

    def _page(self, url: str) -> Callable[[str | None, str | None], Awaitable[str]]:
        async def open_page(run: str | None, code: str | None) -> str:
            if not self._open_page(url):
                raise RemedyFailed(f"브라우저를 열지 못했습니다. 브라우저에서 이 주소를 직접 여세요: {url}")
            return "기본 브라우저에서 페이지를 열었습니다."

        return open_page


def _numbers(version: str) -> tuple[int, ...]:
    """``2.1.290`` as ``(2, 1, 290)``; ``()`` for text that is no version."""
    return tuple(int(part) for part in version.split(".")) if _VERSION.fullmatch(version) else ()

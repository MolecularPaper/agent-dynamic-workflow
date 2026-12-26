"""Remedies the operator picks for a diagnosed problem. Nothing outside the test is touched: the ``claude``
program, the Discord API and the browser are doubles, and the repository is a temporary one."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

import src.desktop.remedies as remedies_module
from src import problems
from src.agents.executor import AgentError
from src.config import AdwConfig, ProviderConfig
from src.desktop.remedies import Remedies, RemedyFailed
from src.diagnosis import (
    AT_CHECK,
    AT_NEW_RUN,
    AT_RUN,
    AT_START,
    CLAUDE_UPDATE,
    DISCORD_ENABLE_INTENT,
    GIT_FIRST_COMMIT,
    OPEN_CLAUDE_INSTALL,
    OPEN_DISCORD_PORTAL,
    OPEN_GIT_DOWNLOAD,
    RECHECK,
    RESTART,
    RETRY,
    Diagnosis,
)
from src.domain.envelope import MsgType
from src.domain.work import RunView
from src.gitops.service import GitService
from src.llm.base import LLMError, TransientLLMError
from tests.conftest import build_runtime, sh
from tests.unit.test_failure_policy import Failing, caused

_OUTDATED = ("claude code error: API Error: 400 Claude Code 2.1.251 does not support this model; version 2.1.290 or "
             "newer is required. Run 'claude update', then try again.")
_LOGIN = "claude code error: Not logged in · Please run /login"
_CLI = "/opt/claude"


class _App:
    """Stands for the application (``AppController``): what a remedy asks of it."""

    def __init__(self, runtime=None, *, serve: bool = True, token: str | None = "saved-token") -> None:
        self.runtime, self.serve, self.token = runtime, serve, token
        self.restarts = 0
        self.problems: list[dict] = []

    def serving(self) -> bool:
        return self.runtime is not None and self.serve

    def discord_token(self) -> str | None:
        return self.token

    async def restart_runtime(self) -> dict:
        self.restarts += 1
        return {}

    async def check_runtime(self) -> dict:
        return {"runtime": {"problems": self.problems}}


class _Claude:
    """Stands for the ``claude`` program: ``--version`` answers the versions in turn, ``update`` one result."""

    def __init__(self, versions: list[str], update: tuple[int, str] = (0, "Successfully updated")) -> None:
        self.versions, self.update = list(versions), update
        self.calls: list[list[str]] = []

    async def __call__(self, argv: list[str], timeout: int) -> tuple[int, str]:
        self.calls.append(argv)
        if argv[1:] == ["--version"]:
            return 0, f"{self.versions.pop(0)} (Claude Code)\n"
        return self.update


def _outdated() -> Exception:
    return caused(AgentError(f"director failed: {_OUTDATED}"), LLMError(_OUTDATED))


async def _stopped_run(repo, *outcomes):
    """A serving runtime whose Director runs through Claude Code at ``_CLI`` and fails with ``outcomes``."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    rt.cfg.models.providers["anthropic"] = ProviderConfig(kind="claude_code", cli_path=_CLI)
    director = rt.handlers["director"] = Failing(*outcomes)
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    await rt.idle()
    return rt, messenger, director


async def _dead(messenger) -> list[str]:
    return [m.envelope.id for m in RunView(await messenger.history("r1")).dead_letters()]


# ---------------------------------------------------------------------------- Claude Code update
async def test_the_update_runs_claude_update_and_then_retries_the_stopped_work(repo):
    rt, messenger, director = await _stopped_run(repo, _outdated())
    assert director.calls == 1 and len(await _dead(messenger)) == 1
    claude = _Claude(["2.1.251", "2.1.330"])
    said = await Remedies(_App(rt), programs=claude).apply(CLAUDE_UPDATE, "r1", problems.CLAUDE_CODE_OUTDATED)
    await rt.idle()
    assert said == "Claude Code를 업데이트했습니다(2.1.251 → 2.1.330). 멈춘 작업을 다시 시도합니다."
    assert claude.calls == [[_CLI, "--version"], [_CLI, "update"], [_CLI, "--version"]]
    assert director.calls == 2 and await _dead(messenger) == []
    await rt.stop()


async def test_an_update_that_does_not_reach_the_required_version_does_not_retry(repo):
    """On the stable release channel ``claude update`` stops at the newest stable release, which can be older
    than the version the model needs: retrying would only fail again."""
    rt, messenger, director = await _stopped_run(repo, _outdated())
    claude = _Claude(["2.1.251", "2.1.280"])
    with pytest.raises(RemedyFailed, match=r"버전\(2\.1\.280\)이 필요한 버전\(2\.1\.290\)보다 낮습니다.*autoUpdatesChannel"):
        await Remedies(_App(rt), programs=claude).apply(CLAUDE_UPDATE, "r1", problems.CLAUDE_CODE_OUTDATED)
    await rt.idle()
    assert director.calls == 1 and len(await _dead(messenger)) == 1
    await rt.stop()


async def test_a_failed_update_says_why_and_shows_the_end_of_the_command_output(repo):
    rt, messenger, director = await _stopped_run(repo, _outdated())
    failed = _Claude(["2.1.251"], update=(1, "x" * 2000 + "\nError: EACCES: permission denied\n"))
    with pytest.raises(RemedyFailed) as refused:
        await Remedies(_App(rt), programs=failed).apply(CLAUDE_UPDATE, "r1", problems.CLAUDE_CODE_OUTDATED)
    assert "종료 코드 1" in str(refused.value) and str(refused.value).endswith("Error: EACCES: permission denied")
    assert len(str(refused.value)) < 800
    timed_out = _Claude(["2.1.251"], update=(124, "timed out after 600s"))
    with pytest.raises(RemedyFailed, match="10분 안에 끝나지 않아 중단했습니다"):
        await Remedies(_App(rt), programs=timed_out).apply(CLAUDE_UPDATE, "r1", problems.CLAUDE_CODE_OUTDATED)

    async def missing(argv, timeout):
        raise FileNotFoundError(argv[0])

    with pytest.raises(RemedyFailed, match=r"프로그램을 실행하지 못했습니다\(/opt/claude\)"):
        await Remedies(_App(rt), programs=missing).apply(CLAUDE_UPDATE, "r1", problems.CLAUDE_CODE_OUTDATED)
    await rt.idle()
    assert director.calls == 1 and len(await _dead(messenger)) == 1
    await rt.stop()


async def test_the_update_is_refused_where_claude_update_is_not_what_updates_the_program(repo, monkeypatch):
    """A source installation runs the CLI inside claude-agent-sdk: ``claude update`` would update another
    program and report success while the failure stays."""
    rt, messenger, director = await _stopped_run(repo, _outdated())
    claude = _Claude(["2.1.251", "2.1.330"])
    remedies = Remedies(_App(rt), programs=claude)
    monkeypatch.setattr(remedies_module, "bundled_claude_cli", lambda: "/sdk/_bundled/claude")
    for unset in (None, "", "   "):  # blanks name no program: the provider reads them as no path
        rt.cfg.models.providers["anthropic"].cli_path = unset
        with pytest.raises(RemedyFailed, match="claude-agent-sdk 패키지를 업데이트한 뒤"):
            await remedies.apply(CLAUDE_UPDATE, "r1", problems.CLAUDE_CODE_OUTDATED)
    monkeypatch.setattr(remedies_module, "bundled_claude_cli", lambda: None)
    monkeypatch.setattr(remedies_module, "claude_cli", lambda configured: None)
    with pytest.raises(RemedyFailed, match="claude 프로그램을 찾을 수 없습니다"):
        await remedies.apply(CLAUDE_UPDATE, "r1", problems.CLAUDE_CODE_OUTDATED)
    del rt.cfg.models.providers["anthropic"]
    with pytest.raises(RemedyFailed, match="Claude Code를 사용하는 프로바이더가 설정에 없습니다"):
        await remedies.apply(CLAUDE_UPDATE, "r1", problems.CLAUDE_CODE_OUTDATED)
    assert claude.calls == [] and director.calls == 1
    await rt.stop()


# ---------------------------------------------------------------------------- retry
async def test_retry_dispatches_only_the_work_stopped_for_that_problem(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    login = TransientLLMError(_LOGIN)
    director = rt.handlers["director"] = Failing(_outdated())
    hr = rt.handlers["hr"] = Failing(caused(AgentError(f"hr failed: {_LOGIN}"), login))
    await rt.start()
    await rt.send("r1", MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
    await rt.send("r1", MsgType.ORG_ASSESS_REQUEST, "director", "hr", payload={})
    await rt.idle()
    assert len(await _dead(messenger)) == 2
    remedies = Remedies(_App(rt))
    assert await remedies.apply(RETRY, "r1", problems.CLAUDE_CODE_LOGIN) == "멈춘 작업 1건을 다시 시도합니다."
    await rt.idle()
    assert (director.calls, hr.calls) == (1, 2) and len(await _dead(messenger)) == 1
    with pytest.raises(RemedyFailed, match="다시 시도할 작업이 없습니다"):
        await remedies.apply(RETRY, "r1", problems.CLAUDE_CODE_LOGIN)
    with pytest.raises(RemedyFailed, match="어느 run의 작업인지 알 수 없습니다"):
        await remedies.apply(RETRY, None, problems.CLAUDE_CODE_OUTDATED)
    # a runtime that only observes dispatches nothing
    with pytest.raises(RemedyFailed, match="런타임이 에이전트 실행 방식으로 실행 중일 때만"):
        await Remedies(_App(rt, serve=False)).apply(RETRY, "r1", problems.CLAUDE_CODE_OUTDATED)
    with pytest.raises(RemedyFailed, match="런타임이 실행 중일 때만"):
        await Remedies(_App(None)).apply(RETRY, "r1", problems.CLAUDE_CODE_OUTDATED)
    assert director.calls == 1
    await rt.stop()


# ---------------------------------------------------------------------------- Discord
class _Discord:
    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str, dict | None]] = []

    async def __call__(self, method: str, token: str, body: dict | None):
        self.calls.append((method, token, body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


async def test_the_message_content_intent_is_switched_on_with_the_saved_token_and_the_runtime_restarts():
    app = _App()
    discord = _Discord((200, {"id": "1", "flags": 8}), (200, {"id": "1", "flags": 8 | 1 << 19}))
    said = await Remedies(app, discord=discord).apply(DISCORD_ENABLE_INTENT)
    assert said == "Discord 봇의 Message Content Intent를 켰습니다. 런타임을 다시 시작합니다."
    assert discord.calls == [("GET", "saved-token", None), ("PATCH", "saved-token", {"flags": 8 | 1 << 19})]
    assert app.restarts == 1 and "saved-token" not in said


@pytest.mark.parametrize(("answers", "expected", "requests"), [
    ([(401, {"message": "401: Unauthorized", "code": 0})], r"HTTP 401\).*401: Unauthorized.*직접 켜세요", 1),
    ([(200, {"flags": 0}), (403, {"message": "x" * 900})], r"HTTP 403", 2),
    ([(200, {"flags": 0}), (500, None)], r"HTTP 500\)\. 'Discord 개발자 포털 열기'", 2),
    ([httpx.ConnectError("no route")], "Discord에 연결하지 못했습니다", 1),
])
async def test_a_refused_intent_request_says_why_and_points_at_the_portal(answers, expected, requests):
    app = _App()
    discord = _Discord(*answers)
    with pytest.raises(RemedyFailed, match=expected) as refused:
        await Remedies(app, discord=discord).apply(DISCORD_ENABLE_INTENT)
    assert len(discord.calls) == requests and app.restarts == 0
    assert "saved-token" not in str(refused.value) and len(str(refused.value)) < 400


async def test_without_a_saved_token_discord_is_not_asked():
    discord = _Discord()
    with pytest.raises(RemedyFailed, match="Discord 봇 토큰이 없습니다"):
        await Remedies(_App(token=None), discord=discord).apply(DISCORD_ENABLE_INTENT)
    assert discord.calls == []


# ---------------------------------------------------------------------------- the first commit
async def test_the_first_commit_is_empty_and_leaves_the_files_of_the_folder_alone(tmp_path):
    root = tmp_path / "fresh"
    root.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=root)
    (root / "staged.txt").write_text("staged\n")
    (root / "loose.txt").write_text("loose\n")
    sh("git", "add", "staged.txt", cwd=root)
    git = GitService(root, tmp_path / "worktrees")
    assert not await git.has_commits() and await git.current_branch() == "main"
    remedies = Remedies(_App(SimpleNamespace(git=git, cfg=AdwConfig(project="fresh"))))
    assert await remedies.apply(GIT_FIRST_COMMIT) == "빈 커밋을 만들었습니다. 이제 run을 시작할 수 있습니다."
    assert await git.has_commits() and await git.rev("main") == await git.rev("HEAD")
    assert sh("git", "ls-tree", "-r", "HEAD", cwd=root) == ""  # no file in the commit
    assert sh("git", "status", "--porcelain", cwd=root).splitlines() == ["A  staged.txt", "?? loose.txt"]
    assert sh("git", "log", "-1", "--format=%an", cwd=root).strip() == "adw-runtime"
    with pytest.raises(RemedyFailed, match="첫 커밋을 만들지 못했습니다"):
        await remedies.apply(GIT_FIRST_COMMIT)
    assert sh("git", "rev-list", "--count", "HEAD", cwd=root).strip() == "1"


async def test_the_first_commit_needs_a_runtime_but_not_one_that_runs_the_agents(tmp_path):
    """A run can be started on a dashboard that only observes, so the remedy of its repository works there."""
    root = tmp_path / "fresh"
    root.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=root)
    git = GitService(root, tmp_path / "worktrees")
    observing = _App(SimpleNamespace(git=git, cfg=AdwConfig(project="fresh")), serve=False)
    assert (await Remedies(observing).apply(GIT_FIRST_COMMIT)).startswith("빈 커밋을 만들었습니다.")
    assert await git.has_commits()
    with pytest.raises(RemedyFailed, match="런타임이 실행 중일 때만"):
        await Remedies(_App(None)).apply(GIT_FIRST_COMMIT)


# ---------------------------------------------------------------------------- pages, restart, recheck
async def test_only_the_fixed_pages_are_opened():
    opened: list[str] = []
    remedies = Remedies(_App(), open_page=lambda url: opened.append(url) or True)
    for action in (OPEN_CLAUDE_INSTALL, OPEN_DISCORD_PORTAL, OPEN_GIT_DOWNLOAD):
        assert await remedies.apply(action, "r1", "https://example.com") == "기본 브라우저에서 페이지를 열었습니다."
    assert opened == ["https://code.claude.com/docs/en/setup", "https://discord.com/developers/applications",
                      "https://git-scm.com/downloads"]
    with pytest.raises(RemedyFailed, match="이 주소를 직접 여세요: https://git-scm.com/downloads"):
        await Remedies(_App(), open_page=lambda url: False).apply(OPEN_GIT_DOWNLOAD)


async def test_restart_and_recheck_go_to_the_application():
    app = _App()
    remedies = Remedies(app)
    assert await remedies.apply(RESTART) == "런타임을 다시 시작합니다." and app.restarts == 1
    assert await remedies.apply(RECHECK) == "문제가 해결되었습니다."
    app.problems = [{"code": problems.CLAUDE_CODE_LOGIN}]
    assert await remedies.apply(RECHECK) == "문제가 아직 남아 있습니다."


async def test_an_unknown_remedy_and_a_second_one_at_the_same_time_are_refused():
    app = _App()
    gate = asyncio.Event()

    async def slow(method, token, body):
        await gate.wait()
        return 200, {"flags": 0}

    remedies = Remedies(app, discord=slow)
    with pytest.raises(RemedyFailed, match="알 수 없는 조치입니다"):
        await remedies.apply("rm -rf /")
    first = asyncio.create_task(remedies.apply(DISCORD_ENABLE_INTENT))
    await asyncio.sleep(0)
    with pytest.raises(RemedyFailed, match="다른 조치를 실행하는 중입니다"):
        await remedies.apply(RESTART)
    gate.set()
    assert "Message Content Intent를 켰습니다" in await first and app.restarts == 1


def test_every_action_the_diagnosis_offers_without_a_link_is_one_the_application_carries_out():
    known = Remedies(_App()).known()
    codes = [value for name, value in vars(problems).items() if name.isupper()]
    offered = {action["id"] for code in codes for stage in (AT_RUN, AT_START, AT_CHECK, AT_NEW_RUN)
               for action in Diagnosis(code).describe(stage)["actions"] if action["href"] is None}
    assert offered <= known and {CLAUDE_UPDATE, DISCORD_ENABLE_INTENT, GIT_FIRST_COMMIT, RETRY, RESTART, RECHECK} <= offered

"""The update of the running program: a newer build is found, downloaded and checked, the turns that run are left to
end, and the program is handed over to the new file, or goes on with its own when anything fails."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import yaml

from src.config import CONFIG_PATH
from src.dashboard.server import DashboardServer
from src.desktop import app, handover, updater
from src.desktop.controller import RUNNING, AppController
from src.desktop.handover import Ticket
from src.desktop.history import Change, Version
from src.desktop.updater import DOWNLOADING, IDLE, SWITCHING, WAITING, Updater, build_label
from src.domain.envelope import MsgType
from src.errors import UpdateError
from src.i18n import t
from src.llm.fake_provider import FakeProvider
from src.messaging.file_transport import FileMessenger
from src.messaging.memory_transport import InMemoryMessenger
from src.secrets import SecretStore
from tests.conftest import fake_catalog
from tests.updates import NEW_FILE, OLD_FILE, Installed, Process, Source, build, candidate


class _Messenger(InMemoryMessenger):
    def __init__(self) -> None:
        super().__init__()
        self.notices: list[str] = []

    async def notify(self, text: str) -> None:
        self.notices.append(text)


class _Stub:
    def __init__(self) -> None:
        self.seen: list[str] = []
        self.release = asyncio.Event()
        self.release.set()

    async def handle(self, env) -> None:
        self.seen.append(env.to)
        await self.release.wait()


class _Program(Installed):
    """A controller with an open project, and an updater whose build, executable, source and new process are the
    test's."""

    def __init__(self, tmp_path: Path, monkeypatch, repo: Path, *, messenger: dict | None = None, **installed) -> None:
        """``messenger``: the ``messenger`` section of the project (default: a memory messenger that records the
        notices it is given). ``installed``: arguments of ``Installed``."""
        (repo / CONFIG_PATH).parent.mkdir(exist_ok=True)
        (repo / CONFIG_PATH).write_text(yaml.safe_dump({"project": "demo", "messenger": messenger or {"type": "memory"}}))
        provider = FakeProvider(lambda *_: (_ for _ in ()).throw(AssertionError))  # no agent turn runs here
        monkeypatch.setattr("src.agents.factory.build_providers", lambda cfg, catalog: {"anthropic": provider, "fake": provider})
        monkeypatch.setattr("src.agents.factory.load_catalog", lambda cfg, root: fake_catalog())
        monkeypatch.setattr(updater, "load", lambda: [Version(version="0.8.0", changes=[Change(number=57, title="progress")])])
        self.messengers: list[_Messenger] = []
        self.ctl = AppController(state_path=tmp_path / "home/desktop.json", secrets=SecretStore(tmp_path / "home/secrets.yaml"),
                                 messenger_factory=None if messenger else lambda cfg, mode: self._messenger())
        self.ctl.project = repo
        self.server = DashboardServer(None, port=0, live=False, controller=self.ctl, project_root=repo)
        self.ctl.server = self.server
        self.quits = 0
        self.ctl.quit = self._quit
        self.ctl.launch_options = ["--browser", "--no-open"]
        super().__init__(self.ctl, tmp_path, **installed)

    def _messenger(self) -> _Messenger:
        self.messengers.append(_Messenger())
        return self.messengers[-1]

    def _quit(self) -> None:
        self.quits += 1

    async def __aenter__(self) -> _Program:
        self.client = httpx.AsyncClient(base_url=await self.server.start())
        return self

    async def __aexit__(self, *exc) -> None:
        await self.client.aclose()
        await self.ctl.shutdown()
        await self.server.stop()

    async def serve(self) -> _Stub:
        """Start the runtime with a run whose manager handler is the returned stub."""
        await self.ctl.start_runtime()
        assert await self.ctl.started() and self.ctl.state == RUNNING, self.ctl.error
        stub = _Stub()
        return self.stub(stub)

    def stub(self, stub: _Stub) -> _Stub:
        self.ctl.runtime.handlers["director"] = _Stub()
        self.ctl.runtime.handlers["mgr"] = stub
        return stub

    async def order(self, run: str = "r1") -> None:
        rt = self.ctl.runtime
        await rt.send(run, MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})
        await rt.send(run, MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W1/develop")

    def notices(self) -> list[str]:
        return [text for messenger in self.messengers for text in messenger.notices]


async def _until(condition, what: str = "the condition") -> None:
    for _ in range(600):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{what} did not come true")


async def test_a_program_run_from_the_sources_looks_for_nobuild(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))  # the folder of downloads is below it
    ctl = AppController(state_path=tmp_path / "desktop.json", secrets=SecretStore(tmp_path / "s.yaml"))
    assert ctl.updater.supported is False  # no record of a build, no executable
    status = ctl.status()
    assert status["build"] is None and status["update"]["supported"] is False and status["update"]["phase"] == IDLE
    assert status["update"]["auto"] is True and status["update"]["candidate"] is None
    with pytest.raises(UpdateError, match="업데이트할 수 없습니다"):
        await ctl.updater.check()
    with pytest.raises(UpdateError):
        ctl.updater.apply()
    ctl.updater.start()  # looks for nothing
    await ctl.updater.close()
    # a build made outside the workflow knows no number to compare
    assert Updater(ctl, build=build(None), executable=tmp_path / "adw-desktop").supported is False


async def test_a_newer_build_is_shown_with_the_changes_it_adds(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo) as p:
        p.source.versions = [Version(version="0.9.0", changes=[Change(number=60, title="live update", kind="feat")]),
                             Version(version="0.8.0", changes=[Change(number=57, title="progress")])]
        assert (await p.updater.check()).number == 18 and p.source.looked == 1
        status = p.ctl.status()
        assert status["build"]["number"] == 17 and status["version"]
        assert status["update"]["candidate"] == {"number": 18, "version": "0.9.0", "branch": "dev", "commit": "abc1234",
                                                 "built_at": "2026-12-31T00:00:00Z", "label": "0.9.0-18"}
        assert status["update"]["checked_at"] and status["update"]["error"] is None
        shown = await p.updater.history()
        assert [v["version"] for v in shown["versions"]] == ["0.8.0"]  # of this build
        assert shown["candidate"]["changes"] == [{"number": 60, "title": "live update", "kind": "feat"}]  # only what is new

        p.source.error = UpdateError("읽을 수 없습니다.")  # the next look fails: the sentence is kept, the build stays
        with pytest.raises(UpdateError):
            await p.updater.check()
        assert p.updater.status()["error"] == "읽을 수 없습니다." and p.updater.candidate is not None
        p.source.error, p.source.candidate = None, None  # the build was withdrawn (its artifact expired)
        assert await p.updater.check() is None
        assert p.updater.status()["candidate"] is None and p.updater.status()["error"] is None
        assert (await p.updater.history())["candidate"] is None
        with pytest.raises(ValueError, match="새 빌드를 찾지 못했습니다"):
            p.updater.apply()
    assert build_label("0.9.0", 18) == "0.9.0-18" and build_label("", 18) == "18" and build_label("0.9.0", None) == "0.9.0"


async def test_the_program_is_handed_over_to_the_newbuild(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo) as p:
        stub = await p.serve()
        await p.order()
        await _until(lambda: stub.seen == ["mgr:develop"])
        await p.ctl.runtime.idle()
        await p.updater.check()
        port = p.server.port
        p.updater.apply()
        assert p.updater.phase == DOWNLOADING
        with pytest.raises(ValueError, match="이미 업데이트가 진행 중"):
            p.updater.apply()
        await _until(lambda: p.launched, "the start of the new process")
        assert p.updater.phase == SWITCHING and p.ctl.runtime is None  # the runtime was stopped before the exchange
        assert p.executable.read_bytes() == NEW_FILE and handover.kept_file(p.executable).read_bytes() == OLD_FILE
        executable, options, ticket_path, launched_port = p.launched[0]
        assert (executable, options, launched_port) == (p.executable, ["--browser", "--no-open"], port)
        ticket = Ticket.take(ticket_path)
        assert (ticket.port, ticket.mode, ticket.runs, ticket.announce, ticket.number) == (port, "serve", ["r1"], True, 17)
        with pytest.raises(ValueError, match="취소할 수 없습니다"):
            await p.updater.cancel()
        saved = p.ctl.state_path.read_bytes()

        assert p.updater.ready("a value someone guessed") is False and p.quits == 0
        assert p.updater.ready(ticket.token) is True
        assert p.updater.ready(ticket.token) is False  # accepted once
        await _until(lambda: p.quits == 1, "the end of this program")
        assert p.ctl.handed_over is True and p.server._runner is None  # the port is free for the new process
        assert p.process.killed is False
        assert p.notices() == ["ADW를 새 0.9.0-18 빌드로 업데이트하는 중입니다."]  # the new process reports the end
        await p.ctl.shutdown()
        assert p.ctl.state_path.read_bytes() == saved  # the state file belongs to the new process now
        assert json.loads(saved)["project"] == str(repo)
        assert not (p.folder / "18").exists()  # the download is removed


async def test_a_new_build_that_does_not_become_ready_leaves_the_program_as_it_was(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo, process=Process(exit_code=1)) as p:
        stub = await p.serve()
        stub.release.clear()  # a turn that runs: its message stays unprocessed when the runtime stops
        await p.order()
        await _until(lambda: stub.seen == ["mgr:develop"])
        await p.updater.check()
        restarts: list[tuple] = []
        start_runtime = p.ctl.start_runtime

        async def recorded(mode=None, *, resume=()):
            restarts.append((mode, list(resume)))
            await start_runtime(mode, resume=resume)

        p.ctl.start_runtime = recorded  # type: ignore[method-assign]
        p.updater.apply()
        await _until(lambda: p.updater.phase == WAITING, "the wait for the turn")
        assert p.updater.status()["waiting"] == 1
        p.updater.switch_now()  # the operator does not wait: the turn is ended
        await _until(lambda: p.updater.phase == IDLE and p.ctl.state == RUNNING, "the return to the old file")
        assert p.launched and p.executable.read_bytes() == OLD_FILE and not handover.kept_file(p.executable).exists()
        assert not Path(str(p.executable) + ".new").exists() and list(p.folder.glob("handover-*")) == []
        assert "새 빌드가 준비되지 않아" in p.updater.status()["error"]
        assert p.ctl.handed_over is False and p.quits == 0 and p.server._runner is not None
        # the runtime runs again in the mode it had, and is given the run it was working on
        assert restarts == [("serve", ["r1"])] and p.ctl.runtime is not None
        assert p.notices() == ["ADW를 새 0.9.0-18 빌드로 업데이트하는 중입니다.",
                               "ADW 업데이트가 적용되지 않았습니다. ADW는 이전 빌드로 계속 실행됩니다."]
        with pytest.raises(ValueError, match="턴 종료를 기다리는 상태가 아니므로"):
            p.updater.switch_now()


async def test_a_new_process_that_never_answers_is_ended(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo, ready_timeout=0.3) as p:
        await p.updater.check()
        p.updater.apply()  # no runtime runs: nothing to wait for, none to start again
        await _until(lambda: p.updater.phase == IDLE and p.launched, "the end of the wait")
        assert p.process.killed is True and p.executable.read_bytes() == OLD_FILE
        assert p.ctl.runtime is None and p.ctl.state != RUNNING
        ticket_path = p.launched[0][2]
        assert not ticket_path.exists() and p.updater.ready("anything") is False


async def test_an_update_is_cancelled_while_it_waits_for_the_turns(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo) as p:
        stub = await p.serve()
        stub.release.clear()
        await p.order()
        await _until(lambda: stub.seen == ["mgr:develop"])
        await p.updater.check()
        p.updater.apply()
        await _until(lambda: p.updater.phase == WAITING, "the wait for the turn")
        assert p.probed and Path(str(p.executable) + ".new").read_bytes() == NEW_FILE  # beside the executable, not yet in its place
        await p.ctl.runtime.send("r1", MsgType.WORK_ORDER, "div:engineering", "mgr:develop", work_item="W2/develop")
        await asyncio.sleep(0.1)
        assert stub.seen == ["mgr:develop"]  # no new turn starts while the update waits
        await p.updater.cancel()
        assert p.updater.phase == IDLE and p.updater.status()["error"] is None
        assert p.executable.read_bytes() == OLD_FILE and not Path(str(p.executable) + ".new").exists() and not p.launched
        stub.release.set()
        await _until(lambda: stub.seen == ["mgr:develop", "mgr:develop"], "the turn that was held back")
        assert p.notices() == ["ADW를 새 0.9.0-18 빌드로 업데이트하는 중입니다.", "ADW 업데이트가 취소되었습니다."]
        assert p.updater.candidate is not None  # still offered
        with pytest.raises(ValueError, match="취소할 수 없습니다"):
            await p.updater.cancel()


async def test_a_look_that_ends_during_an_update_leaves_the_build_that_is_applied(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo) as p:
        await p.serve()
        held = Version(version="0.8.0", changes=[Change(number=57, title="progress")])
        p.source.versions = [Version(version="0.9.0", changes=[Change(number=60, title="live update", kind="feat")]), held]
        await p.updater.check()
        # build 19 appears; the look that finds it is still waiting for its answer when the update to build 18 begins
        p.source.candidate = candidate(19)
        p.source.versions = [Version(version="0.9.1", changes=[Change(number=61, title="next", kind="fix")]), held]
        p.source.answer.clear()
        look = asyncio.create_task(p.updater.check())
        await _until(lambda: p.source.looked == 2, "the second look")
        p.source.finish.clear()
        p.updater.apply()
        p.source.answer.set()
        assert (await look).number == 18 and p.updater.phase == DOWNLOADING
        shown = (await p.updater.history())["candidate"]
        assert shown["number"] == 18 and shown["changes"] == [{"number": 60, "title": "live update", "kind": "feat"}]
        await p.updater.cancel()
        # the next look, with no update in progress, shows build 19 and what it adds
        assert (await p.updater.check()).number == 19
        assert (await p.updater.history())["candidate"]["changes"] == [{"number": 61, "title": "next", "kind": "fix"}]


async def test_a_download_is_cancelled_and_a_file_that_is_another_build_is_refused(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo, answers=build(99)) as p:
        await p.serve()
        await p.updater.check()
        p.source.finish.clear()
        p.updater.apply()
        await p.source.downloading.wait()
        await p.updater.cancel()
        assert p.updater.phase == IDLE and not (p.folder / "18").exists() and not p.probed

        p.source.finish.set()
        p.updater.apply()  # the file says that it is build 99, not the build that was asked for
        await _until(lambda: p.updater.phase == IDLE, "the end of the update")
        assert "요청한 빌드가 아닙니다" in p.updater.status()["error"]
        assert p.executable.read_bytes() == OLD_FILE and not p.launched and p.ctl.state == RUNNING
        assert not Path(str(p.executable) + ".new").exists()
        assert p.notices()[-1] == "ADW 업데이트가 적용되지 않았습니다. ADW는 이전 빌드로 계속 실행됩니다."
        p.answers = None  # a file that does not start here
        p.updater.apply()
        await _until(lambda: p.updater.phase == IDLE, "the end of the update")
        assert "이 PC에서 시작되지 않거나" in p.updater.status()["error"]


async def test_a_program_that_closes_ends_its_update_without_starting_anything_again(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo, ready_timeout=30) as p:
        stub = await p.serve()
        await p.order()
        await _until(lambda: stub.seen == ["mgr:develop"])
        await p.ctl.runtime.idle()
        await p.updater.check()
        p.updater.apply()
        await _until(lambda: p.launched, "the start of the new process")
        await p.ctl.shutdown()  # the operator closes the window while the new process starts
        assert p.process.killed is True and p.executable.read_bytes() == OLD_FILE
        assert p.ctl.runtime is None and p.ctl.handed_over is False
        assert json.loads(p.ctl.state_path.read_text())["auto_start"] is False


async def test_newer_builds_are_looked_for_from_time_to_time_unless_turned_off(tmp_path, monkeypatch, repo):
    monkeypatch.setattr(updater, "_CHECK_INTERVAL", 0.05)
    async with _Program(tmp_path, monkeypatch, repo) as p:
        (p.folder / "left-over").mkdir(parents=True)  # of an update a previous process did not finish
        p.updater.start()
        await _until(lambda: p.source.looked >= 2, "the second look")
        assert not p.folder.exists() and p.updater.candidate is not None
        p.ctl.set_update_check(False)
        await asyncio.sleep(0.1)
        looked = p.source.looked
        await asyncio.sleep(0.2)
        assert p.source.looked == looked
        assert p.ctl.status()["update"]["auto"] is False
        with pytest.raises(ValueError, match="'enabled'를 true 또는 false로"):
            p.ctl.set_update_check("yes")


def test_a_state_file_of_an_earlier_version_keeps_looking_for_builds(tmp_path):
    """The key ``update_check`` is new: a ``desktop.json`` written before it reads as on, and what the file holds
    is kept when the choice is saved."""
    state = tmp_path / "desktop.json"
    state.write_text(json.dumps({"project": None, "auto_start": False, "mode": "observe", "language": "en"}))
    ctl = AppController(state_path=state, secrets=SecretStore(tmp_path / "s.yaml"))
    ctl.load_state()
    assert ctl.update_check is True and (ctl.auto_start, ctl.mode) == (False, "observe")
    ctl.set_update_check(False)
    assert json.loads(state.read_text()) == {"project": None, "auto_start": False, "mode": "observe", "language": "en",
                                             "update_check": False}
    again = AppController(state_path=state, secrets=SecretStore(tmp_path / "s.yaml"))
    again.load_state()
    assert again.update_check is False


async def test_the_page_asks_for_an_update_through_the_app_routes(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo) as p:
        status = (await p.client.get("/api/app/status")).json()
        assert status["build"] == build().as_dict() and status["update"]["supported"] is True
        assert status["update"]["candidate"] is None and status["update"]["interval_seconds"] == 600

        res = await p.client.post("/api/app/update/start", json={})  # before any build was found
        assert res.status_code == 400 and "새 빌드를 찾지 못했습니다" in res.json()["error"]
        res = await p.client.post("/api/app/update/check", json={})
        assert res.status_code == 200 and res.json()["result"] == "새 빌드를 찾았습니다."
        assert res.json()["update"]["candidate"]["label"] == "0.9.0-18"
        shown = (await p.client.get("/api/app/history")).json()
        assert [v["version"] for v in shown["versions"]] == ["0.8.0"] and shown["candidate"]["number"] == 18

        res = await p.client.post("/api/app/update/auto", json={"enabled": False})
        assert res.status_code == 200 and res.json()["update"]["auto"] is False
        assert json.loads(p.ctl.state_path.read_text())["update_check"] is False
        assert (await p.client.post("/api/app/update/auto", json={"enabled": "no"})).status_code == 400
        assert (await p.client.post("/api/app/update/auto", json={"enabled": True})).json()["update"]["auto"] is True

        for path in ("cancel", "switch"):  # nothing is in progress
            assert (await p.client.post(f"/api/app/update/{path}", json={})).status_code == 400, path
        # a page of another site cannot ask: the routes take JSON only, like every POST of the dashboard
        res = await p.client.post("/api/app/update/start", content="x", headers={"Content-Type": "text/plain"})
        assert res.status_code in (400, 403, 415) and not p.launched

        p.source.error = UpdateError("GitHub에서 빌드 목록을 읽을 수 없습니다.")
        res = await p.client.post("/api/app/update/check", json={})
        assert res.status_code == 400 and res.json()["error"] == "GitHub에서 빌드 목록을 읽을 수 없습니다."
        assert (await p.client.get("/api/app/status")).json()["update"]["error"] == res.json()["error"]


async def test_the_new_process_takes_the_program_over_through_the_ready_route(tmp_path, monkeypatch, repo):
    async with _Program(tmp_path, monkeypatch, repo) as p:
        await p.serve()
        await p.updater.check()
        res = await p.client.post(handover.READY_PATH, json={"token": "x"})  # no update is in progress
        assert res.status_code == 403 and res.json()["error"] == "이 요청을 기다리는 업데이트가 없습니다."
        res = await p.client.post("/api/app/update/start", json={})
        assert res.status_code == 200 and res.json()["update"]["phase"] in (DOWNLOADING, "verifying", WAITING, SWITCHING)
        await _until(lambda: p.launched, "the start of the new process")
        assert (await p.client.get("/api/app/status")).json()["update"]["phase"] == SWITCHING
        ticket = Ticket.take(p.launched[0][2])
        for wrong in ("guess", "", None, 5, ticket.token + "x", "값"):
            assert (await p.client.post(handover.READY_PATH, json={"token": wrong})).status_code == 403, wrong
        assert p.quits == 0 and p.ctl.handed_over is False
        await handover.signal_ready(ticket)  # what the new process does before it binds the port
        await _until(lambda: p.quits == 1, "the end of this program")
        with pytest.raises(httpx.TransportError):  # this process serves no more
            await p.client.get("/api/app/status")


async def test_both_ends_of_a_handover_in_one_process(tmp_path, monkeypatch, repo):
    """The program that runs and the one that replaces it, as two controllers: the second opens the project the
    first saved, listens on the port the first frees, takes the lock on the message history the first released,
    and goes on with the run."""
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    notices: list[str] = []

    async def notify(self, text: str) -> None:
        notices.append(text)

    monkeypatch.setattr(FileMessenger, "notify", notify)
    new: dict = {}
    async with _Program(tmp_path, monkeypatch, repo,
                        messenger={"type": "file", "file": {"dir": str(tmp_path / "ledger")}}) as p:

        def start_the_new_program(ticket: Path, port: int) -> Process:
            ctl = AppController(state_path=p.ctl.state_path, secrets=SecretStore(tmp_path / "home/secrets.yaml"))
            ctl.load_state()
            ctl.updater = Updater(ctl, source=Source(None), build=build(18), executable=p.executable,  # type: ignore[arg-type]
                                  folder=p.folder)
            new["ctl"] = ctl
            new["url"] = asyncio.create_task(app.start_all(ctl, port, Ticket.take(ticket)))
            return p.process

        p.on_launch = start_the_new_program
        stub = await p.serve()
        await p.order()
        await _until(lambda: stub.seen == ["mgr:develop"])
        await p.ctl.runtime.idle()
        url = str(p.client.base_url)
        await p.updater.check()
        p.updater.apply()
        await _until(lambda: p.quits == 1, "the end of the first program")
        try:
            assert (await asyncio.wait_for(new["url"], 20)).rstrip("/") == url.rstrip("/")  # the page that is open goes on
            ctl = new["ctl"]
            assert ctl.project == repo and await ctl.started() and ctl.state == RUNNING, ctl.error
            assert ctl.mode == "serve" and ctl.runtime is not p.ctl.runtime
            history = await ctl.runtime.messenger.history("r1")
            assert [m.envelope.type for m in history][:2] == [MsgType.DIRECTIVE, MsgType.WORK_ORDER]
            status = (await p.client.get("/api/app/status")).json()  # the same address, answered by the new program
            assert status["build"]["number"] == 18 and status["runtime"]["running"] is True
            assert status["update"]["phase"] == IDLE
            await _until(lambda: len(notices) == 2, "the notice of the end")
            assert notices == [t("update.notices.started", build="0.9.0-18"), t("update.notices.finished", build="0.8.0-18")]
            assert "업데이트" in notices[1]
        finally:
            if not new["url"].done():
                new["url"].cancel()
            await new["ctl"].shutdown()
            if new["ctl"].server is not None:
                await new["ctl"].server.stop()

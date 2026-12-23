"""State of the desktop application: the selected project, the runtime running inside the process,
and the operations the dashboard's app panel offers (choose a project, start or stop the runtime).

The controller builds the runtime with ``init_project``, ``build_messenger`` and ``build_app``, the code
paths of every ADW process, so a project set up in the app holds nothing but the files in its ``.adw``
directory. The controller's only file is ``$ADW_HOME/desktop.json`` (the last project and whether to start the
runtime at launch).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.config import CONFIG_PATH, AdwConfig
from src.desktop.remedies import Remedies
from src.diagnosis import AT_CHECK, AT_START, describe_unnamed, diagnose
from src.errors import SetupError
from src.explain import explain_read_failure
from src.llm.optional import installed_sdks
from src.paths import adw_home
from src.preflight import login_warning, start_errors
from src.project import init_project, is_git_root
from src.secrets import SecretStore, load_config
from src.tools.shell import ProgramRunner, run_program

log = logging.getLogger(__name__)
SERVE = "serve"  # mode: agents run in this process
OBSERVE = "observe"  # mode: only read and post messages (agents run in another process, in serve mode)
_MODES = (SERVE, OBSERVE)
STOPPED = "stopped"  # states of the runtime, as the page reads them from the status
_STARTING = "starting"
RUNNING = "running"
_STOPPING = "stopping"
_ERROR = "error"
_UNEXPECTED = "예상하지 못한 오류로 시작하지 못했습니다({kind}: {detail})."  # a start failure that is not a SetupError


def _directory(path: Path) -> Path:
    """``path`` resolved, when it is a directory this user may examine (ValueError otherwise)."""
    try:
        found = path.is_dir()
    except OSError as exc:  # below a folder this user may not enter: only "not found" is answered False
        raise ValueError(f"폴더를 확인할 수 없습니다({path}). {explain_read_failure(exc)}") from exc
    if not found:
        raise ValueError(f"폴더가 없거나 폴더가 아닌 경로입니다({path}). 경로를 확인하세요.")
    return path.resolve()


class AppController:
    def __init__(self, *, state_path: Path | None = None, secrets: SecretStore | None = None,
                 messenger_factory: Callable[[AdwConfig, str], Any] | None = None,
                 programs: ProgramRunner = run_program, remedies: Remedies | None = None):
        """``programs`` runs the programs of this machine the application asks (the ``claude`` CLI);
        ``remedies`` carries out what the operator picks for a problem (default: with ``programs``)."""
        self.state_path = state_path or adw_home() / "desktop.json"
        self.secrets = secrets or SecretStore()
        self._messenger_factory = messenger_factory or self._discord_messenger
        self._programs = programs
        self.remedies = remedies or Remedies(self, programs=programs)
        self.project: Path | None = None
        self.auto_start = True
        self.mode = SERVE
        self.server: Any = None  # DashboardServer, attached by the app
        self.window: Any = None  # pywebview window, for the native folder dialog
        self.runtime: Any = None
        self.messenger: Any = None
        # A reusable transport (memory, file) kept across runtime stop/start of the same project and messenger
        # settings, so its history survives a restart from the panel; (key, messenger).
        self._kept: tuple[str, Any] | None = None
        self._messenger_key: str | None = None
        self._log_handler: Any = None
        self.state = STOPPED
        self.error: str | None = None
        # What the page shows above every screen about the runtime: the problems the last start ended with
        # (``blocking``) and the warnings of a runtime that runs. Each is ``Diagnosis.describe`` or
        # ``describe_unnamed`` with ``blocking``.
        self.problems: list[dict[str, Any]] = []
        self.secrets_error: str | None = None  # the saved-secrets file cannot be read (shown in the panel)
        self.created: list[str] = []  # files init_project created for the current project
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        # Which optional provider SDKs this process (in an executable: this file) really imports, with their
        # dependencies. Probed once here, before the event loop runs: the import takes close to a second (more
        # from a one-file bundle) and the answer never changes for the life of the process. The release smoke
        # test reads it from the status, so a build that dropped an SDK fails there, not at the user's start.
        self.optional_sdks = installed_sdks()

    # ------------------------------------------------------------------ persistence
    def load_state(self) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            project = data.get("project")
            if isinstance(project, str) and is_git_root(Path(project)):
                self.project = Path(project)
            self.auto_start = bool(data.get("auto_start", True))
            if data.get("mode") in _MODES:
                self.mode = data["mode"]

    def save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps({"project": str(self.project) if self.project else None,
                                               "auto_start": self.auto_start, "mode": self.mode}, indent=1),
                                   encoding="utf-8")

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        if self.secrets_error:  # re-read: the panel message must go once the file is repaired or moved aside
            self.export_secrets()
        cfg_ok, cfg_error, config_exists = True, None, False
        if self.project is not None:
            config_exists = (self.project / CONFIG_PATH).exists()
            try:
                AdwConfig.load(self.project)
            except SetupError as exc:
                cfg_ok, cfg_error = False, str(exc)
        return {
            "desktop": True,
            "project": str(self.project) if self.project else None,
            "config_exists": config_exists, "config_ok": cfg_ok, "config_error": cfg_error,
            "created": self.created,
            "runtime": {"state": self.state, "mode": self.mode, "running": self.runtime is not None,
                        "error": self.error, "problems": self.problems},
            "auto_start": self.auto_start,
            "native_dialog": self.window is not None,
            "secrets_path": str(self.secrets.path), "secrets_error": self.secrets_error,
            "state_path": str(self.state_path),
            "home": str(Path.home()),
            "frozen": bool(getattr(sys, "frozen", False)),
            "optional_sdks": self.optional_sdks,
        }

    def export_secrets(self) -> None:
        """Put the saved secrets into the environment; a file that cannot be read is a panel message, the
        application still starts (settings and the secrets page stay usable for repairing it)."""
        try:
            self.secrets.export()
            self.secrets_error = None
        except SetupError as exc:
            self.secrets_error = str(exc)
            log.warning("%s", exc)

    # ------------------------------------------------------------------ project
    async def open_project(self, path: str) -> dict[str, Any]:
        root = _directory(Path(path).expanduser())
        if not is_git_root(root):
            raise ValueError(f"git 저장소가 아닌 폴더입니다({root}). 이 폴더에 .git이 없습니다. 터미널에서 이 폴더로 "
                             "이동하여 git init을 실행한 뒤 다시 여세요.")
        if self.runtime is not None or self.state == _STARTING:
            await self.stop_runtime()
        await self._drop_kept()
        self.project = root
        self.created = init_project(root)
        self.error = None
        if self.server is not None:
            self.server.project_root = root
        self.save_state()
        return self.status()

    # ------------------------------------------------------------------ runtime
    def _discord_messenger(self, cfg: AdwConfig, mode: str):
        """Default messenger factory: the transport named by ``messenger.type`` (Discord in production)."""
        from src.messaging.factory import build_messenger

        return build_messenger(cfg, observe_only=mode != SERVE, project_root=self.project)

    async def _drop_kept(self) -> None:
        kept, self._kept = self._kept, None
        if kept is not None:
            await self._close_quietly(kept[1])

    async def start_runtime(self, mode: str | None = None) -> dict[str, Any]:
        """Start the runtime in the background; the page polls ``status()`` until it is running or
        failed (the Discord login alone can take many seconds)."""
        if mode is not None:
            if mode not in _MODES:
                raise ValueError(f"실행 방식은 {', '.join(_MODES)} 가운데 하나여야 합니다.")
            self.mode = mode
        if self.project is None:
            raise ValueError("프로젝트를 먼저 여세요.")
        async with self._lock:
            if self.runtime is not None or self.state == _STARTING:
                return self.status()
            self.state, self.error, self.problems = _STARTING, None, []
            self._task = asyncio.create_task(self._start())
        return self.status()

    async def _start(self) -> None:
        from src.agents.factory import build_app

        assert self.project is not None
        messenger = None
        try:
            # a SetupError here ends the start like any other (shown as the runtime error)
            cfg = load_config(self.project, self.secrets)
            from src.logging_setup import disable_file, enable_file

            disable_file(self._log_handler)
            self._log_handler = enable_file(cfg.log_file(self.project), cfg.logging.level)
            if self.mode == SERVE:  # every problem of the start at once, not one per attempt
                errors = start_errors(self.project, cfg)
                if errors:
                    self._failed(errors)
                    return
            # The mode is part of the key: a file messenger built for observe mode is not exclusive (it never
            # takes the ledger lock) and one built for serve mode is, so a transport is only reused by the mode
            # it was built for.
            key = f"{self.project}|{self.mode}|{cfg.messenger.model_dump_json()}"
            kept = self._kept
            if kept is not None and kept[0] == key and getattr(kept[1], "reusable", False):
                messenger = kept[1]  # same project, mode and messenger settings: keep the transport and its history
            else:
                await self._drop_kept()
                messenger = self._messenger_factory(cfg, self.mode)
            self._kept, self._messenger_key = None, key
            runtime = build_app(self.project, messenger, cfg, serve=self.mode == SERVE)
            if self.mode == SERVE:
                await runtime.start()
            else:
                await messenger.observe()
        except asyncio.CancelledError:  # stop_runtime() during a slow Discord login: no client task left behind
            await self._close_quietly(messenger)
            raise
        except Exception as exc:  # noqa: BLE001 - shown in the app panel; the app itself stays up
            self._failed([exc])
            await self._close_quietly(messenger)
            return
        self.runtime, self.messenger = runtime, messenger
        self.state, self.error = RUNNING, None
        self.auto_start = True
        self.save_state()
        if self.server is not None:
            self.server.attach(runtime, live=self.mode == SERVE)
        await self.check_runtime()

    def _failed(self, errors: list[Exception]) -> None:
        """Record why the start ended: every error as a problem of the page, their texts as ``error``."""
        texts = [str(exc) if isinstance(exc, SetupError) else _UNEXPECTED.format(kind=type(exc).__name__, detail=exc)
                 for exc in errors]
        self.state, self.error = _ERROR, " ".join(texts)
        self.problems = [{**self._shown(exc, text, AT_START), "blocking": True}
                         for exc, text in zip(errors, texts, strict=True)]
        log.warning("runtime start failed: %s", self.error)

    @staticmethod
    def _shown(exc: BaseException, text: str, stage: str) -> dict[str, Any]:
        found = diagnose(exc)
        return found.describe(stage) if found is not None else describe_unnamed(text, stage)

    def serving(self) -> bool:
        """Whether agents run in this process (a runtime in serve mode)."""
        return self.runtime is not None and self.mode == SERVE

    def discord_token(self) -> str | None:
        """The saved bot token of the project's Discord settings; None without a project or a token."""
        if self.project is None:
            return None
        return load_config(self.project, self.secrets).messenger.discord.token()

    async def fix(self, action: str, run: str | None = None, code: str | None = None) -> dict[str, Any]:
        """Carry out the remedy the operator picked; ``result`` is the sentence the page shows."""
        result = await self.remedies.apply(action, run, code)
        return {"result": result, **self.status()}

    async def check_runtime(self) -> dict[str, Any]:
        """Look for what would fail the first model call of a serving runtime (no Claude Code login) and
        show it as a warning; the runtime keeps running."""
        runtime = self.runtime
        if not self.serving():
            return self.status()
        warning = await login_warning(runtime.cfg, self._programs)
        if self.runtime is runtime:  # not stopped or restarted meanwhile
            self.problems = [{**warning.describe(AT_CHECK), "blocking": False}] if warning is not None else []
        return self.status()

    @staticmethod
    async def _close_quietly(messenger) -> None:
        if messenger is not None:
            try:
                await messenger.close()
            except Exception as exc:  # noqa: BLE001
                log.debug("messenger close after a failed start: %s", exc)

    async def stop_runtime(self) -> dict[str, Any]:
        async with self._lock:
            if self._task is not None and not self._task.done():
                # wait() neither re-raises the start task's own failure (already recorded in self.error by
                # _start) nor swallows a cancellation of *this* task, unlike `await self._task`.
                self._task.cancel()
                await asyncio.wait([self._task])
            self._task = None
            if self.runtime is not None:
                self.state = _STOPPING
                if self.server is not None:
                    self.server.detach()
                runtime, messenger = self.runtime, self.messenger
                self.runtime = self.messenger = None
                try:
                    if self.mode == SERVE:
                        await runtime.stop()
                    await messenger.close()
                except Exception as exc:  # noqa: BLE001
                    log.warning("runtime stop: %s", exc)
                if getattr(messenger, "reusable", False) and self._messenger_key is not None:
                    self._kept = (self._messenger_key, messenger)
            self.state, self.error, self.problems = STOPPED, None, []
        return self.status()

    async def restart_runtime(self) -> dict[str, Any]:
        await self.stop_runtime()
        return await self.start_runtime()

    async def shutdown(self) -> None:
        self.auto_start = self.runtime is not None or self.state == _STARTING
        await self.stop_runtime()
        await self._drop_kept()
        self.save_state()

    # ------------------------------------------------------------------ folders
    @staticmethod
    def browse(path: str | None) -> dict[str, Any]:
        """Directories under ``path`` (the home directory when empty) for the page's folder picker; on
        Windows an empty path lists the drives."""
        if not path:
            base = Path.home()
        else:
            base = Path(path).expanduser()
        if os.name == "nt" and path == "/":
            drives = [f"{c}:\\" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if Path(f"{c}:\\").exists()]
            return {"path": "/", "parent": None, "entries": [{"name": d, "path": d, "git": False} for d in drives]}
        base = _directory(base)
        entries = []
        try:
            children = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            raise ValueError(f"폴더의 내용을 읽을 수 없습니다({base}). {explain_read_failure(exc)}") from exc
        for child in children:
            try:
                listed = not child.name.startswith(".") and child.is_dir()
            except OSError:  # an entry this user may not examine is not offered
                continue
            if listed:
                entries.append({"name": child.name, "path": str(child), "git": is_git_root(child)})
        parent = str(base.parent) if base.parent != base else ("/" if os.name == "nt" else None)
        return {"path": str(base), "parent": parent, "git": is_git_root(base), "entries": entries}

    async def pick_folder(self) -> str | None:
        """The native folder dialog of the pywebview window (None when the app runs in a browser)."""
        if self.window is None:
            return None
        import webview  # the window exists, so the module is importable

        loop = asyncio.get_running_loop()
        start = str(self.project or Path.home())
        result = await loop.run_in_executor(
            None, lambda: self.window.create_file_dialog(webview.FOLDER_DIALOG, directory=start))
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else str(result)

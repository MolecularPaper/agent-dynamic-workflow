"""Command line interface: ``adw init | serve | dashboard | desktop | run | status | resume | cancel | org show | models``."""

from __future__ import annotations

import asyncio
import contextlib
import functools
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import typer
import yaml

from adw.config import DASHBOARD_HOST, DASHBOARD_PORT, AdwConfig
from adw.domain.org import REGISTRY_PATH, OrgRegistry
from adw.domain.seed import default_registry
from adw.errors import SetupError
from adw.project import init_project, is_git_root
from adw.secrets import SecretStore

if TYPE_CHECKING:
    from adw.messaging.base import Messenger

app = typer.Typer(help="Agent Dynamic Workflow", no_args_is_help=True)
org_app = typer.Typer(help="Organization registry")
models_app = typer.Typer(help="Model catalog")
app.add_typer(org_app, name="org")
app.add_typer(models_app, name="models")

ProjectOpt = typer.Option(Path("."), "--project", "-C", help="Target project (git repository root)")


def _config(root: Path) -> AdwConfig:
    """The project configuration, with the secrets saved in the dashboard exported to the environment first
    (they are read from the environment like any other key or token)."""
    SecretStore().export()
    return AdwConfig.load(root)


def _root(project: Path) -> Path:
    root = project.resolve()
    if not is_git_root(root):
        raise typer.BadParameter(f"{root} is not a git repository root")
    return root


def _serving(root: Path):
    """Runtime plus the configured messenger serving user commands (``adw serve``, ``adw run``)."""
    from adw.agents.factory import build_runtime
    from adw.logging_setup import enable_file
    from adw.messaging.factory import build_messenger

    cfg = _config(root)
    enable_file(cfg.log_file(root), cfg.logging.level)
    messenger = build_messenger(cfg, project_root=root)
    runtime = build_runtime(root, messenger, cfg)
    messenger.commands = runtime
    return runtime, messenger


async def _shutdown(runtime) -> None:
    """Stop a serving runtime (final ledger sync, pause timers) and close its messenger."""
    try:
        await runtime.stop()
    finally:
        await runtime.messenger.close()


def _messenger(root: Path):
    """The configured messenger alone, for commands that only read or post messages: they must keep
    working when no LLM key is configured (e.g. to inspect or cancel a run after a key was revoked)."""
    from adw.messaging.factory import build_messenger

    return build_messenger(_config(root), observe_only=True, project_root=root)


@contextlib.asynccontextmanager
async def _observing(root: Path, run_id: str) -> AsyncIterator[Messenger]:
    """An observe-only messenger connected to an existing run, closed on every exit path."""
    messenger = _messenger(root)
    await messenger.observe()
    try:
        await _known_run(messenger, run_id)  # post into the run's existing thread, never into a new one
        yield messenger
    finally:
        await messenger.close()


@contextlib.contextmanager
def _setup_errors_end_the_command() -> Iterator[None]:
    """Configuration and startup problems end a command with one line and exit 1."""
    try:
        yield
    except SetupError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _reports_setup_errors(command):
    """Synchronous commands report configuration problems like ``_run``."""
    @functools.wraps(command)
    def wrapper(*args, **kwargs):
        with _setup_errors_end_the_command():
            return command(*args, **kwargs)
    return wrapper


async def _wait_forever() -> None:
    await asyncio.Event().wait()


async def _start_dashboard(runtime, host: str | None, port: int | None, live: bool):
    """Serve the admin page next to ``runtime``; returns the server so the caller can stop it."""
    from adw.dashboard.server import DashboardServer

    cfg = runtime.cfg.dashboard
    server = DashboardServer(runtime, host=host or cfg.host, port=cfg.port if port is None else port, live=live,
                             token_env=cfg.token_env,
                             allowed_hosts=cfg.allowed_hosts)
    typer.echo(f"dashboard at {await server.start()}")
    return server


async def _known_run(messenger, run_id: str) -> None:
    """Load a run's history and fail with exit 1 when it has no DIRECTIVE: `status` would print "no directive",
    `cancel` would post into a new thread (a fake run) and `resume` would advise cancelling it."""
    from adw.domain.work import RunView

    await messenger.load_run(run_id)
    if RunView(await messenger.history(run_id)).directive is None:
        raise SetupError(f"run {run_id} not found in the messenger")


def _run(coro) -> None:
    """Run a command's coroutine; configuration and startup problems end it with one line and exit 1."""
    with _setup_errors_end_the_command():
        asyncio.run(coro)


@app.callback()
def main(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    from adw.logging_setup import configure_stderr

    configure_stderr(verbose)


@app.command()
def init(project: Path = ProjectOpt) -> None:
    """Create .adw/config.yaml and the default organization registry in the project."""
    root = _root(project)
    for created in init_project(root):
        typer.echo(f"created {created}")
    typer.echo("Edit the config (Discord guild id, providers), commit .adw/, then run `adw serve`.")


@app.command()
def serve(project: Path = ProjectOpt,
          dashboard: bool = typer.Option(False, "--dashboard", help="Also serve the admin page (dashboard.enabled)")) -> None:
    """Connect to Discord and process runs started with /adw run."""
    root = _root(project)

    async def go() -> None:
        runtime, _ = _serving(root)
        await runtime.start()
        server = await _start_dashboard(runtime, None, None, live=True) if dashboard or runtime.cfg.dashboard.enabled else None
        typer.echo(f"ADW is listening on the {runtime.cfg.messenger.type} messenger (Ctrl+C to stop)")
        try:
            await _wait_forever()
        finally:
            if server is not None:
                await server.stop()
            await _shutdown(runtime)

    _run(go())


@app.command()
def dashboard(host: str | None = typer.Option(None, help=f"Bind address (default: dashboard.host, {DASHBOARD_HOST})"),
              port: int | None = typer.Option(None, help=f"Port (default: dashboard.port, {DASHBOARD_PORT})"),
              project: Path = ProjectOpt) -> None:
    """Serve the admin page from the Discord history and git without running agents.

    Works next to a running `adw serve` (which processes the runs) and needs no LLM key. Runs
    started, answered or cancelled here are messenger posts, exactly like the slash commands."""
    root = _root(project)

    async def go() -> None:
        from adw.agents.factory import build_runtime

        cfg = _config(root)
        messenger = _messenger(root)
        runtime = build_runtime(root, messenger, cfg, require_providers=False)
        await messenger.observe()  # observe only (no /adw commands): agents run in `adw serve`
        server = await _start_dashboard(runtime, host, port, live=False)
        typer.echo("Ctrl+C to stop")
        try:
            await _wait_forever()
        finally:
            await server.stop()
            await messenger.close()

    _run(go())


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def desktop(ctx: typer.Context,
            project: Path | None = typer.Option(None, "--project", "-C", help="Git repository to open (default: the last one)"),
            port: int = typer.Option(DASHBOARD_PORT, help="Loopback port (0 = any free port)"),
            browser: bool = typer.Option(False, "--browser", help="Use the system browser instead of a window")) -> None:
    """Run the dashboard as a desktop application: project choice, settings, API keys and the runtime
    are all managed from the page (a window with the `desktop` extra, otherwise the system browser)."""
    from adw.desktop.app import main as desktop_main

    argv = ["--port", str(port)] + (["--project", str(project)] if project else []) + (["--browser"] if browser else [])
    raise typer.Exit(desktop_main(argv + list(ctx.args)))


@app.command()
def run(instruction: str, base: str = typer.Option("main", help="Branch the PR will target"),
        local: bool = typer.Option(False, help="Use an in-process console messenger (development only)"),
        timeout: float = typer.Option(0, help="Seconds to wait for completion (0 = no limit)"),
        dashboard: bool = typer.Option(False, "--dashboard", help="Serve the admin page while the run executes"),
        project: Path = ProjectOpt) -> None:
    """Start a run from the command line; the directive is still posted to the messenger."""
    root = _root(project)

    async def go() -> None:
        if local:
            from adw.agents.factory import build_runtime
            from adw.messaging.envelope_codec import ENVELOPE_FENCE
            from adw.messaging.memory_transport import InMemoryMessenger

            class ConsoleMessenger(InMemoryMessenger):
                async def post(self, env):
                    mid = await super().post(env)
                    typer.echo(self.posts[-1].split(f"\n{ENVELOPE_FENCE}")[0] + "\n")
                    return mid

            runtime = build_runtime(root, ConsoleMessenger(), _config(root))  # saved secrets exported first
        else:
            runtime, _ = _serving(root)
        await runtime.start(auto_resume=False)  # this command's run only
        server = await _start_dashboard(runtime, None, None, live=True) if dashboard else None
        run_id = await runtime.start_run(base, instruction, "cli")
        typer.echo(f"run {run_id} started")
        try:
            await runtime.wait_finished(run_id, timeout or None)
            typer.echo(await runtime.status(run_id))
        finally:
            if server is not None:
                await server.stop()
            await _shutdown(runtime)

    _run(go())


@app.command()
def resume(run_id: str,
           timeout: float = typer.Option(0, help="Seconds to wait for completion (0 = no limit)"),
           project: Path = ProjectOpt) -> None:
    """Continue a run from its Discord history while `adw serve` is NOT running
    (with `adw serve` running use `/adw resume` so a single process handles the run)."""
    from adw.orchestration.context import resume_wait_reason

    root = _root(project)

    async def go() -> None:
        runtime, _ = _serving(root)
        await runtime.start(auto_resume=False)  # the named run only
        try:
            await _known_run(runtime.messenger, run_id)
            count = await runtime.resume(run_id)
            typer.echo(f"re-dispatched {count} pending messages")
            reason = resume_wait_reason(await runtime.view(run_id), count)
            if reason:
                typer.echo(f"not waiting: {reason}")
            else:
                try:
                    await runtime.wait_finished(run_id, timeout or None)
                except TimeoutError:
                    typer.echo(f"still running after {timeout:g}s; `adw serve` continues it")
            typer.echo(await runtime.status(run_id))
        finally:
            await _shutdown(runtime)

    _run(go())


@app.command()
def status(run_id: str, export: Path | None = typer.Option(None, help="Write the status document here"),
           project: Path = ProjectOpt) -> None:
    """Render the status document of a run from the messenger history."""
    root = _root(project)

    async def go() -> None:
        from adw.domain.work import RunView
        from adw.orchestration.status import render_status

        async with _observing(root, run_id) as messenger:
            text = render_status(RunView(await messenger.history(run_id)))
        if export:
            export.write_text(text, encoding="utf-8")
            typer.echo(f"wrote {export}")
        else:
            typer.echo(text)

    _run(go())


@app.command()
def cancel(run_id: str, project: Path = ProjectOpt) -> None:
    """Cancel a run (posts a CANCEL message)."""
    root = _root(project)

    async def go() -> None:
        from adw.domain.address import DIRECTOR, USER
        from adw.domain.envelope import Envelope, MsgType

        async with _observing(root, run_id) as messenger:
            await messenger.post(Envelope(run=run_id, type=MsgType.CANCEL, sender=USER, to=DIRECTOR,
                                          summary="cancelled by user"))
        typer.echo(f"run `{run_id}` cancelled; `adw serve` releases its worktrees")

    _run(go())


@org_app.command("show")
def org_show(ref: str = typer.Option("HEAD", help="Git ref to read the registry from"),
             project: Path = ProjectOpt) -> None:
    """Print the organization chart stored in the registry."""
    root = _root(project)
    from adw.gitops.service import GitService

    async def go() -> None:
        text = await GitService(root, root).read_file(ref, REGISTRY_PATH)
        org = OrgRegistry.from_yaml(text) if text else default_registry()
        typer.echo(org.summary())

    _run(go())


@models_app.command("list")
@_reports_setup_errors
def models_list(project: Path = ProjectOpt) -> None:
    """List catalog models and whether their provider is available."""
    from adw.agents.factory import load_catalog

    root = _root(project)
    cfg = _config(root)
    catalog = load_catalog(cfg, root)
    available = {n for n, p in cfg.models.providers.items() if p.available()}
    for m in sorted(catalog.all(), key=lambda m: -(m.performance_score or 0)):
        flag = "available" if m.provider in available else "no key"
        typer.echo(f"{m.id:28} {m.provider:12} score={m.performance_score!s:5} "
                   f"${m.price_in}/{m.price_out} per MTok  {flag}")


@models_app.command("sync")
@_reports_setup_errors
def models_sync(project: Path = ProjectOpt) -> None:
    """Discover model ids from every available provider and add unknown ones (unscored) to .adw/models.yaml."""
    from adw.agents.factory import build_providers, catalog_file, load_catalog

    root = _root(project)
    cfg = _config(root)
    catalog = load_catalog(cfg, root)
    providers = build_providers(cfg, catalog)
    path = catalog_file(cfg, root)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    data = data if isinstance(data, dict) else {}  # load_catalog above already rejected other shapes
    data["models"] = data.get("models") or []  # the operator may have emptied or dropped the list
    known = {m["id"] for m in data["models"]} | {m.id for m in catalog.all()}

    async def go() -> int:
        added = 0
        for name, provider in providers.items():
            try:
                ids = await provider.list_models()
            except Exception as exc:  # noqa: BLE001
                typer.echo(f"{name}: cannot list models ({exc})")
                continue
            for model_id in ids:
                if model_id not in known:
                    data["models"].append({"id": model_id, "provider": name, "performance_score": None})
                    known.add(model_id)
                    added += 1
        return added

    added = asyncio.run(go())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    typer.echo(f"added {added} models to {path} (set performance_score, prices and context before use)")


@models_app.command("check")
@_reports_setup_errors
def models_check(project: Path = ProjectOpt) -> None:
    """Assign models to the organization and report hierarchy violations."""
    from adw.agents.factory import build_providers, build_router, load_catalog
    from adw.llm.router import NoEligibleModel

    root = _root(project)
    cfg = _config(root)
    catalog = load_catalog(cfg, root)
    available = set(build_providers(cfg, catalog))  # what the runtime gets: a provider whose extra is missing is out
    router = build_router(cfg, catalog, available)
    reg = root / REGISTRY_PATH
    org = OrgRegistry.from_yaml(reg.read_text(encoding="utf-8")) if reg.exists() else default_registry()
    if not available:
        typer.echo("no LLM provider is available: set the API key environment variable of at least one "
                   "provider (Anthropic is required for the Management agents)", err=True)
        raise typer.Exit(1)
    try:
        changes = router.assign(org)
    except NoEligibleModel as exc:
        typer.echo(f"cannot staff the organization with the available providers {sorted(available)}: {exc}",
                   err=True)
        raise typer.Exit(1) from exc
    for change in changes:
        typer.echo(change)
    problems = router.validate_hierarchy(org)
    typer.echo("hierarchy OK" if not problems else "\n".join(problems))


if __name__ == "__main__":  # pragma: no cover
    app()

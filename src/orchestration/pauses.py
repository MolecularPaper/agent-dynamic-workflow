"""Provider pauses: the agents of one provider wait while the other providers keep working.

A plan usage limit (``usage_limit``) or a cooldown after a provider kept failing (``retry``) holds back the
messages of that provider's agents until a time. ``ProviderPauses`` owns the pauses of one runtime: it arms and
lifts them, records them in the run's history, re-arms them from that history after a restart, and re-dispatches
the waiting runs when a pause ends.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.agents.executor import UsageLimitReached
from src.clock import utc_iso
from src.domain.address import LOG, RUNTIME, USER
from src.domain.envelope import Envelope, MsgType, Usage
from src.domain.work import LIMIT_LIFTED, PAUSE_KINDS, RETRY_PAUSE, USAGE_LIMIT_PAUSE, RunView

if TYPE_CHECKING:
    from src.orchestration.runtime import Runtime

log = logging.getLogger(__name__)
RESUME_RETRY_SECONDS = 60.0  # a provider resume that failed to re-dispatch a run is tried again after this
SECONDS_PER_MINUTE = 60
_LIMIT_RESUME_MARGIN = 30.0  # seconds added to the reset time a provider announced for its usage limit
_LIMIT_DEFAULT_WAIT = 300  # seconds a usage-limit pause lasts when the provider named no reset time
_PAUSE_ERROR_CHARS = 500  # of the provider's error kept in the record of a cooldown
_NOTICE_TIME_FORMAT = "%Y-%m-%d %H:%M"  # how a notice to the operator writes the end of a pause (UTC)
_UNKNOWN_PROVIDER = "unknown"  # stands for the provider of a usage limit that could not be determined


@dataclass
class ProviderPause:
    """Messages for agents of ``provider`` wait until ``until`` (epoch seconds): a plan usage limit
    (``usage_limit``) or a cooldown after the provider kept failing (``retry``). Only that provider's
    mailboxes are held back; agents on the other providers keep working."""

    provider: str
    kind: str
    until: float
    attempt: int = 0
    runs: set[str] = field(default_factory=set)  # runs with parked messages
    timer: asyncio.TimerHandle | None = None
    task: asyncio.Task | None = None


class ProviderPauses:
    """The provider pauses of one runtime. A plan usage limit (e.g. the Claude subscription) or a cooldown after
    a provider kept failing holds back the messages of that provider's agents only; the other providers go on."""

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self.active: dict[str, ProviderPause] = {}  # provider -> its pause
        self.limit_resume_margin = _LIMIT_RESUME_MARGIN
        self._retry_attempts: dict[str, int] = {}  # provider -> consecutive cooldowns (reset by a successful turn)

    # ------------------------------------------------------------------ the provider of a message
    async def provider_of(self, env: Envelope) -> str | None:
        """The provider the recipient of ``env`` runs on (its model's provider in the catalog); None when the
        address has no agent or model (the handler reports that itself)."""
        try:
            ctx = await self.rt.context(env.run)
            model = self.rt.spec_for(ctx, env.to).model
            return self.rt.catalog.get(model).provider if model else None
        except Exception:  # noqa: BLE001 - an unknown address, model or run is the handler's error to report
            return None

    def management_provider(self) -> str | None:
        try:
            return self.rt.catalog.get(self.rt.cfg.models.management_model).provider
        except KeyError:
            return None

    async def holds(self, env: Envelope) -> bool:
        """Whether ``env`` has to wait because its recipient's provider is paused. Its run is then recorded as
        waiting for that provider: the message is left unacked and re-dispatched by ``resume_provider``."""
        if not self.active:
            return False
        provider = await self.provider_of(env)
        pause = self.active.get(provider) if provider else None
        if pause is not None and pause.timer is None and pause.until <= time.time():
            del self.active[pause.provider]  # expired with nothing armed to lift it: never a permanent hold
            pause = None
        if pause is None:
            return False
        pause.runs.add(env.run)  # this agent's provider is paused: wait; other providers' mailboxes go on
        return True

    # ------------------------------------------------------------------ pausing
    def pause_at(self, provider: str, until: float, kind: str, attempt: int, run: str) -> ProviderPause:
        """Hold ``provider``'s messages until ``until`` (merged with an existing pause) and arm its timer."""
        pause = self.active.get(provider)
        if pause is None:
            pause = self.active[provider] = ProviderPause(provider=provider, kind=kind, until=until, attempt=attempt)
        else:
            pause.until = max(pause.until, until)
            pause.attempt = max(pause.attempt, attempt)
            if kind == USAGE_LIMIT_PAUSE:
                pause.kind = kind  # a plan limit outranks a cooldown in what the dashboard shows
        pause.runs.add(run)
        if pause.timer is not None:
            pause.timer.cancel()
        delay = max(0.0, pause.until - time.time())
        pause.timer = asyncio.get_running_loop().call_later(delay, self._start_resume, provider)
        return pause

    async def pause_provider(self, env: Envelope, provider: str, until: float, *, kind: str, attempt: int = 0,
                             error: str | None = None, usage: Usage | None = None) -> None:
        """Park ``env`` (left unacked) with every later message of ``provider`` until ``until``, and record the
        pause in the run's history so that a restarted process re-arms the timer (``restore``)."""
        existing = self.active.get(provider)
        first_for_run = existing is None or env.run not in existing.runs
        pause = self.pause_at(provider, until, kind, attempt, env.run)
        resume_at = datetime.fromtimestamp(pause.until, UTC)
        log.warning("%s: provider %s paused until %s (%s)", env.run, provider, resume_at.isoformat(), kind)
        if kind == USAGE_LIMIT_PAUSE:
            if first_for_run or (usage is not None and usage.usd > 0):  # notify once; keep any spend
                await self.rt.send(env.run, MsgType.STATUS, RUNTIME, USER, work_item=env.work_item, usage=usage,
                                   summary=f"Model usage limit reached on provider {provider}; its agents resume "
                                           f"automatically at {resume_at:{_NOTICE_TIME_FORMAT}} UTC.",
                                   payload={"kind": USAGE_LIMIT_PAUSE, "provider": provider,
                                            "resumes_at": resume_at.isoformat()})
            return
        # a cooldown: bookkeeping for the restart path, not a user notice (the ERROR already went to the user)
        await self.rt.send(env.run, MsgType.STATUS, RUNTIME, LOG, work_item=env.work_item,
                           summary=(f"Provider {provider} keeps failing; retry {attempt} at "
                                    f"{resume_at:{_NOTICE_TIME_FORMAT}} UTC."),
                           payload={"kind": RETRY_PAUSE, "provider": provider, "attempt": attempt,
                                    "resumes_at": resume_at.isoformat(), "message_id": env.id,
                                    "error": (error or "")[:_PAUSE_ERROR_CHARS]})

    async def pause_for_usage_limit(self, env: Envelope, exc: UsageLimitReached) -> tuple[str, float]:
        """Park ``env`` and its provider until the reset time the usage limit named (plus the resume margin).
        Returns the provider and the reset time."""
        provider = (exc.provider or await self.provider_of(env) or self.management_provider()
                    or _UNKNOWN_PROVIDER)
        reset = (exc.resets_at if exc.resets_at and exc.resets_at > time.time()
                 else time.time() + _LIMIT_DEFAULT_WAIT)
        await self.pause_provider(env, provider, reset + self.limit_resume_margin, kind=USAGE_LIMIT_PAUSE,
                                  usage=exc.usage)
        return provider, reset

    async def cooldown(self, env: Envelope, exc: Exception) -> None:
        """After a transient failure exhausted the executor's retries: park the provider for the next entry of
        ``workflow.retry_backoff_minutes`` (the attempt counter resets on a successful turn)."""
        schedule = self.rt.cfg.workflow.retry_backoff_minutes
        provider = getattr(exc, "provider", None) or await self.provider_of(env)
        if not schedule or not provider:
            return  # left unacked for /adw resume
        attempt = self._retry_attempts.get(provider, 0) + 1
        self._retry_attempts[provider] = attempt
        delay = schedule[min(attempt, len(schedule)) - 1] * SECONDS_PER_MINUTE
        hint = getattr(exc, "retry_after", None)
        if hint:  # the provider said when it will answer again: never earlier than that
            delay = max(delay, float(hint))
        await self.pause_provider(env, provider, time.time() + delay, kind=RETRY_PAUSE, attempt=attempt,
                                  error=str(exc))

    def turn_succeeded(self, model: str) -> None:
        """A turn on ``model`` returned a result: the cooldown steps of its provider start over."""
        if self._retry_attempts and self.rt.catalog.has(model):
            self._retry_attempts.pop(self.rt.catalog.get(model).provider, None)  # the provider works again

    # ------------------------------------------------------------------ resuming
    def _start_resume(self, provider: str) -> None:
        pause = self.active.get(provider)
        if pause is not None:
            pause.task = asyncio.get_running_loop().create_task(self.resume_provider(provider))

    async def resume_provider(self, provider: str) -> None:
        """End the pause of ``provider`` and re-dispatch the pending messages of the runs that waited for it."""
        pause = self.active.pop(provider, None)
        if pause is None:
            return
        pause.timer = None
        for run in sorted(pause.runs):
            try:
                count = await self.rt.resume_pending(run)
            except asyncio.CancelledError:
                kept = self.pause_at(provider, time.time(), pause.kind, pause.attempt, run)  # stop(): keep the rest
                kept.runs |= {r for r in pause.runs if r >= run}
                if kept.timer is not None:
                    kept.timer.cancel()
                raise
            except Exception as exc:  # noqa: BLE001 - one run's failure must not lose the others' resume
                # The run stays paused (health()) with its messages unacked, and the provider is re-armed with a
                # timer so the re-dispatch is tried again shortly; /adw resume lifts a cooldown at once.
                self.pause_at(provider, time.time() + RESUME_RETRY_SECONDS, pause.kind, pause.attempt, run)
                self.rt.errors.append(f"{run}: re-dispatch after the {provider} pause failed: {exc}")
                log.exception("provider %s resumed: re-dispatch of run %s failed", provider, run)
                continue
            log.info("provider %s resumed: re-dispatched %d messages of run %s", provider, count, run)

    async def lift(self, run: str, *, lift_limit: bool = False) -> None:
        """End the cooldowns ``run`` waits for and, with ``lift_limit``, its usage-limit pauses as well (the lift
        is recorded, so a restart does not arm the old pause again). The other runs that waited for a lifted
        pause are re-dispatched."""
        for provider, pause in list(self.active.items()):
            if run not in pause.runs or not (pause.kind == RETRY_PAUSE or lift_limit):
                continue
            if pause.timer is not None:
                pause.timer.cancel()
            del self.active[provider]
            if pause.kind == USAGE_LIMIT_PAUSE:
                was = datetime.fromtimestamp(pause.until, UTC)
                log.warning("%s: the usage-limit pause of provider %s (until %s) was lifted by the operator",
                            run, provider, was.isoformat())
                for paused in sorted(pause.runs):
                    await self.rt.send(paused, MsgType.STATUS, RUNTIME, USER,
                                       summary=f"The operator lifted the usage-limit pause of provider {provider} "
                                               f"(it was to last until {was:{_NOTICE_TIME_FORMAT}} UTC); its "
                                               "agents go on now.",
                                       payload={"kind": LIMIT_LIFTED, "provider": provider,
                                                "was_until": was.isoformat()})
            for other in sorted(pause.runs - {run}):
                await self.rt.resume_pending(other)

    def forget_run(self, run: str) -> None:
        """Stop waiting for cooldowns on behalf of ``run`` (it was cancelled)."""
        for provider, pause in list(self.active.items()):
            pause.runs.discard(run)
            if not pause.runs and pause.kind == RETRY_PAUSE:  # a cooldown nobody waits for: a new run starts fresh
                if pause.timer is not None:
                    pause.timer.cancel()
                del self.active[provider]

    def restore(self, run: str, view: RunView) -> None:
        """Re-arm the provider pauses a run's history records (``STATUS`` of kind usage_limit or retry) whose
        resume time is still ahead, so a restart does not retry a limited provider at once. A ``retry`` record
        whose message was acked since (the cooldown ended, or the operator lifted it) is spent: not re-armed."""
        now = time.time()
        acked = {m.envelope.id for m in view.messages if m.acked}
        records = [e for e in view.of_type(MsgType.STATUS) if e.sender == RUNTIME]
        # a usage-limit pause the operator lifted (``lift(lift_limit=True)``) is over, whatever time it named
        lifted = {str(e.payload.get("provider")): i for i, e in enumerate(records) if e.payload.get("kind") == LIMIT_LIFTED}
        for i, env in enumerate(records):
            if env.payload.get("kind") not in PAUSE_KINDS:
                continue
            if env.payload["kind"] == RETRY_PAUSE and str(env.payload.get("message_id")) in acked:
                continue
            if env.payload["kind"] == USAGE_LIMIT_PAUSE and \
                    i < lifted.get(str(env.payload.get("provider") or self.management_provider()), -1):
                continue
            try:
                until = datetime.fromisoformat(str(env.payload.get("resumes_at"))).timestamp()
            except (TypeError, ValueError):
                continue
            if until <= now:
                continue
            provider = env.payload.get("provider") or self.management_provider()  # older records: Claude only
            if provider:
                self.pause_at(str(provider), until, str(env.payload["kind"]), int(env.payload.get("attempt") or 0), run)

    # ------------------------------------------------------------------ shutdown and health
    def cancel(self) -> list[asyncio.Task]:
        """Cancel the timers and the resume tasks in progress (the runtime stops). Returns those tasks: the
        caller waits for them to end."""
        for pause in self.active.values():
            if pause.timer is not None:
                pause.timer.cancel()
            if pause.task is not None:
                pause.task.cancel()
        return [p.task for p in self.active.values() if p.task is not None]

    def release_tasks(self) -> None:
        """Drop the references to the resume tasks ``cancel`` returned, once they were waited for."""
        for pause in self.active.values():
            pause.task = None

    def snapshot(self, active_runs: set[str]) -> dict[str, Any]:
        """The pauses as ``Runtime.health`` reports them. ``active_runs`` are the runs with a message queued or
        being handled: a run counts as paused only when nothing of it is."""
        pauses = sorted(self.active.values(), key=lambda p: p.provider)
        limits = [p for p in pauses if p.kind == USAGE_LIMIT_PAUSE]
        return {
            "usage_limits": {p.provider: utc_iso(p.until) for p in limits},
            "usage_limit_until": utc_iso(max(p.until for p in limits)) if limits else None,
            "pauses": [{"provider": p.provider, "kind": p.kind, "until": utc_iso(p.until),
                        "attempt": p.attempt, "runs": sorted(p.runs)} for p in pauses],
            # runs that only wait for a provider (nothing of theirs is queued or running)
            "paused_runs": sorted({r for p in pauses for r in p.runs if r not in active_runs}),
            # run -> when the last provider it waits for comes back (what an operator or a watchdog plans by)
            "paused_until": {run: utc_iso(max(p.until for p in pauses if run in p.runs))
                             for run in sorted({r for p in pauses for r in p.runs})},
        }

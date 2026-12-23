"""Failure policy: what happens to a message whose handler failed.

A failed message is never acked just because it failed. By the kind of failure, ``FailurePolicy`` retries the
message, takes a provider or model out of the routing and moves its agents to another model, leaves the provider
to a cooldown or a usage-limit pause (``pauses.py``), hands a Worker's unfinished work to its Leader, or keeps
the message pending as a dead letter. A failure that ``diagnose`` names as one only the operator can resolve
(an outdated Claude Code, a missing login, a refused key) becomes a dead letter at once, with the diagnosis the
dashboard offers remedies for.
"""

from __future__ import annotations

import copy
import logging
import time
from typing import TYPE_CHECKING, Any

from src.agents.executor import AgentError, ProviderExhausted, ProviderUnavailable, UsageLimitReached
from src.diagnosis import AT_RUN, diagnose
from src.domain.address import KIND_WORKER, LOG, RUNTIME, USER, is_kind
from src.domain.envelope import Envelope, MsgType, StoredMessage
from src.domain.work import HANDLER_ERROR, PROVIDER_ERROR, REASSIGN_STATUS, RunView
from src.gitops.service import GitError
from src.llm.base import SCOPE_MODEL, TransientLLMError
from src.orchestration.pauses import SECONDS_PER_MINUTE

if TYPE_CHECKING:
    from src.orchestration.runtime import Runtime

log = logging.getLogger(__name__)
_RETRY_NOTE_ERROR_CHARS = 400  # of the previous attempt's error quoted to a retried turn
_ORG_NOTE_CHARS = 200  # of the note a model move leaves in the registry history and its commit
# How the operator's summary of a diagnosed failure ends: what the runtime did with the message.
_MOVED_TOLD = "에이전트를 다른 모델({model})로 옮겨 다시 시도합니다."
_STOPPED_TOLD = ("다시 시도해도 결과가 같으므로 자동 재시도를 중단했습니다. 대시보드의 '조치 필요'에서 조치를 "
                 "선택하세요.")
_RETRY_TOLD = "메시지는 대기 상태로 남아 있으며 잠시 뒤 자동으로 다시 시도합니다."
_RESUME_TOLD = "메시지는 대기 상태로 남아 있으며 `/adw resume` 명령으로 다시 시도할 수 있습니다."
_PARTIAL_TOLD = "완료하지 못한 작업을 Leader에게 제출했습니다."
_GAVE_UP_TOLD = ("여러 번 시도했지만 실패하여 자동 재시도를 중단했습니다. 대시보드에서 다시 배달하거나 `/adw resume` "
                 "명령으로 다시 시도할 수 있습니다.")


def retry_note(view: RunView, env: Envelope) -> str | None:
    """What the turns of a retried message are told about the attempt(s) before."""
    failed = view.failures().get(env.id)
    if not failed:
        return None
    error = str(failed["error"])[:_RETRY_NOTE_ERROR_CHARS]
    return (f"This is attempt {failed['attempts'] + 1} at this message. The previous attempt ended without "
            f"a result: {error}\nAnything it changed in your working tree is still "
            "there (uncommitted). Look at the current state first, do only what is still missing, take "
            "fewer steps, and call `submit` well before the step limit. If the work cannot be finished in "
            "this turn, submit what is done and say exactly what is left.")


class FailurePolicy:
    """Decides what happens to the failed messages of one runtime."""

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt

    async def model_of(self, env: Envelope) -> str | None:
        try:
            return self.rt.spec_for(await self.rt.context(env.run), env.to).model
        except Exception:  # noqa: BLE001 - an unknown address or run: nothing to compare
            return None

    async def move_agents(self, run: str, reason: str) -> list[str]:
        """Move the run's agents off blocked models (``ModelRouter.reassign_blocked``), commit the registry and
        record the move. Returns the change log; empty when nothing could move."""
        ctx = await self.rt.context(run)
        changes: list[str] = []
        try:
            # the dry run on a copy is inside the guard too: this is called while a failed handler is being
            # dealt with, and an exception here would skip the report, the retry and the dead letter
            if not self.rt.router.reassign_blocked(copy.deepcopy(ctx.org)):
                return []
            await self.rt.apply_org(ctx, lambda org: changes.extend(self.rt.router.reassign_blocked(org)),
                                    f"models reassigned: {reason}"[:_ORG_NOTE_CHARS])
        except (ValueError, KeyError, GitError) as exc:
            log.warning("%s: agents could not be moved off blocked models: %s", run, exc)
            return []
        await self.rt.send(run, MsgType.STATUS, RUNTIME, LOG,
                           summary=f"Agents moved to other models ({reason}): " + "; ".join(changes),
                           payload={"kind": REASSIGN_STATUS, "reason": reason, "changes": changes})
        return changes

    async def on_usage_limit(self, stored: StoredMessage, exc: UsageLimitReached) -> None:
        """A handler met a plan usage limit: its provider is paused until the limit resets and the message
        waits (unacked). With ``workflow.failover_on_usage_limit`` the provider is taken out of the routing until
        then as well, and the agents that can move to another model go on at once."""
        env = stored.envelope
        provider, reset = await self.rt.provider_pauses.pause_for_usage_limit(env, exc)
        if self.rt.cfg.workflow.failover_on_usage_limit:
            before = await self.model_of(env)
            self.rt.router.block(provider=provider, until=reset)
            if await self.move_agents(env.run, f"usage limit on provider {provider}"):
                if await self.model_of(env) != before:
                    self.rt.redispatch(stored, 0.0)  # this agent moved: its message need not wait
                await self.rt.resume_pending(env.run)  # nor those of the other agents that moved

    async def on_failure(self, stored: StoredMessage, exc: Exception) -> bool:
        """Decide what happens to a message whose handler failed. Returns True when it stays pending (unacked),
        False when it was dealt with and is acked. A failed message is never acked just because it failed: the
        sender is waiting for its answer, and an acked failure stalls the run for good with nothing pending.

        1. The provider or model cannot serve this account at all (``ProviderExhausted``): it is taken out of
           the routing and its agents move to another model; the message is retried at once on the new model.
           An agent that cannot move (the Management agents, or nothing else is eligible) is stopped like 2.
        2. Only the operator can resolve it (``Diagnosis.needs_operator``: an outdated or missing Claude Code,
           a login, a refused key, a model the account cannot use): the message becomes a dead letter at once,
           with the diagnosis. Repeating the call would repeat the failure and, for some, its cost.
        3. The provider keeps failing or named a wait (``TransientLLMError``): a wait of
           ``workflow.failover_after_minutes`` or more blocks the model until then and moves its agents;
           otherwise the provider is parked for the wait it named or for the next cooldown step.
        4. Anything else (the turn limit, a tool loop, a refusal, a failing git command, a bug): a fresh attempt
           after ``workflow.handler_retry_seconds``, ``workflow.max_handler_attempts`` in all. Then a Worker
           hands what it has to its Leader as unfinished work (whatever kept it from delivering), and any
           other message becomes a dead letter: pending, visible, never retried on its own (``redeliver``).

        The summary of a diagnosed failure is written for the operator, in Korean (it is what Discord and the
        run's timeline show); any other failure keeps the error as it was raised."""
        env = stored.envelope
        wf = self.rt.cfg.workflow
        usage = exc.usage if isinstance(exc, AgentError) else None
        found = diagnose(exc)
        shown = found.describe(AT_RUN) if found is not None else None

        async def report(note: str, told: str, **payload: Any) -> None:
            """Post the ERROR record: ``told`` ends the operator's summary of a diagnosed failure, ``note`` the
            summary of any other."""
            summary = (f"{env.to}에서 {env.type} 메시지를 처리하지 못했습니다. {shown['title']}. {shown['cause']} {told}"
                       if shown is not None else f"{env.to} failed while handling {env.type}: {exc}{note}")
            await self.rt.send(env.run, MsgType.ERROR, RUNTIME, USER, work_item=env.work_item, reply_to=env.id,
                               summary=summary, payload={"error": str(exc), **payload}, usage=usage)

        scheduled = bool(wf.retry_backoff_minutes)
        waiting = (" (the message stays pending: retried automatically after a cooldown)"
                   if scheduled else " (the message stays pending: /adw resume retries it)")
        waiting_told = _RETRY_TOLD if scheduled else _RESUME_TOLD
        if isinstance(exc, ProviderExhausted):
            before = await self.model_of(env)
            what = f"model {exc.model}" if exc.scope == SCOPE_MODEL else f"provider {exc.provider}"
            if exc.scope == SCOPE_MODEL:
                self.rt.router.block(model=exc.model)
            else:
                self.rt.router.block(provider=exc.provider)
            await self.move_agents(env.run, f"{what} cannot be used")
            after = await self.model_of(env)
            if after != before:
                await report(f" ({what} was taken out of the routing; {env.to} now runs on {after} and the "
                             "message is retried)", _MOVED_TOLD.format(model=after),
                             kind=PROVIDER_ERROR, retryable=True, moved_to=after)
                self.rt.redispatch(stored, 0.0)
                return True
        if found is not None and found.needs_operator:
            # counted like a failed attempt (HANDLER_ERROR) so that the run's history shows a dead letter
            await report("", _STOPPED_TOLD, kind=HANDLER_ERROR, retryable=False, dead_letter=True,
                         diagnosis=found.record())
            return True
        if isinstance(exc, ProviderUnavailable) or (isinstance(exc, AgentError)
                                                     and isinstance(exc.__cause__, TransientLLMError)):
            hint = getattr(exc, "retry_after", None)
            provider = getattr(exc, "provider", None)
            if (hint and provider and wf.failover_after_minutes
                    and hint >= wf.failover_after_minutes * SECONDS_PER_MINUTE):
                before = await self.model_of(env)
                model = getattr(exc, "model", None)
                if model:
                    self.rt.router.block(model=model, until=time.time() + hint)
                else:
                    self.rt.router.block(provider=provider, until=time.time() + hint)
                await self.move_agents(
                    env.run, f"{model or provider} asked to wait {hint / SECONDS_PER_MINUTE:.0f} minutes")
                after = await self.model_of(env)
                if after != before:
                    await report(f" ({env.to} now runs on {after} and the message is retried)",
                                 _MOVED_TOLD.format(model=after), kind=PROVIDER_ERROR, retryable=True, moved_to=after)
                    self.rt.redispatch(stored, 0.0)
                    return True
            await report(waiting, waiting_told, kind=PROVIDER_ERROR, retryable=True)
            # The provider kept failing (429/5xx): the message is left unacked and the provider parked for the
            # wait it named or for a cooldown step (workflow.retry_backoff_minutes), after which it is
            # re-dispatched; with an empty schedule it waits for `resume`. The run does not stop for good.
            await self.rt.provider_pauses.cooldown(env, exc)
            return True
        attempt = int((await self.rt.view(env.run)).failures().get(env.id, {}).get("attempts", 0)) + 1
        limit = wf.max_handler_attempts
        if attempt < limit:
            await report(f" (attempt {attempt} of {limit}; the message stays pending and is retried)", _RETRY_TOLD,
                         kind=HANDLER_ERROR, retryable=True, attempt=attempt)
            self.rt.redispatch(stored, wf.handler_retry_seconds)
            return True
        if is_kind(env.to, KIND_WORKER) and env.type in (MsgType.TASK, MsgType.REVIEW):
            # A Worker that delivered nothing acceptable in every attempt (out of turns, a submission refused each
            # time, a session that ended without one) hands what it has to its Leader, who decides. A dead letter
            # here would stop the whole run on this one task until the operator redelivers the message.
            try:
                await self.rt.handlers[KIND_WORKER].submit_partial(env, str(exc))
            except Exception:  # noqa: BLE001 - fall through to the dead letter
                log.exception("partial submission of %s for %s failed", env.to, env.id)
            else:
                await report(f" (attempt {attempt} of {limit}; the unfinished work was submitted to the Leader)",
                             _PARTIAL_TOLD, kind=HANDLER_ERROR, retryable=False, attempt=attempt, partial=True)
                return False
        await report(f" (attempt {attempt} of {limit}; it is not retried again: the message stays pending as "
                     "undeliverable until it is redelivered from the dashboard or with `/adw resume`)",
                     _GAVE_UP_TOLD, kind=HANDLER_ERROR, retryable=False, attempt=attempt, dead_letter=True)
        return True

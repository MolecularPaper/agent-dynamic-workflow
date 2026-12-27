"""The state of a run, as the dashboard and the operator's commands name it.

It is derived from the transcript (``RunView``) and, for a run that only waits for a provider, from the pauses
``Runtime.health`` reports.
"""

from __future__ import annotations

from typing import Any

from src.domain.work import BUDGET_QUESTION, RETRY_PAUSE, USAGE_LIMIT_PAUSE, RunView

# Values of a run's ``state``; the page (``dashboard.html``) reads the same strings, and the text of each is in
# the catalogs under ``states``.
_STATE_CANCELLED = "cancelled"
STATE_FINISHED = "finished"
_STATE_WAITING_ANSWER = "waiting_answer"
_STATE_PAUSED_BUDGET = "paused_budget"
_STATE_PAUSED_USAGE_LIMIT = "paused_usage_limit"
_STATE_PAUSED_PROVIDER_RETRY = "paused_provider_retry"
_STATE_STALLED = "stalled"
STATE_BLOCKED = "blocked"
STATE_IN_PROGRESS = "in_progress"
STATE_UNKNOWN = "unknown"  # a run this process has not loaded
_STATE_OF_PAUSE = {USAGE_LIMIT_PAUSE: _STATE_PAUSED_USAGE_LIMIT, RETRY_PAUSE: _STATE_PAUSED_PROVIDER_RETRY}
PROVIDER_PAUSE_STATES = tuple(_STATE_OF_PAUSE.values())
# The states of a run that waits for the operator or for a provider.
WAITING_STATES = (_STATE_WAITING_ANSWER, _STATE_PAUSED_BUDGET, *PROVIDER_PAUSE_STATES)


def provider_pauses(health: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """run -> (provider, pause kind) it waits for (the first pause listing it), for runs with nothing else
    active. ``health`` is the answer of ``Runtime.health``."""
    paused = set(health.get("paused_runs", []))
    found: dict[str, tuple[str, str]] = {}
    for pause in health.get("pauses", []):
        for run in pause.get("runs", []):
            if run in paused:
                found.setdefault(run, (pause["provider"], pause["kind"]))
    for run in paused:
        found.setdefault(run, ("", USAGE_LIMIT_PAUSE))
    return found


def run_state(view: RunView, pause_kind: str | None = None) -> str:
    """One of the states above. ``pause_kind`` is the kind of the provider pause the run waits for, if any
    (``provider_pauses``).

    ``blocked``: the only messages left are dead letters (every attempt failed; the operator redelivers them).
    ``stalled``: the run is not finished and has no unprocessed message at all, so nothing can happen any
    more. A handler posts what follows from a message before that message is acked, so a live run always has
    one pending; this state is a lost message, never a quiet moment."""
    if view.cancelled:
        return _STATE_CANCELLED
    if view.finished:
        return STATE_FINISHED
    questions = view.open_questions()
    if questions:
        return _STATE_PAUSED_BUDGET if questions[-1].payload.get("kind") == BUDGET_QUESTION else _STATE_WAITING_ANSWER
    if pause_kind is not None:
        return _STATE_OF_PAUSE[pause_kind]
    if not view.unacked_actionable():
        return _STATE_STALLED
    if not view.pending():
        return STATE_BLOCKED
    return STATE_IN_PROGRESS

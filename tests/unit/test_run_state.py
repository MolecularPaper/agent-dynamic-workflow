"""The state of a run, as the dashboard and the commands name it (``src/orchestration/run_state.py``)."""

from __future__ import annotations

from src.domain.envelope import Envelope, MsgType, StoredMessage
from src.domain.work import RETRY_PAUSE, USAGE_LIMIT_PAUSE, RunView
from src.orchestration.run_state import provider_pauses, run_state


def _view(*envs: Envelope, acked: bool = False) -> RunView:
    return RunView(StoredMessage(envelope=e, message_id=str(i), acked=acked) for i, e in enumerate(envs))


def _envelope(type_: MsgType, sender: str, to: str, **fields) -> Envelope:
    return Envelope(run="r1", type=type_, sender=sender, to=to, **fields)


def test_run_state_follows_the_transcript():
    d = _envelope(MsgType.DIRECTIVE, "user", "director", payload={"instruction": "build it"})
    assert run_state(_view(d)) == "in_progress"
    q = _envelope(MsgType.QUESTION, "director", "user", reply_to=d.id, summary="which db?",
                  payload={"kind": "clarification", "questions": ["which db?"]})
    assert run_state(_view(d, q)) == "waiting_answer"
    a = _envelope(MsgType.ANSWER, "user", "director", reply_to=q.id, summary="sqlite")
    assert run_state(_view(d, q, a)) == "in_progress"
    assert run_state(_view(d, q, a), USAGE_LIMIT_PAUSE) == "paused_usage_limit"
    assert run_state(_view(d, q, a), RETRY_PAUSE) == "paused_provider_retry"
    assert run_state(_view(d, q, a, acked=True)) == "stalled"
    budget = _envelope(MsgType.QUESTION, "director", "user", summary="more budget?", payload={"kind": "budget"})
    assert run_state(_view(d, q, a, budget)) == "paused_budget"
    assert run_state(_view(d, q, a, budget), USAGE_LIMIT_PAUSE) == "paused_budget"  # a question outranks a pause
    done = _envelope(MsgType.FINAL_REPORT, "director", "user", payload={"pr_url": "https://example/pr/1"})
    assert run_state(_view(d, done)) == "finished"
    cancel = _envelope(MsgType.CANCEL, "user", "director")
    assert run_state(_view(d, done, cancel)) == "cancelled"


def test_a_run_waits_for_the_first_pause_that_lists_it_unless_something_of_it_is_active():
    health = {"paused_runs": ["r1", "r2", "r4"], "pauses": [
        {"provider": "anthropic", "kind": USAGE_LIMIT_PAUSE, "runs": ["r1", "r3"]},
        {"provider": "openai", "kind": RETRY_PAUSE, "runs": ["r1", "r2"]}]}
    assert provider_pauses(health) == {"r1": ("anthropic", USAGE_LIMIT_PAUSE), "r2": ("openai", RETRY_PAUSE),
                                       "r4": ("", USAGE_LIMIT_PAUSE)}
    assert provider_pauses({"live": False}) == {}

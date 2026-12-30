"""How far a run is, as the work item tab and ``/adw status`` show it (``src/orchestration/progress.py``)."""

from __future__ import annotations

from typing import Any

import pytest

from src.domain.envelope import Envelope, MsgType, StoredMessage
from src.domain.work import RunView
from src.i18n import t
from src.orchestration import progress
from src.orchestration.progress import render_progress, run_progress
from src.orchestration.run_state import STATE_IN_PROGRESS

RUN = "r20261227-000000-abcd"
HEAD, MANAGER, LEADER = "div:engineering", "mgr:develop", "ldr:develop/backend"
ALICE, BOB = "wkr:develop/backend/alice", "wkr:develop/backend/bob"


class Ledger:
    """A run's transcript written message by message; every message but the ``pending`` ones is processed."""

    def __init__(self) -> None:
        self.messages: list[StoredMessage] = []
        self.post(MsgType.DIRECTIVE, "user", "director", instruction="# Add a login page", base_branch="main")

    def post(self, type_: MsgType, sender: str, to: str, item: str | None = None, *, pending: bool = False,
             reply_to: str | None = None, summary: str = "", **payload: Any) -> Envelope:
        env = Envelope(run=RUN, type=type_, sender=sender, to=to, work_item=item, reply_to=reply_to, summary=summary,
                       payload=payload)
        self.messages.append(StoredMessage(envelope=env, message_id=env.id, acked=not pending))
        return env

    def dispatch(self, *orders: str) -> None:
        self.post(MsgType.DISPATCH_PLAN, "director", "log",
                  work_orders=[{"id": o, "division": "engineering", "objective": f"Goal of {o}"} for o in orders])

    def departments(self, item: str, *names: str) -> None:
        self.post(MsgType.DIVISION_PLAN, HEAD, "log", item,
                  orders=[{"department": n, "objective": f"Goal of {n}"} for n in names])

    def teams(self, item: str, *names: str, approve: bool = True) -> None:
        plan = self.post(MsgType.PLAN, "pln:develop", MANAGER, item,
                         assignments=[{"team": n, "objective": f"Goal of {n}"} for n in names])
        if approve:
            self.post(MsgType.REVIEW, MANAGER, "pln:develop", item, reply_to=plan.id, verdict="APPROVE", scope="plan")

    def tasks(self, item: str, *ids: str) -> None:
        self.post(MsgType.TEAM_PLAN, LEADER, "log", item,
                  tasks=[{"id": i, "worker": "alice", "instructions": f"Goal of {i}"} for i in ids])

    def issue(self, *items: str) -> None:
        for item in items:
            self.post(MsgType.TASK if item.count("/") == 3 else MsgType.WORK_ORDER, "director", HEAD, item,
                      summary=f"Issued {item}")

    def review(self, verdict: str, *items: str) -> None:
        for item in items:
            self.post(MsgType.REVIEW, "director", HEAD, item, verdict=verdict)

    @property
    def view(self) -> RunView:
        return RunView(self.messages)

    @property
    def percent(self) -> int:
        return run_progress(self.view)["percent"]

    @property
    def todo(self) -> dict[str, tuple[str, int]]:
        return {e["id"]: (e["state"], e["percent"]) for e in run_progress(self.view)["todo"]}


def _to_tasks(ledger: Ledger) -> None:
    """W1 is given out down to the tasks K1 and K2 of its only team."""
    ledger.dispatch("W1", "W2")
    ledger.issue("W1")
    ledger.departments("W1", "develop")
    ledger.issue("W1/develop")
    ledger.teams("W1/develop", "backend")
    ledger.issue("W1/develop/backend")
    ledger.tasks("W1/develop/backend", "K1", "K2")
    ledger.issue("W1/develop/backend/K1", "W1/develop/backend/K2")


def test_a_run_without_a_plan_is_at_zero():
    ledger = Ledger()
    ledger.messages[0].acked = False
    assert run_progress(ledger.view) == {"percent": 0, "todo": [], "report": "planned", "current": [
        {"agent": "director", "activity": "analyze", "work_item": None, "title": "",
         "since": ledger.view.envelopes[0].ts}]}
    assert run_progress(RunView([]))["percent"] == 0


def test_an_item_is_as_far_as_its_children_and_its_own_approval_is_the_rest():
    ledger = Ledger()
    _to_tasks(ledger)
    assert ledger.todo == {"W1": ("active", 0), "W2": ("planned", 0)} and ledger.percent == 0
    ledger.review("APPROVE", "W1/develop/backend/K1")
    assert ledger.todo["W1"] == ("active", 36)  # 0.9 (W1) * 0.9 (develop) * 0.9 (backend) * 1/2 of the tasks
    assert ledger.percent == 16  # 0.9 * 1/2 of the work orders * 0.36
    ledger.review("APPROVE", "W1/develop/backend/K2")
    assert ledger.todo["W1"] == ("active", 73)
    ledger.review("APPROVE", "W1/develop/backend", "W1/develop")
    assert ledger.todo["W1"] == ("active", 90)  # only its own approval is left
    ledger.review("APPROVE", "W1")
    assert ledger.todo["W1"] == ("done", 100) and ledger.percent == 45


def test_the_run_is_complete_with_the_report_and_not_with_the_last_approval():
    ledger = Ledger()
    ledger.dispatch("W1")
    ledger.issue("W1")
    ledger.review("APPROVE", "W1")
    found = run_progress(ledger.view)
    assert (found["percent"], found["report"]) == (90, "active")
    ledger.post(MsgType.FINAL_REPORT, "director", "user", pending=True)
    found = run_progress(ledger.view)
    assert (found["percent"], found["report"], found["current"]) == (100, "done", [])


def test_the_directors_message_after_the_last_approval_is_the_final_check():
    ledger = Ledger()
    ledger.dispatch("W1")
    ledger.issue("W1")
    ledger.post(MsgType.SUBMISSION, HEAD, "director", "W1", pending=True)
    assert run_progress(ledger.view)["current"][0]["activity"] == "review"
    ledger.review("APPROVE", "W1")  # posted before the submission it answers is processed
    assert run_progress(ledger.view)["current"][0]["activity"] == "report"


def test_a_plan_counts_from_its_approval():
    ledger = Ledger()
    ledger.dispatch("W1")
    ledger.issue("W1", "W1/develop", "W1/develop/backend")
    ledger.review("APPROVE", "W1/develop/backend")
    assert ledger.todo["W1"] == ("active", 81)
    ledger.teams("W1/develop", "backend", "web", approve=False)
    assert ledger.todo["W1"] == ("active", 81)
    ledger.teams("W1/develop", "backend", "web")
    assert ledger.todo["W1"] == ("active", 40)  # one of two teams


def test_follow_up_work_orders_join_the_list():
    ledger = Ledger()
    ledger.dispatch("W1")
    ledger.issue("W1")
    ledger.review("APPROVE", "W1")
    ledger.dispatch("W2")
    assert ledger.todo == {"W1": ("done", 100), "W2": ("planned", 0)} and ledger.percent == 45
    assert run_progress(ledger.view)["report"] == "planned"


def test_work_that_comes_back_is_not_done_until_it_is_approved_again():
    ledger = Ledger()
    _to_tasks(ledger)
    ledger.review("APPROVE", "W1/develop/backend/K1", "W1/develop/backend/K2", "W1/develop/backend", "W1/develop")
    ledger.review("FEEDBACK", "W1", "W1/develop", "W1/develop/backend")
    assert ledger.todo["W1"] == ("active", 73)  # both tasks stay done
    ledger.tasks("W1/develop/backend", "K3")
    assert ledger.todo["W1"] == ("active", 49)  # two of three tasks


def test_a_rejected_item_loses_what_was_delivered_below_it():
    """The branch of a rejected item is reset, and its parts are given out again under the same ids."""
    ledger = Ledger()
    _to_tasks(ledger)
    ledger.review("APPROVE", "W1/develop/backend/K1", "W1/develop/backend/K2", "W1/develop/backend")
    ledger.review("REJECT", "W1/develop")
    assert ledger.todo["W1"] == ("active", 0)
    ledger.issue("W1/develop/backend")
    ledger.tasks("W1/develop/backend", "K3")
    ledger.issue("W1/develop/backend/K3")
    ledger.review("APPROVE", "W1/develop/backend/K3")
    assert ledger.todo["W1"] == ("active", 73)  # K1 and K2 are of the discarded attempt


def test_a_work_order_in_progress_lists_its_departments_when_there_are_several():
    ledger = Ledger()
    ledger.dispatch("W1", "W2")
    ledger.issue("W1", "W2")
    ledger.departments("W1", "develop", "qa")
    ledger.departments("W2", "develop")
    ledger.issue("W1/develop")
    todo = run_progress(ledger.view)["todo"]
    assert [(e["id"], e["depth"], e["state"], e["title"]) for e in todo] == [
        ("W1", 1, "active", "Goal of W1"), ("W1/develop", 2, "active", "Goal of develop"),
        ("W1/qa", 2, "planned", "Goal of qa"), ("W2", 1, "active", "Goal of W2")]
    ledger.review("APPROVE", "W1")
    assert list(ledger.todo) == ["W1", "W2"]


def test_the_current_work_names_each_agent_once_with_its_oldest_message():
    ledger = Ledger()
    _to_tasks(ledger)
    first = ledger.post(MsgType.TASK, LEADER, ALICE, "W1/develop/backend/K1", pending=True)
    ledger.post(MsgType.REVIEW, LEADER, ALICE, "W1/develop/backend/K2", pending=True, verdict="FEEDBACK")
    ledger.post(MsgType.REVIEW, LEADER, BOB, "W1/develop/backend/K2", pending=True, verdict="APPROVE")
    ledger.post(MsgType.SUBMISSION, BOB, LEADER, "W1/develop/backend/K2", pending=True)
    ledger.post(MsgType.STATUS, "director", "log", pending=True)
    assert run_progress(ledger.view)["current"] == [
        {"agent": ALICE, "activity": "work", "work_item": "W1/develop/backend/K1", "title": "Goal of K1",
         "since": first.ts},
        {"agent": LEADER, "activity": "review", "work_item": "W1/develop/backend/K2", "title": "Goal of K2",
         "since": ledger.view.envelopes[-2].ts}]


def test_a_cancelled_run_keeps_its_percent_and_has_no_work_in_progress():
    ledger = Ledger()
    ledger.dispatch("W1", "W2")
    ledger.issue("W1", "W2")
    ledger.review("APPROVE", "W1")
    ledger.post(MsgType.TASK, LEADER, ALICE, "W2/develop/backend/K1", pending=True)
    ledger.post(MsgType.CANCEL, "user", "director")
    found = run_progress(ledger.view)
    assert ledger.todo == {"W1": ("done", 100), "W2": ("planned", 0)}
    assert (found["percent"], found["report"], found["current"]) == (45, "planned", [])


def test_a_ledger_without_plans_lists_the_items_that_were_issued():
    ledger = Ledger()
    ledger.issue("W1", "W1/develop")
    ledger.review("APPROVE", "W1/develop")
    entry = run_progress(ledger.view)["todo"]
    assert entry == [{"id": "W1", "title": "Issued W1", "depth": 1, "state": "active", "percent": 90}]


def test_only_the_titles_that_are_shown_are_parsed(monkeypatch: pytest.MonkeyPatch):
    """A run has far more tasks than the entries shown, and the dashboard asks for the progress every 5 seconds."""
    ledger = Ledger()
    _to_tasks(ledger)
    parsed: list[str] = []
    monkeypatch.setattr(progress, "title_of", lambda text: parsed.append(text) or text)
    found = run_progress(ledger.view)
    assert parsed == [entry["title"] for entry in (*found["todo"], *found["current"])] == ["Goal of W1", "Goal of W2"]


def test_the_reply_of_a_command_shows_the_same_progress_as_text():
    ledger = Ledger()
    ledger.dispatch("W1", "W2")
    ledger.issue("W1", "W2")
    ledger.review("APPROVE", "W1")
    ledger.departments("W2", "develop", "qa")
    ledger.post(MsgType.WORK_ORDER, HEAD, MANAGER, "W2/develop", pending=True)
    assert render_progress(ledger.view, STATE_IN_PROGRESS).splitlines() == [
        f"## {t('run.progress.title')} 45% · {t('states.in_progress.label')}",
        "- [x] `W1` Goal of W1 (100%)",
        "- [~] `W2` Goal of W2 (0%)",
        "  - [~] `W2/develop` Goal of develop (0%)",
        "  - [ ] `W2/qa` Goal of qa (0%)",
        f"- [ ] {t('run.progress.report')}",
        f"## {t('run.progress.current')}",
        f"- {t('run.progress.activities.plan')}: Goal of develop (`{MANAGER}`)"]


def test_a_long_list_is_cut_in_the_reply_and_says_how_much_is_left():
    ledger = Ledger()
    ledger.dispatch(*(f"W{i}" for i in range(1, 16)))
    for i in range(1, 8):
        ledger.post(MsgType.TASK, LEADER, f"{ALICE}{i}", f"W{i}/develop/backend/K1", pending=True)
    lines = render_progress(ledger.view, STATE_IN_PROGRESS).splitlines()
    assert lines[12].startswith("- [ ] `W12`") and lines[13] == f"- {t('run.more_messages', count=3)}"
    assert len(lines) == 1 + 12 + 1 + 1 + 1 + 5 + 1 and lines[-1] == f"- {t('run.more_messages', count=2)}"

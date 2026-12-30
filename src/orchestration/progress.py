"""How far a run is: its todo list with the share of each entry that is done, and what its agents work on now.

Everything is derived from the transcript (``RunView``); no model is asked. The plans say which items a run has,
also the ones that are not issued yet, and the latest review of an item says whether it is approved.

An approved item is done. Any other item is as far as its direct children are on average, up to
``_CHILDREN_SHARE``: the rest is its own approval. The run is the parent of the Director's work orders in the same
way, and its own approval is the final report. A run that plans further work in an item that is not approved
therefore does not lose what the other items reached.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from src.domain.address import DIRECTOR
from src.domain.envelope import Envelope, MsgType, Verdict
from src.domain.work import (
    PLAN_SCOPE,
    RunView,
    child_item,
    is_below,
    is_root_item,
    is_state_event,
    parent_item,
    scope_of,
)
from src.i18n import t
from src.markdown import title_of

_TITLE_CHARS = 200  # characters of an objective shown as the title of an item
_CHILDREN_SHARE = 0.9  # how far an item is when every item below it is approved and only its own approval is left
_RUN = ""  # the parent of the Director's work orders in ``_Items``
_REPLY_TITLE_CHARS = 60  # characters of a title in the reply of a command
_REPLY_TODO_ROWS = 12  # entries of the todo list in the reply
_REPLY_CURRENT_ROWS = 5  # entries of the current work in the reply

# States of an entry of the todo list.
_DONE = "done"  # approved
_ACTIVE = "active"  # issued and not approved
_PLANNED = "planned"  # not issued yet, or left behind by a cancelled run
_BOXES = {_DONE: "[x]", _ACTIVE: "[~]", _PLANNED: "[ ]"}

# What an agent does with a message it has not finished: the names of the texts in ``run.progress.activities``.
_ANALYZE = "analyze"
_ORGANIZE = "organize"
_DISPATCH = "dispatch"
_PLAN = "plan"
_WORK = "work"
_REVIEW = "review"
_REVISE = "revise"
_REPORT = "report"
_ACTIVITY_OF = {
    MsgType.DIRECTIVE: _ANALYZE, MsgType.ANSWER: _ANALYZE,
    MsgType.ORG_ASSESS_REQUEST: _ORGANIZE, MsgType.ORG_PROPOSAL: _ORGANIZE,
    MsgType.TEAM_PROPOSAL: _ORGANIZE, MsgType.WORKER_PROPOSAL: _ORGANIZE,
    MsgType.ORG_ASSESSMENT: _DISPATCH, MsgType.WORK_ORDER: _PLAN, MsgType.PLAN_REQUEST: _PLAN, MsgType.PLAN: _PLAN,
    MsgType.TASK: _WORK, MsgType.SUBMISSION: _REVIEW, MsgType.REVIEW: _REVISE,
}
ACTIVITIES = frozenset({*_ACTIVITY_OF.values(), _REPORT})


class _Items:
    """The items of a run in plan order, read in one pass over its messages."""

    def __init__(self, view: RunView) -> None:
        self._texts: dict[str, str] = {}  # item -> the text whose first line is its title
        self.issued: set[str] = set()
        self.approved: set[str] = set()
        self._planned: dict[str, list[str]] = {_RUN: []}  # parent -> its children by the latest plan
        self._given_out: dict[str, list[str]] = {}  # parent -> its children issued since its last REJECT
        for env in view.envelopes:
            self._read(view, env)

    def title(self, item: str) -> str:
        """The title of ``item``, parsed on request: most items of a run are never shown."""
        return title_of(self._texts.get(item, ""))[:_TITLE_CHARS]

    def children(self, item: str) -> list[str]:
        return list(dict.fromkeys([*self._given_out.get(item, []), *self._planned.get(item, [])]))

    def share(self, item: str) -> float:
        """How far ``item`` is, from 0 to 1."""
        if item in self.approved:
            return 1.0
        children = self.children(item)
        return _CHILDREN_SHARE * sum(map(self.share, children)) / len(children) if children else 0.0

    def _plan(self, parent: str, entries: Iterable[tuple[str, str]], *, more: bool = False) -> None:
        names = []
        for name, text in entries:
            item = child_item(parent, name) if parent else name
            names.append(item)
            self._texts[item] = text
        self._planned[parent] = [*self._planned.get(parent, []), *names] if more else names

    def _read(self, view: RunView, env: Envelope) -> None:
        item, payload = env.work_item or _RUN, env.payload
        match env.type:
            case MsgType.DISPATCH_PLAN:  # a follow-up plan adds work orders
                self._plan(_RUN, ((o["id"], o.get("objective", "")) for o in payload.get("work_orders", [])), more=True)
            case MsgType.DIVISION_PLAN:
                self._plan(item, ((o["department"], o.get("objective", "")) for o in payload.get("orders", [])))
            case MsgType.TEAM_PLAN:
                self._plan(item, ((t["id"], t.get("instructions", "")) for t in payload.get("tasks", [])))
            case MsgType.REVIEW if scope_of(env) == PLAN_SCOPE and env.verdict == Verdict.APPROVE:
                plan = view.get(env.reply_to or "")
                if plan is not None:
                    self._plan(item, ((a["team"], a.get("objective", "")) for a in plan.payload.get("assignments", [])))
        if item == _RUN or not is_state_event(env):
            return
        if env.type in (MsgType.WORK_ORDER, MsgType.TASK) and item not in self.issued:
            self.issued.add(item)
            self._texts.setdefault(item, env.summary)
            self._given_out.setdefault(_RUN if is_root_item(item) else parent_item(item), []).append(item)
        if env.verdict == Verdict.APPROVE:
            self.approved.add(item)
        else:
            self.approved.discard(item)
        if env.verdict == Verdict.REJECT:  # the branch is reset: what was delivered below it does not count
            below = {i for i in self.issued if is_below(i, item)}
            self.issued -= below
            self.approved -= below
            for parent in (item, *below):
                self._given_out.pop(parent, None)


def _percent(share: float) -> int:
    return round(share * 100)  # an item that is not approved is at _CHILDREN_SHARE at most, so never at 100


def _todo(view: RunView, items: _Items) -> list[dict[str, Any]]:
    """The Director's work orders. Under one that is in progress, its departments when there are several: a
    single department has the objective of the work order itself."""
    active = set() if view.cancelled else items.issued

    def entry(item: str, depth: int) -> dict[str, Any]:
        state = _DONE if item in items.approved else _ACTIVE if item in active else _PLANNED
        return {"id": item, "title": items.title(item), "depth": depth, "state": state,
                "percent": _percent(items.share(item))}

    rows = []
    for order in items.children(_RUN):
        rows.append(entry(order, 1))
        departments = items.children(order)
        if rows[-1]["state"] == _ACTIVE and len(departments) > 1:
            rows += [entry(department, 2) for department in departments]
    return rows


def _current(view: RunView, items: _Items, reporting: bool) -> list[dict[str, Any]]:
    """What each agent works on: the oldest message it has not finished, as an activity on a work item."""
    rows: dict[str, dict[str, Any]] = {}
    for stored in view.pending():
        env = stored.envelope
        activity = _ACTIVITY_OF.get(env.type)
        if activity is None or env.to in rows or (env.type == MsgType.REVIEW and env.verdict == Verdict.APPROVE):
            continue
        if reporting and env.to == DIRECTOR:
            activity = _REPORT
        rows[env.to] = {"agent": env.to, "activity": activity, "work_item": env.work_item,
                        "title": items.title(env.work_item or _RUN), "since": env.ts}
    return list(rows.values())


def run_progress(view: RunView) -> dict[str, Any]:
    """``percent`` of the run, its ``todo`` list, the state of the ``report`` that ends it, and the ``current``
    work of its agents."""
    items = _Items(view)
    orders = items.children(_RUN)
    reporting = bool(orders) and items.approved.issuperset(orders) and not view.finished and not view.cancelled
    return {
        "percent": 100 if view.finished else _percent(items.share(_RUN)),
        "todo": _todo(view, items),
        "report": _DONE if view.finished else _ACTIVE if reporting else _PLANNED,
        "current": [] if view.finished or view.cancelled else _current(view, items, reporting),
    }


def _limited(rows: list[str], count: int) -> list[str]:
    """The first ``count`` rows and, in place of the others, how many they are, as an item of the same list."""
    left = len(rows) - count
    return rows if left <= 0 else [*rows[:count], f"- {t('run.more_messages', count=left)}"]


def _todo_row(entry: dict[str, Any]) -> str:
    title = entry["title"][:_REPLY_TITLE_CHARS]
    return f"{'  ' * (entry['depth'] - 1)}- {_BOXES[entry['state']]} `{entry['id']}` {title} ({entry['percent']}%)"


def _current_row(entry: dict[str, Any]) -> str:
    activity = t("run.progress.activities." + entry["activity"])
    title = entry["title"][:_REPLY_TITLE_CHARS]
    return f"- {activity}{f': {title}' if title else ''} (`{entry['agent']}`)"


def render_progress(view: RunView, state: str) -> str:
    """The progress as the reply of a command shows it. ``state`` is the state of the run (``run_state``)."""
    progress = run_progress(view)
    lines = [f"## {t('run.progress.title')} {progress['percent']}% · {t(f'states.{state}.label')}",
             *_limited([_todo_row(e) for e in progress["todo"]], _REPLY_TODO_ROWS),
             f"- {_BOXES[progress['report']]} {t('run.progress.report')}"]
    if progress["current"]:
        lines += [f"## {t('run.progress.current')}",
                  *_limited([_current_row(e) for e in progress["current"]], _REPLY_CURRENT_ROWS)]
    return "\n".join(lines)

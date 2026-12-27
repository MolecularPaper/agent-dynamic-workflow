"""Read models of the admin dashboard: JSON-able views derived from the messenger transcript
(``RunView``), the organization registry, the model catalog, the configuration and the repository's branches.

Nothing here talks to the network or keeps state; the route handlers (``routes_pages.py``,
``routes_actions.py``) collect the inputs.
"""

from __future__ import annotations

import math
from typing import Any

from src.config import AdwConfig
from src.diagnosis import AT_NEW_RUN, Diagnosis, describe_record
from src.domain.address import USER
from src.domain.envelope import Envelope, MsgType, Verdict
from src.domain.org import AgentSpec, OrgRegistry
from src.domain.work import (
    BUDGET_QUESTION,
    CLARIFICATION_QUESTION,
    RETRY_PAUSE,
    USAGE_LIMIT_PAUSE,
    RunView,
    depth,
)
from src.gitops import naming
from src.i18n import t
from src.llm.catalog import ModelCatalog
from src.llm.router import ModelRouter, NoEligibleModel
from src.markdown import render_html, title_of
from src.orchestration.status import render_status
from src.problems import REPO_WITHOUT_COMMIT

SUMMARY_CHARS = 500  # characters of a summary or a run's title shown in a row
_PERSONA_CHARS = 200  # characters of an agent's persona shown in the organization tree
_STATUS_NOTES = 20  # newest STATUS records listed on a run's page
MESSAGE_LIMIT = 200  # newest messages in a run's detail, unless the request asks for fewer
MESSAGE_PAGE_SIZE = 20  # messages on a page of the message list, unless the request names a size
MESSAGE_PAGE_MAX = 100  # largest size of that page
_ORG_CHANGES = 30  # newest entries of the organization's change history shown with the tree

# Values of a run's ``state``; the page (``dashboard.html``) reads the same strings.
_STATE_CANCELLED = "cancelled"
STATE_FINISHED = "finished"
_STATE_WAITING_ANSWER = "waiting_answer"
_STATE_PAUSED_BUDGET = "paused_budget"
_STATE_PAUSED_USAGE_LIMIT = "paused_usage_limit"
_STATE_PAUSED_PROVIDER_RETRY = "paused_provider_retry"
_STATE_STALLED = "stalled"
_STATE_BLOCKED = "blocked"
STATE_IN_PROGRESS = "in_progress"
_STATE_UNKNOWN = "unknown"  # a run this process has not loaded
_PROVIDER_PAUSE_STATES = (_STATE_PAUSED_USAGE_LIMIT, _STATE_PAUSED_PROVIDER_RETRY)
# The states of a run that waits for the operator or for a provider.
WAITING_STATES = (_STATE_WAITING_ANSWER, _STATE_PAUSED_BUDGET, *_PROVIDER_PAUSE_STATES)
# The states in which stopped work is what the operator attends to first (a question or a pause outranks it).
_ACTION_STATES = (_STATE_BLOCKED, STATE_IN_PROGRESS)
_FAILURE_KEYS = ("attempts", "error")  # of a failure, shown with its dead letter


def open_questions(view: RunView) -> list[Envelope]:
    return view.open_questions()


def run_state(view: RunView, paused_for_limit: bool = False) -> str:
    """cancelled | finished | waiting_answer | paused_budget | paused_usage_limit | blocked | stalled |
    in_progress.

    ``blocked``: the only messages left are dead letters (every attempt failed; the operator redelivers them).
    ``stalled``: the run is not finished and has no unprocessed message at all, so nothing can happen any
    more. A handler posts what follows from a message before that message is acked, so a live run always has
    one pending; this state is a lost message, never a quiet moment."""
    if view.cancelled:
        return _STATE_CANCELLED
    if view.finished:
        return STATE_FINISHED
    questions = open_questions(view)
    if questions:
        return _STATE_PAUSED_BUDGET if questions[-1].payload.get("kind") == BUDGET_QUESTION else _STATE_WAITING_ANSWER
    if paused_for_limit:
        return _STATE_PAUSED_USAGE_LIMIT
    if not view.unacked_actionable():
        return _STATE_STALLED
    if not view.pending():
        return _STATE_BLOCKED
    return STATE_IN_PROGRESS


def envelope_row(env: Envelope) -> dict[str, Any]:
    return {
        "id": env.id, "ts": env.ts, "type": env.type.value, "sender": env.sender, "to": env.to,
        "work_item": env.work_item, "reply_to": env.reply_to, "branch": env.branch,
        "verdict": env.payload.get("verdict"), "summary": env.summary[:SUMMARY_CHARS],
        "usage": env.usage.model_dump() if env.usage else None,
    }


def _dead_letters(view: RunView) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The run's dead letters as the page shows them: ``(problems, rows)``.

    A dead letter that stopped for a diagnosed problem belongs to the entry of that problem: what it is, why,
    the remedies the operator may choose and the ``messages`` it stopped (one entry for every message that
    stopped for the same reason). ``rows`` are the dead letters without a diagnosis."""
    failures = view.failures()
    problems: dict[tuple[str, str], dict[str, Any]] = {}
    rows = []
    for stored in view.dead_letters():
        failure = failures.get(stored.envelope.id, {})
        row = {**envelope_row(stored.envelope), **{k: v for k, v in failure.items() if k in _FAILURE_KEYS}}
        shown = describe_record(failure.get("diagnosis"), str(failure.get("error", "")))
        if shown is None:
            rows.append(row)
        else:
            problems.setdefault((shown["code"], shown["cause"]), {**shown, "messages": []})["messages"].append(row)
    return list(problems.values()), rows


def work_items(view: RunView) -> list[dict[str, Any]]:
    """Every issued work item in issue order with its latest state, as the status document lists them."""
    rows: list[dict[str, Any]] = []
    states = view.latest_states()
    for env in view.issued_items():
        wi = env.work_item
        assert wi is not None
        state = states.get(wi)
        rows.append({
            "id": wi, "depth": depth(wi), "owner": env.to, "issued_at": env.ts, "branch": env.branch,
            "state": state.type.value if state else None,
            "verdict": state.payload.get("verdict") if state else None,
            "approved": state is not None and state.type == MsgType.REVIEW and state.verdict == Verdict.APPROVE,
            "updated_at": state.ts if state else env.ts,
        })
    return rows


def usage_by_agent(view: RunView) -> list[dict[str, Any]]:
    """Spend per sender, highest first (only envelopes that carry usage: one per model turn)."""
    totals: dict[str, dict[str, Any]] = {}
    for env in view.envelopes:
        if env.usage is None:
            continue
        row = totals.setdefault(env.sender, {"agent": env.sender, "turns": 0, "input_tokens": 0,
                                             "output_tokens": 0, "usd": 0.0, "models": []})
        row["turns"] += 1
        row["input_tokens"] += env.usage.input_tokens
        row["output_tokens"] += env.usage.output_tokens
        row["usd"] = round(row["usd"] + env.usage.usd, 6)
        if env.usage.model and env.usage.model not in row["models"]:
            row["models"].append(env.usage.model)
    return sorted(totals.values(), key=lambda r: (-r["usd"], r["agent"]))


def _instruction(view: RunView) -> str:
    """What the operator asked of the run, as written (Markdown); ``""`` for a run without a DIRECTIVE."""
    directive = view.directive
    return str(directive.payload.get("instruction", "")) if directive is not None else ""


def run_summary(run: str, view: RunView, *, paused_for_limit: bool = False, paused_provider: str | None = None,
                paused_kind: str = USAGE_LIMIT_PAUSE, items: list[dict[str, Any]] | None = None,
                paused_until: str | None = None,
                dead: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """One row of the runs table. A run this process has not loaded has only ``loaded: false``.

    ``paused_for_limit`` says the run only waits for a provider: a plan's usage limit (``paused_usage_limit``)
    or, with ``paused_kind="retry"``, the cooldown after a provider kept failing (``paused_provider_retry``).
    ``action_needed`` says that every stopped message of the run stopped for a diagnosed problem, so the run
    waits for a remedy the operator chooses and not for the repair of an unknown fault."""
    directive = view.directive
    if directive is None:
        return {"run": run, "loaded": False, "state": _STATE_UNKNOWN, "messages": len(view.envelopes)}
    usage = view.total_usage()
    items = work_items(view) if items is None else items
    report = view.last(MsgType.FINAL_REPORT)
    questions = open_questions(view)
    state = run_state(view, paused_for_limit)
    if state == _STATE_PAUSED_USAGE_LIMIT and paused_kind == RETRY_PAUSE:
        state = _STATE_PAUSED_PROVIDER_RETRY
    problems, undiagnosed = _dead_letters(view) if dead is None else dead
    return {
        "run": run, "loaded": True, "state": state,
        "action_needed": state in _ACTION_STATES and bool(problems) and not undiagnosed,
        # named only while the pause is what the run waits for (an open question outranks it in run_state)
        "paused_provider": paused_provider if state in _PROVIDER_PAUSE_STATES else None,
        # when the provider the run waits for comes back (ISO, UTC): what an operator or a watchdog plans by
        "paused_until": paused_until if state in _PROVIDER_PAUSE_STATES else None,
        "dead_letters": len(view.dead_letters()), "pending_messages": len(view.pending()),
        "title": title_of(_instruction(view))[:SUMMARY_CHARS],
        "base_branch": directive.payload.get("base_branch"),
        "requested_by": directive.payload.get("requested_by"),
        "started_at": directive.ts, "updated_at": view.envelopes[-1].ts,
        "messages": len(view.envelopes),
        "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens, "cost_usd": usage.usd,
        # the part of the cost spent on a subscription login: an estimate the run budget does not count
        "subscription_usd": usage.subscription_usd,
        "budget_increase_usd": view.approved_budget_increase(),
        "errors": sum(1 for e in view.of_type(MsgType.ERROR) if e.to == USER),
        "escalations": len(view.of_type(MsgType.ESCALATION)),
        "work_items": {"total": len(items), "approved": sum(1 for i in items if i["approved"])},
        "open_question": ({**envelope_row(questions[-1]),
                           "kind": questions[-1].payload.get("kind", CLARIFICATION_QUESTION)} if questions else None),
        "pr_url": report.payload.get("pr_url") if report else None,
        "checks_passed": report.payload.get("checks_passed") if report else None,
        "unresolved_work_orders": report.payload.get("unresolved_work_orders", []) if report else [],
        "forced_approvals": sum(1 for e in view.of_type(MsgType.REVIEW) if e.payload.get("forced")),
        "arbitrations": len(view.of_type(MsgType.ARBITRATION)),
    }


def run_detail(run: str, view: RunView, *, branches: list[dict[str, Any]], org_summary: str | None,
               paused_for_limit: bool = False, paused_provider: str | None = None, paused_kind: str = USAGE_LIMIT_PAUSE,
               message_limit: int = MESSAGE_LIMIT, paused_until: str | None = None) -> dict[str, Any]:
    items = work_items(view) if view.directive is not None else []
    problems, undiagnosed = _dead_letters(view)
    detail = run_summary(run, view, paused_for_limit=paused_for_limit, paused_provider=paused_provider,
                         paused_kind=paused_kind, items=items, paused_until=paused_until, dead=(problems, undiagnosed))
    if not detail["loaded"]:
        return detail
    report = view.last(MsgType.FINAL_REPORT)
    answered = {q.id: bool(view.replies_to(q.id)) for q in view.of_type(MsgType.QUESTION)}
    detail.update({
        "instruction_html": render_html(_instruction(view)),
        "work_item_rows": items,
        "usage_by_agent": usage_by_agent(view),
        "questions": [{**envelope_row(q), "answered": answered[q.id], "kind": q.payload.get("kind", CLARIFICATION_QUESTION)}
                      for q in view.of_type(MsgType.QUESTION)],
        "escalations": [envelope_row(e) for e in view.of_type(MsgType.ESCALATION)],
        "arbitration_rows": [{**envelope_row(e), "decision": e.payload.get("decision"),
                              "reviewer": e.payload.get("reviewer")} for e in view.of_type(MsgType.ARBITRATION)],
        "problems": problems,  # the dead letters that stopped for a diagnosed problem, by problem
        "dead_letter_rows": undiagnosed,
        "status_notes": [envelope_row(e) for e in view.of_type(MsgType.STATUS)[-_STATUS_NOTES:]],
        "error_rows": [envelope_row(e) for e in view.of_type(MsgType.ERROR)],
        "final_report": ({k: report.payload.get(k) for k in ("title", "summary", "details", "risks", "checks",
                                                              "checks_passed", "unresolved_work_orders",
                                                              "pr_url", "delivery_error")} if report else None),
        "message_count": len(view.envelopes),
        "messages": [envelope_row(e) for e in view.envelopes[-message_limit:]] if message_limit else [],
        "branches": branches,
        "status_markdown": render_status(view),
        "org_summary": org_summary,
    })
    return detail


def _mentions(env: Envelope, needle: str) -> bool:
    """Whether a message contains ``needle`` (lowercase) in what its row shows."""
    return any(needle in part.lower() for part in (env.summary[:SUMMARY_CHARS], env.sender, env.to, env.work_item or ""))


def message_page(view: RunView, *, page: int = 1, size: int = MESSAGE_PAGE_SIZE, kind: str = "",
                 text: str = "") -> dict[str, Any]:
    """One page of a run's messages, newest first. ``kind`` (a message type) and ``text`` narrow the list:
    ``matched`` counts the messages left, ``total`` all of them. A page past the last one is the last one."""
    needle = text.lower()
    found = [e for e in view.envelopes if (not kind or e.type.value == kind) and (not needle or _mentions(e, needle))]
    pages = max(1, math.ceil(len(found) / size))
    page = min(page, pages)
    end = len(found) - (page - 1) * size
    return {
        "total": len(view.envelopes), "matched": len(found), "page": page, "pages": pages, "size": size,
        "types": sorted({e.type.value for e in view.envelopes}),
        "messages": [envelope_row(e) for e in reversed(found[max(0, end - size):end])],
    }


def new_run(branches: list[str], current: str | None, *, has_commits: bool) -> dict[str, Any]:
    """What the dialog of a new run is drawn from: the ``branches`` a run can start from (the runtime's own
    are left out), the one chosen at first (the branch that is checked out, when it is one of them) and the
    ``problem`` that keeps any run from starting (a repository without a commit)."""
    offered = [b for b in branches if not b.startswith(naming.BRANCH_NAMESPACE)]
    chosen = current if current in offered else (offered[0] if offered else None)
    problem = None if has_commits else Diagnosis(REPO_WITHOUT_COMMIT).describe(AT_NEW_RUN)
    return {"branches": offered, "base_branch": chosen, "problem": problem}


def _agent_row(spec: AgentSpec, catalog: ModelCatalog) -> dict[str, Any]:
    score = catalog.score(spec.model) if spec.model and catalog.has(spec.model) else None
    return {"id": spec.id, "role": spec.role.value, "name": spec.name, "model": spec.model, "score": score,
            "quality": spec.requirement.quality, "domain": spec.requirement.domain, "persona": spec.persona[:_PERSONA_CHARS]}


def org_tree(org: OrgRegistry, catalog: ModelCatalog) -> dict[str, Any]:
    divisions = []
    for div in org.divisions:
        divisions.append({
            "id": div.id, "name": div.name, "specialty": div.specialty, "head": org.division_head(div.id),
            "agent": _agent_row(div.agent, catalog) if div.agent else None,
            "departments": [{
                "id": dept.id, "name": dept.name, "specialty": dept.specialty,
                "manager": _agent_row(dept.manager, catalog), "planner": _agent_row(dept.planner, catalog),
                "teams": [{
                    "id": team.id, "name": team.name, "specialty": team.specialty,
                    "leader": _agent_row(team.leader, catalog),
                    "workers": [_agent_row(w, catalog) for w in team.workers],
                } for team in dept.teams],
            } for dept in org.departments_of(div.id)],
        })
    return {"version": org.version, "divisions": divisions, "history": org.history[-_ORG_CHANGES:],
            "agents": len(org.all_agents())}


def catalog_rows(catalog: ModelCatalog, available: set[str]) -> list[dict[str, Any]]:
    rows = []
    for m in catalog.all():
        rows.append({"id": m.id, "provider": m.provider, "available": m.provider in available,
                     "score": m.performance_score, "price_in": m.price_in, "price_out": m.price_out,
                     "context": m.context, "tool_calling": m.tool_calling, "vision": m.vision,
                     "supports_effort": m.supports_effort, "domains": list(m.domains)})
    return sorted(rows, key=lambda r: (-(r["score"] or 0), r["id"]))


def model_check(router: ModelRouter, org: OrgRegistry) -> dict[str, Any]:
    """Whether ``router`` can staff ``org``: the assignments it makes (``changes``) and the hierarchy violations
    left after them (``problems``). ``error`` says why nothing could be assigned; ``ok`` is true without an error
    or a problem. ``org`` is modified in place, so the caller passes a registry it does not keep."""
    available = sorted(router.available)
    changes: list[str] = []
    problems: list[str] = []
    error = None
    if not available:
        error = t("errors.models.no_providers")
    else:
        try:
            changes = router.assign(org)
        except NoEligibleModel as exc:
            error = t("errors.models.cannot_staff", providers=", ".join(available), reason=exc)
        else:
            problems = router.validate_hierarchy(org)
    return {"available": available, "changes": changes, "problems": problems, "error": error,
            "ok": error is None and not problems}


def config_summary(cfg: AdwConfig) -> dict[str, Any]:
    """The configuration without anything secret (keys and tokens are never in the config anyway;
    the environment variable *names* are shown so the operator can tell what is missing)."""
    return {
        "project": cfg.project,
        "messenger": {"type": cfg.messenger.type, **cfg.messenger.discord.model_dump()},
        "models": {"management_model": cfg.models.management_model,
                   "management_effort": cfg.models.management_effort, "strategy": cfg.models.strategy,
                   "catalog_path": cfg.models.catalog_path,
                   "providers": [{"name": n, "kind": p.kind, "api_key_env": p.api_key_env, "base_url": p.base_url,
                                  "available": p.available()} for n, p in cfg.models.providers.items()]},
        "workflow": cfg.workflow.model_dump(),
        "git": cfg.git.model_dump(),
        "tools": cfg.tools.model_dump(),
        "rules": cfg.rules.model_dump(),
    }

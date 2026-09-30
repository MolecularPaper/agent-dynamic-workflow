"""Render the workflow status document from the messenger transcript."""

from __future__ import annotations

from adw.domain.envelope import MsgType
from adw.domain.work import RunView, depth


def render_status(view: RunView) -> str:
    directive = view.directive
    if directive is None:
        return "no directive"
    run = directive.run
    usage = view.total_usage()
    lines = [
        f"# ADW run `{run}`",
        f"- Base branch: `{directive.payload.get('base_branch')}`",
        f"- Directive: {directive.payload.get('instruction', '')[:500]}",
        f"- Messages: {len(view.envelopes)} · Tokens in/out: {usage.input_tokens}/{usage.output_tokens} · "
        f"Cost: ${usage.usd:.4f}",
        f"- State: {'cancelled' if view.cancelled else 'finished' if view.finished else 'in progress'}",
        "",
        "## Work items",
    ]
    items: list[str] = []
    seen: set[str] = set()
    for env in view.envelopes:
        if env.work_item and env.work_item not in seen and env.type in (MsgType.WORK_ORDER, MsgType.TASK):
            items.append(env.work_item)
            seen.add(env.work_item)
    states = view.latest_states()  # one pass instead of a scan per item
    for wi in items:
        state = states.get(wi)
        label = "?"
        if state is not None:
            label = state.type.value + (f" {state.payload.get('verdict')}" if state.type == MsgType.REVIEW else "")
        lines.append(f"{'  ' * (depth(wi) - 1)}- `{wi}` → {label}")
    notes = [e for e in view.envelopes if e.type == MsgType.STATUS]
    if notes:
        lines += ["", "## Director notes"] + [f"- {n.ts}: {n.summary}" for n in notes[-10:]]
    escalations = view.of_type(MsgType.ESCALATION)
    if escalations:
        lines += ["", "## Escalations"] + [f"- `{e.work_item}` {e.summary}" for e in escalations]
    report = view.last(MsgType.FINAL_REPORT)
    if report:
        lines += ["", "## Final report", report.summary]
    return "\n".join(lines)

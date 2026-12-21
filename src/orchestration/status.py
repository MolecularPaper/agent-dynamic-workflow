"""Render the workflow status document from the messenger transcript."""

from __future__ import annotations

from src.domain.envelope import MsgType
from src.domain.work import RunView, depth
from src.markdown import title_of

_DIRECTIVE_CHARS = 500  # characters of the directive's title the document quotes
_RECENT_NOTES = 10  # newest STATUS records the document lists


def render_status(view: RunView) -> str:
    directive = view.directive
    if directive is None:
        return "no directive"
    run = directive.run
    usage = view.total_usage()
    lines = [
        f"# ADW run `{run}`",
        f"- Base branch: `{directive.payload.get('base_branch')}`",
        # one line: the instruction is Markdown, and its headings and lists would mix with this document's own
        f"- Directive: {title_of(str(directive.payload.get('instruction', '')))[:_DIRECTIVE_CHARS]}",
        f"- Messages: {len(view.envelopes)} · Tokens in/out: {usage.input_tokens}/{usage.output_tokens} · "
        f"Cost: ${usage.usd:.4f}",
        f"- State: {'cancelled' if view.cancelled else 'finished' if view.finished else 'in progress'}",
        "",
        "## Work items",
    ]
    states = view.latest_states()  # one pass instead of a scan per item
    for env in view.issued_items():
        wi = env.work_item or ""
        state = states.get(wi)
        label = "?"
        if state is not None:
            label = state.type.value + (f" {state.payload.get('verdict')}" if state.type == MsgType.REVIEW else "")
        lines.append(f"{'  ' * (depth(wi) - 1)}- `{wi}` → {label}")
    notes = [e for e in view.envelopes if e.type == MsgType.STATUS]
    if notes:
        lines += ["", "## Director notes"] + [f"- {n.ts}: {n.summary}" for n in notes[-_RECENT_NOTES:]]
    escalations = view.of_type(MsgType.ESCALATION)
    if escalations:
        lines += ["", "## Escalations"] + [f"- `{e.work_item}` {e.summary}" for e in escalations]
    report = view.last(MsgType.FINAL_REPORT)
    if report:
        lines += ["", "## Final report", report.summary]
    return "\n".join(lines)

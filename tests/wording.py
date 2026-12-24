"""The wording rule of a tooltip of the dashboard, as the tests check it: short sentences in the polite form, one
to a line, that each say one thing, and no brackets."""

from __future__ import annotations

import re

TOOLTIP_MAX_CHARS = 40  # of a sentence of a tooltip
TOOLTIP_MAX_SENTENCES = 2  # what the element is or does, then a value or what the operator does about it
_SENTENCE_END = re.compile(r"[.?!](?=\s|$)")  # not the dot inside a file name, an address or a number
_POLITE_ENDINGS = ("니다.", "세요.")
_BRACKETS = re.compile(r"[()]")  # "sentence. (value)", "the time(minutes)"
_NAMED_VALUE = re.compile(r"(- )?[^:]+: \S.*")  # "예: 4g", "- none: 차단", "저장 위치: /p/.adw/config.yaml"


def tooltip_faults(text: str, *, facts: bool = False) -> list[str]:
    """Why ``text`` breaks the rule; empty when it keeps it. A tooltip has one sentence to a line and at most
    ``TOOLTIP_MAX_SENTENCES`` of them. A sentence says one thing: it ends in a polite ending, joins no clauses
    or items with a comma, is at most ``TOOLTIP_MAX_CHARS`` characters long and has no brackets. A value the
    reader needs (what is used when the field is empty, what 0 means, a unit, how long ago) is no note in
    brackets: it is the second sentence, or a line that names it ("예: 4g", "- none: 차단"). With ``facts``
    every line that is no sentence (an address, counts) is left out, and a tooltip of such lines alone keeps
    the rule."""
    rows = text.split("\n")
    lines = [row for row in rows if _SENTENCE_END.search(row) or not (facts or _NAMED_VALUE.fullmatch(row))]
    if not lines:
        return [] if facts else ["has no sentence"]
    faults = []
    if any(len(_SENTENCE_END.findall(line)) != 1 for line in lines):
        faults.append("is not one sentence to a line")
    if any(map(_BRACKETS.search, lines)):
        faults.append("has brackets")
    if len(lines) > TOOLTIP_MAX_SENTENCES:
        faults.append(f"has more than {TOOLTIP_MAX_SENTENCES} sentences")
    if not all(line.endswith(_POLITE_ENDINGS) for line in lines):
        faults.append("does not end in the polite form")
    if any("," in line for line in lines):
        faults.append("has a comma")
    if any(len(line) > TOOLTIP_MAX_CHARS for line in lines):
        faults.append(f"is longer than {TOOLTIP_MAX_CHARS} characters")
    return faults

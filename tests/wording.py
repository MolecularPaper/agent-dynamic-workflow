"""The wording rule of a tooltip of the dashboard, as the tests check it: short sentences in the polite form, one
to a line, that each say one thing."""

from __future__ import annotations

import re

TOOLTIP_MAX_CHARS = 40  # of a sentence of a tooltip
TOOLTIP_NOTE_MAX_CHARS = 60  # of the value in brackets after a sentence
TOOLTIP_MAX_SENTENCES = 2  # what the element is or does, then what the operator does about it
_SENTENCE_END = re.compile(r"[.?!](?=\s|$)")  # not the dot inside a file name, an address or a number
_POLITE_ENDINGS = ("니다.", "세요.")
_NOTE = re.compile(r"(?<=[.?!]) \((?P<note>.+)\)$")  # "sentence. (value)"


def _parts(line: str) -> tuple[str, str]:
    """The sentence of ``line`` and the value in brackets after it ("" when there is none)."""
    found = _NOTE.search(line)
    return (line[:found.start()], found["note"]) if found else (line, "")


def tooltip_faults(text: str, *, facts: bool = False) -> list[str]:
    """Why ``text`` breaks the rule; empty when it keeps it. A tooltip has one sentence to a line and at most
    ``TOOLTIP_MAX_SENTENCES`` of them. A sentence says one thing: it ends in a polite ending, joins no clauses
    or items with a comma and is at most ``TOOLTIP_MAX_CHARS`` characters long. A value the reader needs (an
    example, what 0 means, how long ago) may follow a sentence in brackets: no sentence itself, at most
    ``TOOLTIP_NOTE_MAX_CHARS`` characters. With ``facts`` the lines that are no sentence (a path, an address,
    counts, the choices of a list) are left out, and a tooltip of such lines alone keeps the rule."""
    rows = text.split("\n")
    lines = [row for row in rows if _SENTENCE_END.search(row)] if facts else rows
    if facts and not lines:
        return []
    sentences, notes = zip(*map(_parts, lines), strict=True)
    faults = []
    if any(len(_SENTENCE_END.findall(sentence)) != 1 for sentence in sentences) or any(map(_SENTENCE_END.search, notes)):
        faults.append("is not one sentence to a line")
    if len(sentences) > TOOLTIP_MAX_SENTENCES:
        faults.append(f"has more than {TOOLTIP_MAX_SENTENCES} sentences")
    if not all(sentence.endswith(_POLITE_ENDINGS) for sentence in sentences):
        faults.append("does not end in the polite form")
    if any("," in sentence for sentence in sentences):
        faults.append("has a comma")
    if any(len(sentence) > TOOLTIP_MAX_CHARS for sentence in sentences):
        faults.append(f"is longer than {TOOLTIP_MAX_CHARS} characters")
    if any(len(note) > TOOLTIP_NOTE_MAX_CHARS for note in notes):
        faults.append(f"has a value longer than {TOOLTIP_NOTE_MAX_CHARS} characters")
    return faults

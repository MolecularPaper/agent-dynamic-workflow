"""The wording rule of a tooltip of the dashboard, as the tests check it: one sentence in the polite form."""

from __future__ import annotations

import re

TOOLTIP_MAX_CHARS = 120  # of the sentence of a tooltip
_SENTENCE_END = re.compile(r"[.?!](?=\s|$)")  # not the dot inside a file name, an address or a number
_POLITE_ENDINGS = ("니다.", "세요.")


def tooltip_faults(text: str, *, facts: bool = False) -> list[str]:
    """Why ``text`` breaks the rule; empty when it keeps it. A tooltip is one sentence that ends in a polite
    ending and is at most ``TOOLTIP_MAX_CHARS`` characters long. With ``facts`` the lines that are no sentence
    (a path, an address, counts) are left out, and a tooltip of such lines alone keeps the rule."""
    sentences = [line for line in text.split("\n") if _SENTENCE_END.search(line)] if facts else [text]
    if facts and not sentences:
        return []
    faults = []
    if len(sentences) != 1 or len(_SENTENCE_END.findall(sentences[0])) != 1:
        faults.append("is not one sentence")
    if not all(sentence.endswith(_POLITE_ENDINGS) for sentence in sentences):
        faults.append("does not end in the polite form")
    if any(len(sentence) > TOOLTIP_MAX_CHARS for sentence in sentences):
        faults.append(f"is longer than {TOOLTIP_MAX_CHARS} characters")
    return faults

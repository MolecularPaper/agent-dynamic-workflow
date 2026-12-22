"""Markdown written by the operator (a run's instruction, an answer): the HTML the dashboard shows for a text
and the one-line title of a text.

The text reaches the agents and the messenger as it was written; only the dashboard renders it. The parser is
markdown-it-py with the ``js-default`` preset, which its documentation recommends for text submitted by users:
raw HTML is escaped instead of passed through. Images are not rendered (the page loads nothing from other hosts)
and a link is rendered only when it is a web address.
"""

from __future__ import annotations

from collections.abc import Sequence

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict

_PRESET = "js-default"  # CommonMark without raw HTML, plus tables and strikethrough
# breaks: a line break in the text is a line break on screen, as in the messenger; tasklists: `- [ ]` items
_OPTIONS = {"breaks": True, "tasklists": True}
_UNRENDERED_RULES = ("image",)  # syntax left as text
_WEB_SCHEMES = ("http://", "https://")  # the only link targets rendered as links
_LINK_ATTRS = {"target": "_blank", "rel": "noopener noreferrer"}  # a link opens outside the dashboard page
_INLINE = "inline"  # the token that holds the text of a heading, a paragraph, a list item or a table cell
_TITLE_TOKENS = ("text", "code_inline")  # children of an inline token whose content is part of a title


class _OperatorMarkdown(MarkdownIt):
    """The parser of text the operator writes."""

    def validateLink(self, url: str) -> bool:
        """Keep a link only when it is a web address (``javascript:``, ``data:``, ``file:`` and relative
        targets stay text)."""
        return url.strip().lower().startswith(_WEB_SCHEMES)


def _link_open(renderer: RendererHTML, tokens: Sequence[Token], idx: int, options: OptionsDict,
               env: EnvType) -> str:
    """The opening tag of a link, with the attributes of ``_LINK_ATTRS``."""
    for name, value in _LINK_ATTRS.items():
        tokens[idx].attrSet(name, value)
    return renderer.renderToken(tokens, idx, options, env)


def _parser() -> MarkdownIt:
    md = _OperatorMarkdown(_PRESET, _OPTIONS).disable(list(_UNRENDERED_RULES))
    md.add_render_rule("link_open", _link_open)
    return md


_MD = _parser()


def render_html(text: str) -> str:
    """The HTML of a Markdown text. Safe to insert into the page: raw HTML in the text is escaped."""
    return _MD.render(text)


def _plain(line: str) -> str:
    """The text one line of Markdown shows, without its markup (``# **Add** a login`` gives ``Add a login``)."""
    parts = [child.content for token in _MD.parse(line) if token.type == _INLINE
             for child in token.children or [] if child.type in _TITLE_TOKENS]
    return "".join(parts).strip()


def title_of(text: str) -> str:
    """The first line of a Markdown text that shows text, without its markup. A text whose every line is
    markup only (a rule, a code fence) gives its first line as written; an empty text gives ``""``."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return next((plain for plain in map(_plain, lines) if plain), lines[0] if lines else "")

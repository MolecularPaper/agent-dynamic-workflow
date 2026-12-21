"""The Markdown the operator writes: what the dashboard renders of it and the title taken from it."""

from __future__ import annotations

import pytest

from src.domain.envelope import Envelope, MsgType, StoredMessage
from src.domain.work import RunView
from src.markdown import render_html, title_of
from src.orchestration.status import render_status


def test_the_syntax_an_instruction_uses_is_rendered():
    html = render_html("# Login\n\n1. form\n    - email\n2. session\n\n- [ ] tests\n- [x] docs\n\n"
                       "| key | value |\n|---|---|\n| base | `main` |\n\n> note\n\n~~old~~ **new** *soon*\n\n"
                       "```python\nprint(1)\n```\n\n---\n")
    for expected in ("<h1>Login</h1>", "<ol>", "<ul>", "<table>", "<th>key</th>", "<td><code>main</code></td>",
                     "<blockquote>", "<s>old</s>", "<strong>new</strong>", "<em>soon</em>",
                     '<pre><code class="language-python">print(1)\n</code></pre>', "<hr>"):
        assert expected in html, expected
    # a task item is a checkbox the reader cannot change
    assert html.count('class="task-list-item-checkbox" disabled="" type="checkbox"') == 2
    assert html.count('checked=""') == 1


def test_a_line_break_in_the_text_is_a_line_break_on_screen():
    assert render_html("first\nsecond") == "<p>first<br>\nsecond</p>\n"


@pytest.mark.parametrize("text", [
    "<script>alert(1)</script>",
    "line\n\n<script>alert(1)</script>\n\nline",
    'a <img src=x onerror="alert(1)"> b',
    "<iframe src='https://example.com'></iframe>",
    '<a href="javascript:alert(1)">x</a>',
    "<div onclick='alert(1)'>x</div>",
    "```\n</code></pre><script>alert(1)</script>\n```",
    "`</code><script>alert(1)</script>`",
    "| a |\n|---|\n| <script>alert(1)</script> |",
])
def test_html_in_the_text_is_shown_as_text(text):
    """The page inserts the result as HTML: a tag the operator (or a pasted document) wrote must not become one."""
    html = render_html(text)
    for tag in ("<script", "<img", "<iframe", "<a ", "<div"):
        assert tag not in html
    assert "&lt;" in html


@pytest.mark.parametrize("target", [
    "javascript:alert(1)", "JaVaScRiPt:alert(1)", "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)", "file:///etc/passwd", "mailto:a@example.com", "//example.com/x", "/api/runs", "run.md",
    "#top",
])
def test_only_a_web_address_becomes_a_link(target):
    html = render_html(f"[label]({target})")
    assert "<a" not in html and "label" in html


def test_a_web_link_opens_outside_the_dashboard_page():
    assert render_html("[docs](https://example.com/a?b=1)") == (
        '<p><a href="https://example.com/a?b=1" target="_blank" rel="noopener noreferrer">docs</a></p>\n')
    assert '<a href="http://example.com" target="_blank" rel="noopener noreferrer">' in render_html(
        "<http://example.com>")
    assert "<a" not in render_html("<javascript:alert(1)>")


def test_an_image_is_not_loaded():
    """The page loads nothing from other hosts: the image syntax stays a mark and a link."""
    html = render_html("![chart](https://example.com/chart.png)")
    assert "<img" not in html and ">chart</a>" in html
    assert "<img" not in render_html("![x](data:image/png;base64,AAAA)")


@pytest.mark.parametrize(("text", "title"), [
    ("add a login page", "add a login page"),
    ("# **Add** a `login` page\n\n## Background\n- email", "Add a login page"),
    ("\n\n   \n## Goal\nmore", "Goal"),
    ("- [ ] write the tests\n- [ ] write the docs", "write the tests"),
    ("3. third step", "third step"),
    ("> see [the issue](https://example.com/1)", "see the issue"),
    ("---\n\n~~old~~ plan", "old plan"),
    ("```python\nprint(1)\n```", "print(1)"),
    ("<b>bold</b> & more", "<b>bold</b> & more"),
    ("***\n---", "***"),
    ("", ""),
    (" \n\t\n", ""),
])
def test_the_title_is_the_first_line_that_shows_text_without_its_markup(text, title):
    assert title_of(text) == title


def test_the_title_is_one_line_however_long_the_text_is():
    assert title_of("# Title\n" + "body\n" * 5000) == "Title"
    assert title_of("x" * 3000) == "x" * 3000  # the caller decides how much of a long line it shows


def test_the_status_document_names_a_markdown_directive_by_its_title():
    """An instruction written in Markdown would add its own headings and lists to the status document."""
    directive = Envelope(run="r1", type=MsgType.DIRECTIVE, sender="user", to="director", summary="s",
                         payload={"instruction": "# Add a **login** page\n\n## Work items\n- form\n- session",
                                  "base_branch": "main"})
    status = render_status(RunView([StoredMessage(envelope=directive, message_id="1")]))
    assert "- Directive: Add a login page\n" in status
    assert status.count("## Work items") == 1 and "- form" not in status  # the document's own section only
    long = Envelope(run="r1", type=MsgType.DIRECTIVE, sender="user", to="director", summary="s",
                    payload={"instruction": "y" * 900, "base_branch": "main"})
    line = next(ln for ln in render_status(RunView([StoredMessage(envelope=long, message_id="1")])).splitlines()
                if ln.startswith("- Directive: "))
    assert line == "- Directive: " + "y" * 500

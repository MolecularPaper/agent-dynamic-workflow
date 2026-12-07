from __future__ import annotations

from datetime import date

from adw.agents.prompting import ROLE_PROMPT, prompt_text, render


def test_render_skips_empty_sections_and_writes_other_values_as_json():
    text = render("# Task", [
        ("Goal", "ship it"),
        ("Empty text", ""), ("Nothing", None), ("No items", []), ("No fields", {}),
        ("Items", [{"id": "한글", "due": date(2026, 1, 2)}]),
    ])

    assert text == (
        "# Task\n\n"
        "## Goal\nship it\n\n"
        '## Items\n[\n  {\n    "id": "한글",\n    "due": "2026-01-02"\n  }\n]'
    )


def test_every_role_has_a_prompt_file():
    assert prompt_text("common.md").strip()
    for name in ROLE_PROMPT.values():
        assert prompt_text(name).strip(), name

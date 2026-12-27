"""The sources hold keys, not sentences: every text ADW shows is in the catalogs of ``src/locales``, every key
the code names is there, and the catalogs hold no text that nothing shows."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

from src import problems
from src.config import AdwConfig
from src.dashboard.settings import form_sections
from src.i18n import texts
from src.orchestration.progress import ACTIVITIES
from src.resources import DASHBOARD_PAGE, packaged_text

_SRC = Path(__file__).resolve().parents[2] / "src"
_HANGUL = re.compile(r"[가-힣]")
_TEXT_CALL = re.compile(r"\bt[rx]\(\s*\"([^\"]+)\"")  # tr("key") and tx("key") of the page
_QUOTED = re.compile(r"\"([a-z_]+(?:\.[a-z_0-9]+)+)\"")  # a key the page keeps in a table: "nav.runs"
_STATES = re.compile(r"const STATE_MARK = \{(.*?)\};", re.S)
_ROLES = re.compile(r"agent\([^,()]+, \"(\w+)\"\)")
# Keys built from data: the paths of the settings form, the codes of the problems and the ids of their remedies,
# the states of a run, the roles of the organization and the activities of the agents.
_FIELDS, _RULES, _ACTIONS, _STATE, _ROLE, _ACTIVITY = (
    "settings.fields.", "diagnosis.rules.", "diagnosis.actions.", "states.", "org.roles.", "run.progress.activities.")
_BUILT = (_FIELDS, _RULES, _ACTIONS, _STATE, _ROLE, _ACTIVITY)


def _modules() -> Iterator[tuple[Path, ast.Module]]:
    for path in sorted(_SRC.rglob("*.py")):
        yield path, ast.parse(path.read_text(encoding="utf-8"))


def _strings(node: ast.AST) -> list[str]:
    return [node.value] if isinstance(node, ast.Constant) and isinstance(node.value, str) else []


def _named_keys() -> set[str]:
    """Every key a Python module passes to ``t``: written in the call, or in the module-level constant the call
    names. A key built from data (``_BUILT``) is not among them."""
    keys: set[str] = set()
    for _, tree in _modules():
        constants = {target.id: node.value for node in tree.body if isinstance(node, ast.Assign)
                     for target in node.targets if isinstance(target, ast.Name)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "t" and node.args:
                key = node.args[0]
                branches = [key.body, key.orelse] if isinstance(key, ast.IfExp) else [key]
                for branch in branches:
                    keys.update(_strings(constants.get(branch.id, branch) if isinstance(branch, ast.Name) else branch))
    return keys


def _tabled_keys() -> set[str]:
    """Every key a Python module keeps in a table (the wording of a validation error by its type): a string of
    the sources that is a key of the catalogs."""
    known = set(texts("ko"))
    return {node.value for _, tree in _modules() for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in known}


def _page_keys() -> set[str]:
    page = packaged_text(DASHBOARD_PAGE)
    sections = {key.split(".")[0] for key in texts("ko")}
    tabled = {key for key in _QUOTED.findall(page) if key.split(".")[0] in sections}
    return set(_TEXT_CALL.findall(page)) | tabled


def test_no_source_file_holds_a_korean_text():
    found = {f"{path.relative_to(_SRC)}:{node.lineno}" for path, tree in _modules() for node in ast.walk(tree)
             if isinstance(node, ast.Constant) and isinstance(node.value, str) and _HANGUL.search(node.value)}
    assert found == set()
    page = packaged_text(DASHBOARD_PAGE)
    assert [line for line in page.splitlines() if _HANGUL.search(line)] == []


def test_every_key_the_code_names_is_in_the_catalogs():
    known = set(texts("ko"))
    named = _named_keys()
    assert len(named) > 150 and sorted(named - known) == []
    # "org.roles." is the start of a key the page completes with a role
    on_page = {key for key in _page_keys() if not key.endswith(".")}
    assert len(on_page) > 200 and sorted(on_page - known) == []


def test_the_keys_built_from_data_are_the_ones_the_catalogs_hold():
    known = set(texts("ko"))

    def held(prefix: str) -> set[str]:
        return {key.removeprefix(prefix).rsplit(".", 1)[0] for key in known if key.startswith(prefix)}

    paths: set[str] = set()
    for section in form_sections(AdwConfig()):
        paths.update(filter(None, [section["path"]]))
        for field in section["fields"]:
            paths.add(field["path"])
            paths.update(f"{field['path']}.*.{column['path']}" for column in field.get("fields", []))
    assert held(_FIELDS) == paths
    codes = {value for name, value in vars(problems).items() if name.isupper()}
    assert held(_RULES) == codes
    page = packaged_text(DASHBOARD_PAGE)
    states = _STATES.search(page)
    assert states is not None and held(_STATE) == set(re.findall(r"(\w+): \"", states.group(1)))
    assert {key.removeprefix(_ROLE) for key in known if key.startswith(_ROLE)} == {
        role.lower() for role in _ROLES.findall(page)}
    assert {key.removeprefix(_ACTIVITY) for key in known if key.startswith(_ACTIVITY)} == ACTIVITIES


def test_the_catalogs_hold_no_text_that_nothing_shows():
    shown = _named_keys() | _tabled_keys() | _page_keys()
    assert sorted(key for key in texts("ko") if key not in shown and not key.startswith(_BUILT)) == []

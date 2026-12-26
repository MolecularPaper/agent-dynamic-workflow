"""The hidden runs of a project: a list of this machine, kept in the operator's ADW directory."""

from __future__ import annotations

import json
import os
from pathlib import Path

from src.dashboard.context import DashboardContext
from src.dashboard.hidden_runs import HiddenRuns, hidden_runs_path
from src.secrets import SecretStore


def _hidden(project_root: Path | None) -> HiddenRuns:
    return HiddenRuns(DashboardContext(rt=None, live=False, project_root=project_root, secrets=SecretStore(),
                                       controller=None))


def test_hidden_runs_are_kept_in_a_file_of_the_adw_directory_named_like_the_project(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    project = tmp_path / "work" / "demo"
    hidden = _hidden(project)
    assert hidden.ids() == set()  # no file yet
    hidden.hide("r2")
    hidden.hide("r1")
    hidden.hide("r1")
    path = tmp_path / "home" / "hidden-runs" / "demo.json"
    assert hidden_runs_path(project) == path and json.loads(path.read_text(encoding="utf-8")) == ["r1", "r2"]
    assert _hidden(project).ids() == {"r1", "r2"}  # another dashboard of the project reads the same file
    assert _hidden(tmp_path / "work" / "other").ids() == set()  # another project has a list of its own
    hidden.unhide("r1")
    hidden.unhide("r9")  # a run that is not hidden changes nothing
    assert hidden.ids() == {"r2"} and list(path.parent.iterdir()) == [path]  # no temporary file is left


def test_two_dashboards_that_write_at_the_same_moment_leave_a_whole_list(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    project = tmp_path / "demo"
    first, second = _hidden(project), _hidden(project)  # serve mode and observe mode of one project
    replace, moved = os.replace, []

    def replace_after_the_other_dashboard(source, target):
        moved.append(source)
        if len(moved) == 1:  # the second dashboard writes between the first one's write and its move
            second.hide("r2")
        replace(source, target)

    monkeypatch.setattr(os, "replace", replace_after_the_other_dashboard)
    first.hide("r1")
    path = hidden_runs_path(project)
    assert len(set(moved)) == 2  # each write has a temporary file of its own
    assert json.loads(path.read_text(encoding="utf-8")) == ["r1"]  # whole: the list moved last stands
    assert list(path.parent.iterdir()) == [path]


def test_a_file_that_cannot_be_read_hides_nothing(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    project = tmp_path / "demo"
    path = hidden_runs_path(project)
    path.parent.mkdir(parents=True)
    for content in ("{not json", '{"r1": true}'):
        path.write_text(content, encoding="utf-8")
        assert _hidden(project).ids() == set()
    assert "no run is hidden" in caplog.text
    path.write_text('["r1", 7, null]', encoding="utf-8")
    assert _hidden(project).ids() == {"r1"}  # what is not a run id is left out
    _hidden(project).hide("r2")
    assert json.loads(path.read_text(encoding="utf-8")) == ["r1", "r2"]


def test_nothing_is_hidden_or_written_while_no_project_is_open(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    hidden = _hidden(None)
    hidden.hide("r1")
    assert hidden.path() is None and hidden.ids() == set() and not (tmp_path / "home").exists()

"""The one-file build and the release workflow must carry the optional provider SDKs the executable advertises.

Found on the first `desktop-build.yml` run (2026-10-10): the workflow installed only the desktop and build extras,
so the executables refused ``models.providers.<name>.kind: claude_code`` at runtime start ("provider kind claude_code
needs claude-agent-sdk"), although the operations document presents the Claude Code login as supported by the
executable. The build script now reports what it leaves out and fails on ``--require``; the workflow requires the SDK.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _build_script():
    spec = importlib.util.spec_from_file_location("build_desktop", ROOT / "scripts/build_desktop.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _nothing(_name: str) -> None:
    return None


def _everything(name: str) -> object:
    if name == "google.genai":  # find_spec raises for a dotted name whose parent is absent: must count as missing
        raise ModuleNotFoundError("No module named 'google'")
    return object()


def test_plan_names_the_optional_sdks_the_executable_leaves_out():
    build = _build_script()
    cmd, notes, missing = build.plan(build.parse_args([]), platform="linux", find_spec=_nothing)
    assert "--collect-submodules" in cmd and "--windowed" not in cmd and "--collect-all" not in cmd
    assert [n for n in notes if "claude_agent_sdk" in n and "--extra claude-code" in n and "claude_code" in n]
    assert [n for n in notes if "google.genai" in n and "--extra gemini" in n]
    assert missing == []  # nothing required: notes only


def test_plan_is_quiet_about_installed_sdks_and_never_collects_their_data_directories():
    build = _build_script()
    cmd, notes, missing = build.plan(build.parse_args(["--require", "claude_agent_sdk"]), platform="darwin",
                                     find_spec=_everything)
    assert "--windowed" in cmd and cmd[cmd.index("--collect-all") + 1] == "webview"
    assert "claude_agent_sdk" not in " ".join(cmd)  # the SDK's 230 MB bundled CLI stays out of the file
    assert [n for n in notes] == [n for n in notes if "google.genai" in n]  # only the genuinely absent package
    assert missing == []


def test_require_fails_the_build_before_pyinstaller_runs(capsys):
    build = _build_script()
    rc = build.main(["--require", "claude_agent_sdk"], find_spec=_nothing)
    assert rc == 2
    err = capsys.readouterr().err
    assert "required module(s) not installed: claude_agent_sdk" in err
    assert "pyinstaller" not in capsys.readouterr().out


@pytest.mark.parametrize("module", ["claude_agent_sdk"])
def test_release_workflow_installs_and_requires_the_claude_code_sdk(module):
    workflow = yaml.safe_load((ROOT / ".github/workflows/desktop-build.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build"]["steps"]
    sync = [s["run"] for s in steps if isinstance(s.get("run"), str) and s["run"].startswith("uv sync")]
    build = [s["run"] for s in steps if isinstance(s.get("run"), str) and "build_desktop.py" in s["run"]]
    assert sync and all("--extra claude-code" in run and "--extra desktop" in run for run in sync)
    assert build and all(f"--require {module}" in run for run in build)

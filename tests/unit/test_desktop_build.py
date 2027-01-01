"""The one-file build and the release workflow must carry the optional provider SDKs the executable advertises.

Found on the first `desktop-build.yml` run (2026-10-10): the workflow installed only the desktop and build extras,
so the executables refused ``models.providers.<name>.kind: claude_code`` at runtime start ("provider kind claude_code
needs claude-agent-sdk"), although the operations document presents the Claude Code login as supported by the
executable. Three gates now cover the path: the build script collects the installed SDKs and fails on ``--require``
when one is missing (the build machine), the desktop status reports ``optional_sdks`` by really importing each SDK
inside the process (the executable itself, dependencies included), and the workflow's smoke test reads that field
from the built file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from src import build_info
from src.build_info import DEBUG, RELEASE
from src.desktop import build
from src.desktop.controller import AppController
from src.desktop.history import HISTORY_FILE
from src.desktop.update_source import DEBUG_SUFFIX, HISTORY_ARTIFACT, artifact_name
from src.llm.optional import OPTIONAL_SDKS, importable, installed, installed_sdks
from src.resources import BUILD_INFO, HISTORY
from src.secrets import SecretStore

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/desktop-build.yml"
# GitHub names the arm64 runner of an Ubuntu release after the x64 one: ubuntu-22.04 and ubuntu-22.04-arm
ARM64_RUNNER_SUFFIX = "-arm"
# the workflow's expression for the build type of a run
BUILD_TYPE = "${{ inputs.build_type || 'Release' }}"


def _nothing(_name: str) -> None:
    return None


def _everything(name: str) -> object:
    if name == "google.genai":  # find_spec raises for a dotted name whose parent is absent: must count as missing
        raise ModuleNotFoundError("No module named 'google'")
    return object()


def _collected(cmd: list[str], option: str) -> list[str]:
    return [cmd[i + 1] for i, arg in enumerate(cmd) if arg == option]


def test_plan_names_the_optional_sdks_the_executable_leaves_out():
    cmd, notes, missing = build.plan(build.parse_args([]), platform="linux", find_spec=_nothing)
    assert _collected(cmd, "--collect-submodules") == ["src"] and "--windowed" not in cmd
    assert "--collect-all" not in cmd
    # the executable starts from the package's own entry module, and the build tool is not frozen into it
    assert Path(cmd[0]) == ROOT / "src/desktop/__main__.py" and Path(cmd[0]).is_file()
    assert _collected(cmd, "--paths") == [str(ROOT)]  # the checkout: the directory that holds the package `src`
    assert "PyInstaller" in _collected(cmd, "--exclude-module")
    assert [n for n in notes if "claude_agent_sdk" in n and "--extra claude-code" in n and "kind: claude_code" in n]
    assert [n for n in notes if "google.genai" in n and "--extra gemini" in n and "kind: gemini" in n]
    assert missing == []  # nothing required: notes only


def test_plan_collects_an_installed_sdk_as_modules_only():
    cmd, notes, missing = build.plan(build.parse_args(["--require", "claude_agent_sdk"]), platform="darwin",
                                     find_spec=_everything)
    assert "--windowed" in cmd and _collected(cmd, "--collect-all") == ["webview"]
    assert _collected(cmd, "--collect-submodules") == ["src", "claude_agent_sdk"]  # explicit, not left to analysis
    # never --collect-all / --collect-data for the SDK: its _bundled/ directory is a 230 MB copy of the claude CLI
    assert "claude_agent_sdk" not in _collected(cmd, "--collect-all") + _collected(cmd, "--collect-data")
    assert len(notes) == 1 and "google.genai" in notes[0]  # only the genuinely absent package
    assert missing == []


def test_a_release_build_is_optimized_and_leaves_the_debugger_out():
    cmd, _, missing = build.plan(build.parse_args([]), platform="win32", find_spec=_everything)
    assert build.parse_args([]).build_type == RELEASE  # the default: a file for users
    assert _collected(cmd, "--optimize") == ["1"] and "--windowed" in cmd
    # excluded by name: the debugger may be installed on the build machine (the dev extra has it)
    assert {"debugpy", "src.desktop.debugger"} <= set(_collected(cmd, "--exclude-module"))
    assert "debugpy" not in _collected(cmd, "--collect-all")
    assert missing == []


def test_a_debug_build_carries_the_debugger_and_keeps_the_console():
    args = build.parse_args(["--build-type", DEBUG])
    cmd, _, missing = build.plan(args, platform="win32", find_spec=_everything)
    assert _collected(cmd, "--optimize") == ["0"] and "--windowed" not in cmd
    assert "debugpy" in _collected(cmd, "--collect-all")
    assert not {"debugpy", "src.desktop.debugger"} & set(_collected(cmd, "--exclude-module"))
    assert {"code", "xmlrpc.server"} <= set(_collected(cmd, "--hidden-import"))
    assert missing == []


def test_a_debug_build_without_the_debugger_fails(capsys):
    assert build.main(["--build-type", DEBUG], find_spec=_nothing) == 2
    assert "required module(s) not installed: debugpy" in capsys.readouterr().err


def test_require_fails_the_build_before_pyinstaller_runs(capsys):
    rc = build.main(["--require", "claude_agent_sdk"], find_spec=_nothing)
    assert rc == 2
    captured = capsys.readouterr()
    assert "required module(s) not installed: claude_agent_sdk" in captured.err
    assert "pyinstaller" not in captured.out  # main() returned before printing/running the PyInstaller command


def test_installed_treats_a_missing_parent_package_as_absent():
    assert installed("google.genai", _everything) is False and installed("claude_agent_sdk", _everything) is True
    assert installed_sdks(lambda module: False) == {module: False for module, _, _ in OPTIONAL_SDKS}
    assert installed_sdks(lambda module: module == "claude_agent_sdk") == {"claude_agent_sdk": True,
                                                                           "google.genai": False}


def test_importable_fails_where_find_spec_passes_when_a_dependency_is_missing(tmp_path, monkeypatch):
    """A bundle that carries the SDK module but dropped one of its dependencies: find_spec finds the module,
    the import raises. The status must report the import, which is what the provider does at runtime start."""
    (tmp_path / "half_bundled_sdk.py").write_text("import a_dependency_the_bundle_dropped\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "half_bundled_sdk", raising=False)
    assert installed("half_bundled_sdk") is True
    assert importable("half_bundled_sdk") is False
    assert importable("src.llm.optional") is True
    assert importable("no_such_sdk_anywhere") is False


def test_importable_reports_false_for_any_failure_of_the_module_itself(tmp_path, monkeypatch, caplog):
    """The dependency tree runs third-party top-level code; a bundle that dropped a data file it reads fails
    with FileNotFoundError, not ImportError. The status reports False instead of answering 500, and the
    exception (the only clue to what the bundle dropped) is a warning, not a debug record the smoke test
    never sees; a module that is simply not installed stays quiet."""
    (tmp_path / "sdk_missing_its_data.py").write_text(
        "from pathlib import Path\nPath('/nonexistent/schemas').iterdir().__next__()\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "sdk_missing_its_data", raising=False)
    assert installed("sdk_missing_its_data") is True
    with caplog.at_level("INFO", logger="src.llm.optional"):
        assert importable("sdk_missing_its_data") is False
        assert importable("no_such_sdk_anywhere") is False
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "sdk_missing_its_data" in warnings[0].getMessage()
    assert "nonexistent/schemas" in warnings[0].getMessage()  # the exception text names what is missing
    assert installed_sdks(importable)  # the probe itself never raises into the status


def test_a_parent_package_that_fails_to_import_never_raises_out_of_the_probes(tmp_path, monkeypatch, caplog):
    """`find_spec("a.b")` imports the parent package `a`; when the parent's own top-level code fails with
    something other than ImportError (a dropped data file, as the shape of `google.genai` would allow),
    both probes report False instead of raising into AppController.__init__, and the failure is a warning."""
    pkg = tmp_path / "parentpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from pathlib import Path\nPath('/nonexistent/parent-data').iterdir().__next__()\n", encoding="utf-8")
    (pkg / "child.py").write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("parentpkg", "parentpkg.child"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    assert installed("parentpkg.child") is False  # the parent's failure is swallowed, not re-raised
    with caplog.at_level("INFO", logger="src.llm.optional"):
        assert importable("parentpkg.child") is False
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "parent-data" in warnings[0].getMessage()  # present-but-broken: warned, not debug
    ctl = AppController(state_path=tmp_path / "desktop.json", secrets=SecretStore(tmp_path / "s.yaml"))
    assert isinstance(ctl.status()["optional_sdks"], dict)  # the app still starts


def test_the_desktop_status_reports_which_sdks_this_process_really_imports(tmp_path, monkeypatch):
    ctl = AppController(state_path=tmp_path / "desktop.json", secrets=SecretStore(tmp_path / "s.yaml"))
    # probed once at construction (before the event loop runs), never per status request: the import takes
    # close to a second and would stall every other request of the app and the runtime sharing its loop
    monkeypatch.setattr("src.desktop.controller.installed_sdks", lambda *_: pytest.fail("probed per request"))
    sdks = ctl.status()["optional_sdks"]
    assert set(sdks) == {module for module, _, _ in OPTIONAL_SDKS}
    assert all(isinstance(v, bool) for v in sdks.values())
    assert sdks == installed_sdks(importable) == {module: importable(module) for module, _, _ in OPTIONAL_SDKS}
    assert sdks["claude_agent_sdk"] is True  # the dev environment installs the claude-code extra


def test_release_workflow_installs_requires_and_smoke_tests_the_claude_code_sdk():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build"]["steps"]
    runs = [s["run"] for s in steps if isinstance(s.get("run"), str)]
    sync = [run for run in runs if run.startswith("uv sync")]
    build_runs = [run for run in runs if "src.desktop.build" in run]
    smoke = [run for run in runs if "/api/app/status" in run]
    assert sync and all("--extra claude-code" in run and "--extra desktop" in run for run in sync)
    assert build_runs and all("--require claude_agent_sdk" in run for run in build_runs)
    # the built file, not the build machine, must report the SDK (the field the controller adds to the status),
    # and a failed check prints app.log, where importable() left the import error
    assert smoke and all('"claude_agent_sdk": *true' in run and '"frozen": *true' in run for run in smoke)
    for run in smoke:
        failure_branch = run.split('"claude_agent_sdk": *true', 1)[1].splitlines()[0]
        assert "||" in failure_branch and "cat app.log" in failure_branch and "exit 1" in failure_branch


def test_the_workflow_offers_the_build_types_of_the_build_script():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # YAML 1.1 reads the key `on` as true
    choice = workflow[True]["workflow_dispatch"]["inputs"]["build_type"]
    assert choice["type"] == "choice" and tuple(choice["options"]) == build.BUILD_TYPES
    assert choice["default"] == RELEASE
    job = workflow["jobs"]["build"]
    assert job["env"]["BUILD_TYPE"] == BUILD_TYPE  # a tag push has no inputs and builds Release
    assert BUILD_TYPE in workflow["concurrency"]["group"]
    runs = [step["run"] for step in job["steps"] if isinstance(step.get("run"), str)]
    assert [run for run in runs if "src.desktop.build --build-type ${{ env.BUILD_TYPE }}" in run]
    assert [run for run in runs if run.startswith("uv sync") and "'Debug' && '--extra debug'" in run]
    # the built file itself reports whether it is a Debug build
    assert [run for run in runs if "/api/app/status" in run and '"debug\\": *$debug' in run]


def test_release_workflow_builds_linux_for_x64_and_arm64_on_one_ubuntu_release():
    # the executable carries the interpreter of the build machine, so each architecture needs its own runner;
    # a bundle also links the build machine's glibc, so both must build on the same Ubuntu release or the
    # arm64 file would need a newer glibc than the x64 file
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    linux = [runner for runner in workflow["jobs"]["build"]["strategy"]["matrix"]["os"]
             if runner.startswith("ubuntu-")]
    x64 = [runner for runner in linux if not runner.endswith(ARM64_RUNNER_SUFFIX)]
    arm64 = [runner for runner in linux if runner.endswith(ARM64_RUNNER_SUFFIX)]
    assert len(x64) == 1 and arm64 == [x64[0] + ARM64_RUNNER_SUFFIX]


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None,
                    reason="the package step is a bash script that calls tar")
@pytest.mark.parametrize(("runner_os", "runner_arch", "build_type", "packaged"), [
    ("Linux", "X64", "Release", "adw-desktop-linux.tar.gz"),  # the name the builds before the arm64 leg used
    ("Linux", "ARM64", "Release", "adw-desktop-linux-arm64.tar.gz"),
    ("macOS", "ARM64", "Release", "adw-desktop-macos.tar.gz"),  # arm64 only: no second file to tell apart
    ("Windows", "X64", "Release", "adw-desktop.exe"),
    ("Linux", "X64", "Debug", "adw-desktop-linux-debug.tar.gz"),
    ("Linux", "ARM64", "Debug", "adw-desktop-linux-arm64-debug.tar.gz"),
    ("macOS", "ARM64", "Debug", "adw-desktop-macos-debug.tar.gz"),
    ("Windows", "X64", "Debug", "adw-desktop-debug.exe"),
])
def test_the_workflow_names_a_file_after_its_architecture_and_build_type(tmp_path, runner_os, runner_arch,
                                                                         build_type, packaged):
    """Every leg uploads a file from the same step: without the architecture and the build type in the name, two
    different downloads would be called adw-desktop-linux.tar.gz."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    scripts = [step["run"] for step in workflow["jobs"]["build"]["steps"] if step["name"].startswith("Package")]
    assert len(scripts) == 1
    dist = tmp_path / "dist"
    dist.mkdir()
    for built in ("adw-desktop", "adw-desktop.exe"):
        (dist / built).write_bytes(b"executable")
    env = {**os.environ, "RUNNER_OS": runner_os, "RUNNER_ARCH": runner_arch, "BUILD_TYPE": build_type}
    subprocess.run(["bash", "-c", scripts[0]], cwd=tmp_path, env=env, check=True, capture_output=True)
    assert [path.name for path in (tmp_path / "out").iterdir()] == [packaged]


def test_release_workflow_run_title_carries_the_project_version():
    # run-name is evaluated before any job starts and cannot read pyproject.toml, so the workflow repeats the
    # version: a version bump that leaves the workflow behind fails here instead of mislabelling the builds
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert workflow["run-name"] == ("build-${{ github.ref_name }}-" + BUILD_TYPE
                                    + f"-{version}-${{{{ github.run_number }}}}")


def test_the_build_records_which_build_the_executable_is(tmp_path):
    args = build.parse_args(["--build-number", "18", "--build-branch", "dev", "--build-commit", "abc123",
                             "--build-type", DEBUG])
    record = build.build_record(args)
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert (record.version, record.number, record.branch, record.commit) == (version, 18, "dev", "abc123")
    assert record.build_type == DEBUG and record.target == build_info.target() and record.built_at
    # a build made outside the workflow has no number (such a file looks for no newer build) and reads the branch
    # and the commit from the checkout
    local = build.build_record(build.parse_args([]))
    assert local.number is None and local.build_type == RELEASE

    options = build.generated_data(args, '{"versions": []}', tmp_path / "generated")
    written = {path.name: path.read_text(encoding="utf-8") for path in (tmp_path / "generated").iterdir()}
    assert build_info.parse(written[BUILD_INFO]).number == 18 and written[HISTORY] == '{"versions": []}'
    # each file is added to the package's resources, where the program reads it
    assert options == ["--add-data", f"{tmp_path / 'generated' / BUILD_INFO}{os.pathsep}src/resources",
                       "--add-data", f"{tmp_path / 'generated' / HISTORY}{os.pathsep}src/resources"]


def test_the_workflow_records_the_build_and_publishes_what_an_update_downloads():
    """A running program finds a newer build by the run number its file records, and downloads the artifact named
    after its platform and build type and the list of changes: the workflow must write and name them so."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["build"]
    steps = {step["name"].split(" (")[0]: step for step in job["steps"]}
    assert steps["Checkout repository"]["with"]["fetch-depth"] == 0  # the list of changes is read from the history
    built = steps["Build the executable"]
    assert built["shell"] == "bash"
    for option in ('--build-number "$GITHUB_RUN_NUMBER"', '--build-branch "$GITHUB_REF_NAME"',
                   '--build-commit "$GITHUB_SHA"'):
        assert option in built["run"]
    # one target for each runner, named as the built file names its own platform
    targets = {leg["os"]: leg["target"] for leg in job["strategy"]["matrix"]["include"]}
    assert targets == {"windows-latest": build_info.target("win32", "AMD64"),
                       "macos-latest": build_info.target("darwin", "arm64"),
                       "ubuntu-22.04": build_info.target("linux", "x86_64"),
                       "ubuntu-22.04" + ARM64_RUNNER_SUFFIX: build_info.target("linux", "aarch64")}
    assert set(targets) == set(job["strategy"]["matrix"]["os"])
    smoke = steps["Smoke test"]
    assert smoke["env"]["TARGET"] == "${{ matrix.target }}"
    assert '--build-info build-info.json' in smoke["run"]
    assert '\\"number\\": *$GITHUB_RUN_NUMBER' in smoke["run"] and '\\"target\\": *\\"$TARGET\\"' in smoke["run"]
    # the names the program asks for (src/desktop/update_source.py)
    for build_type, suffix in ((RELEASE, ""), (DEBUG, DEBUG_SUFFIX)):
        program = build_info.BuildInfo(version="1", number=1, branch="dev", commit="c", build_type=build_type,
                                       target="linux-x64", built_at="")
        assert artifact_name(program) == f"adw-desktop-linux-x64{suffix}"
    assert steps["Upload artifact"]["with"]["name"] == (
        "adw-desktop-${{ matrix.target }}${{ env.BUILD_TYPE == 'Debug' && '" + DEBUG_SUFFIX + "' || '' }}")
    changes = steps["Upload the list of changes"]
    assert changes["with"]["name"] == HISTORY_ARTIFACT and changes["with"]["path"] == f"dist/{HISTORY_FILE}"
    assert changes["if"] == "matrix.target == 'linux-x64'"  # once for a run

"""The third test run's operator scripts (scripts/test3): the local merge gate, the archive verification for the
three platforms, the progress report with pictures and the watchdog that ties them together. GitHub is storage
only in this run: nothing here calls a pull request, an Actions job or a release."""

from __future__ import annotations

import csv
import importlib.util
import json
import struct
import sys
import tarfile
import zipfile
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from tests.conftest import sh

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "test3"


def load(name: str):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(f"test3_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lib = load("lib")
ELF = b"\x7fELF" + bytes(14) + struct.pack("<H", 62) + bytes(64)
PE = b"MZ" + bytes(0x3A) + struct.pack("<I", 0x40) + b"PE\0\0" + struct.pack("<H", 0x8664) + bytes(64)
MACHO_ARM = b"\xcf\xfa\xed\xfe" + struct.pack("<I", 0x0100000C) + bytes(64)
MACHO_X64 = b"\xcf\xfa\xed\xfe" + struct.pack("<I", 0x01000007) + bytes(64)


def ppm(width: int = 4, height: int = 2, colours: int = 2) -> bytes:
    pixels = b"".join(bytes([(i % colours) * 200, 10, 20]) for i in range(width * height))
    return f"P6\n# a comment\n{width} {height}\n255\n".encode() + pixels


# ---------------------------------------------------------------------------- lib
def test_pictures_and_executable_formats(tmp_path):
    (tmp_path / "a.ppm").write_bytes(ppm(4, 2))
    assert lib.ppm_to_png(tmp_path / "a.ppm", tmp_path / "a.png") == (4, 2)
    png = (tmp_path / "a.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", png[16:24]) == (4, 2)
    (tmp_path / "plain.ppm").write_bytes(b"P6\n4 2\n255\n" + bytes(24))
    assert lib.picture_stats(tmp_path / "plain.ppm") == {"width": 4, "height": 2, "colours": 1}
    (tmp_path / "bad.ppm").write_bytes(b"P3\n1 1\n255\n0 0 0\n")
    with pytest.raises(ValueError, match="not an 8-bit binary PPM"):
        lib.ppm_to_png(tmp_path / "bad.ppm", tmp_path / "bad.png")
    fat = b"\xca\xfe\xba\xbe" + struct.pack(">I", 2) + struct.pack(">IIIII", 0x01000007, 3, 0, 0, 0) + struct.pack(">IIIII", 0x0100000C, 0, 0, 0, 0)
    for name, data, expected in (("elf", ELF, ("elf", ["x86_64"])), ("pe", PE, ("pe", ["x86_64"])),
                                 ("arm", MACHO_ARM, ("macho", ["arm64"])), ("fat", fat, ("macho", ["x86_64", "arm64"])),
                                 ("text", b"#!/bin/sh\n", ("unknown", []))):
        (tmp_path / name).write_bytes(data)
        assert lib.binary_format(tmp_path / name) == expected


def test_nothing_secret_survives_scrubbing():
    text = lib.scrub("push https://user:ghp_abcdefghijklmnopqrstuvwx@github.com/o/r failed; Authorization: Bearer abc.def; key sk-ant-12345678")
    assert "ghp_" not in text and "abc.def" not in text and "sk-ant" not in text and "https://github.com/o/r" in text
    assert lib.run(["definitely-not-a-command"])[0] == 127 and lib.run(["sleep", "5"], timeout=0.2)[0] == 124


# ---------------------------------------------------------------------------- archive verification
def make_dist(root: Path, *, mac_archs=("arm64", "x86_64"), frameworks=("libMoltenVK.dylib", "libglfw.3.dylib")) -> Path:
    dist = root / "dist"
    dist.mkdir(parents=True)
    stage = root / "stage"
    (stage / "lin" / "autofactory-1-linux-x86_64").mkdir(parents=True)
    (stage / "lin" / "autofactory-1-linux-x86_64" / "autofactory").write_bytes(ELF)
    with tarfile.open(dist / "autofactory-1-linux-x86_64.tar.gz", "w:gz") as t:
        t.add(stage / "lin" / "autofactory-1-linux-x86_64", arcname="autofactory-1-linux-x86_64")
    with zipfile.ZipFile(dist / "autofactory-1-windows-x86_64.zip", "w") as z:
        z.writestr("autofactory-1-windows-x86_64/autofactory.exe", PE)
    for arch in mac_archs:
        with zipfile.ZipFile(dist / f"autofactory-1-macos-{arch}.zip", "w") as z:
            z.writestr("AutoFactory.app/Contents/Info.plist", "<plist/>")
            z.writestr("AutoFactory.app/Contents/MacOS/autofactory", MACHO_ARM if arch == "arm64" else MACHO_X64)
            for lib_name in frameworks:
                z.writestr(f"AutoFactory.app/Contents/Frameworks/{lib_name}", MACHO_ARM if arch == "arm64" else MACHO_X64)
    return dist


def fake_game(colours: int = 2):
    """Stands in for running the binaries: headless exits 0, --screenshot writes a picture."""
    def run(argv, *, cwd=None, timeout=600, env=None):
        if "--screenshot" in argv:
            (Path(cwd) / argv[argv.index("--screenshot") + 1]).write_bytes(ppm(8, 4, colours))
        return 0, "state-hash: 00ff\n"
    return run


def test_three_platform_archives_are_checked_and_what_was_not_run_is_said(tmp_path, monkeypatch):
    vb = load("verify_build")
    monkeypatch.setattr(vb, "run", fake_game())
    monkeypatch.setattr(vb.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(vb, "wine_binary", lambda: "/usr/bin/wine64")
    monkeypatch.setattr(vb.shutil, "which", lambda name: f"/usr/bin/{name}")
    result = vb.verify(make_dist(tmp_path), tmp_path / "shots")
    assert result["passed"] and all(result[p]["passed"] for p in ("linux", "windows", "macos"))
    assert result["linux"]["executed"] and result["windows"]["executed"] and "Wine" in result["windows"]["note"]
    assert result["macos"]["executed"] is False and "cannot be run on the Linux build host" in result["macos"]["note"]
    assert result["macos"]["architectures"] == ["arm64", "x86_64"]
    assert (tmp_path / "shots" / "linux.png").exists() and (tmp_path / "shots" / "windows.png").exists()
    # without Wine the Windows build is checked by format only, and the result says it was not run
    monkeypatch.setattr(vb, "wine_binary", lambda: None)
    windows = vb.verify(tmp_path / "dist")["windows"]
    assert windows["passed"] and windows["executed"] is False and "was not run" in windows["note"]
    # on an arm64 host neither x86_64 build can be started: both are format-checked and marked as not run
    monkeypatch.setattr(vb.platform, "machine", lambda: "aarch64")
    result = vb.verify(tmp_path / "dist")
    assert result["passed"] and result["linux"]["executed"] is False and result["windows"]["executed"] is False
    assert "not x86_64" in result["linux"]["note"]


def test_missing_platforms_blank_pictures_and_unsafe_archives_fail(tmp_path, monkeypatch):
    vb = load("verify_build")
    monkeypatch.setattr(vb.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(vb, "wine_binary", lambda: None)
    monkeypatch.setattr(vb, "run", fake_game(colours=1))
    result = vb.verify(make_dist(tmp_path / "a", mac_archs=("arm64",), frameworks=("libglfw.3.dylib",)))
    assert not result["passed"]
    assert "screenshot: the picture has a single colour (a blank screen)" in result["linux"]["problems"]
    problems = " | ".join(result["macos"]["problems"])
    assert "no macOS build for x86_64" in problems and "libMoltenVK.dylib is missing" in problems
    empty = tmp_path / "b" / "dist"
    empty.mkdir(parents=True)
    result = vb.verify(empty)
    assert [result[p]["problems"][0] for p in ("linux", "windows", "macos")] == [
        "no linux archive in dist/", "no windows archive in dist/", "no macos archive in dist/"]
    # the wrong format under the right name is caught before anything is run
    wrong = make_dist(tmp_path / "c")
    with zipfile.ZipFile(wrong / "autofactory-1-windows-x86_64.zip", "w") as z:
        z.writestr("x/autofactory.exe", ELF)
    assert "expected a PE x86_64 executable" in vb.verify(wrong)["windows"]["problems"][0]
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../outside.txt", "x")
    with pytest.raises(ValueError, match="leaves the archive root"):
        vb.extract(evil, tmp_path / "x")


# ---------------------------------------------------------------------------- the gate
def test_the_gate_runs_every_command_on_a_clean_checkout_and_reuses_its_tree(repo, tmp_path):
    gate = load("gate")
    sh("git", "checkout", "-q", "-b", "adw/r1/_base", cwd=repo)
    (repo / "ok.txt").write_text("ok\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "work", cwd=repo)
    sh("git", "checkout", "-q", "main", cwd=repo)
    plan = {"acceptance": [{"name": "present", "run": "test -f ok.txt"}, {"name": "fails", "run": "test -f missing.txt", "timeout": 5}],
            "milestones": [{"id": "M1", "acceptance": [{"run": "python3 {adw}/scripts/test3/lib.py", "local": "python3 tools/lib.py"}]}]}
    commands = gate.acceptance_commands(plan, "M1")
    assert [c["name"] for c in commands] == ["present", "fails", "python3 {adw}/scripts/test3/lib.py"]
    assert commands[2]["run"].endswith("/scripts/test3/lib.py") and "{adw}" not in commands[2]["run"] and commands[2]["local"] == "python3 tools/lib.py"
    assert len(gate.acceptance_commands(plan, "M2")) == 2
    tree = tmp_path / "gate-tree"
    result = gate.run_gate(repo, "adw/r1/_base", commands[:2], tree)
    assert not result["passed"] and [r["exit_code"] for r in result["results"]] == [0, 1]  # both ran
    assert [r["name"] for r in gate.failures(result)] == ["fails"]
    (tree / "build").mkdir()
    (tree / "build" / "cache.o").write_text("kept")  # untracked build output survives the next checkout
    result = gate.run_gate(repo, "adw/r1/_base", commands[:1], tree)
    assert result["passed"] and (tree / "build" / "cache.o").exists()
    assert result["commit"] == sh("git", "rev-parse", "adw/r1/_base", cwd=repo)
    assert gate.run_gate(repo, "main", commands[:1], tree)["passed"] is False  # main has no ok.txt
    unknown = gate.run_gate(repo, "no/such/ref", commands, tree)
    assert unknown["passed"] is False and "unknown ref" in unknown["problem"] and unknown["results"] == []
    assert gate.run_gate(repo, "main", [], tree)["passed"] is False  # nothing checked is not a pass


# ---------------------------------------------------------------------------- the report
PLAN = {"milestones": [{"id": "M1", "title": "뼈대"}, {"id": "M2", "title": "생산"}]}


def test_a_report_shows_pictures_changes_and_what_could_not_be_captured(repo, tmp_path):
    report = load("report")
    base = sh("git", "rev-parse", "main", cwd=repo)
    (repo / "src.cpp").write_text("int main() {}\n")
    (repo / "third_party").mkdir()
    (repo / "third_party" / "big.h").write_text("x\n" * 500)
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "W1: add the entry point", cwd=repo)
    head = sh("git", "rev-parse", "HEAD", cwd=repo)
    changes = report.git_changes(repo, base, head)
    assert changes["count"] == 1 and "W1: add the entry point" in changes["commits"][0]
    assert "src.cpp" in changes["stat"] and "third_party" not in changes["stat"]
    shots = report.take_shots(repo, [
        {"name": "ok", "caption": "600틱", "file": "shot.ppm",
         "run": "python3 -c \"open('shot.ppm','wb').write(b'P6\\n2 1\\n255\\n' + bytes([255,0,0,0,255,0]))\""},
        {"name": "broken", "file": "none.ppm", "run": "python3 -c \"import sys; sys.exit(3)\""}], tmp_path / "img", "0007")
    assert shots[0]["png"].name == "0007-ok.png" and shots[0]["png"].exists() and "exit code 3" in shots[1]["problem"]
    state = {"milestones": {"M1": {"run": "r1", "merged": False, "fix_runs": 1}}}
    row = {"run": "r1", "state": "paused_usage_limit", "paused_provider": "anthropic", "paused_until": "2026-11-12T03:00:00+00:00",
           "work_items": {"approved": 3, "total": 9}, "messages": 120, "cost_usd": 12.5, "dead_letters": 1, "arbitrations": 2,
           "forced_approvals": 1, "unresolved_work_orders": ["W2"]}
    gate_result = {"ref": "adw/r1/_base", "commit": head, "passed": False,
                   "results": [{"name": "tests", "run": "ctest --preset linux", "exit_code": 8, "seconds": 3.2, "output": "1 test failed"}]}
    text = report.render(number=7, plan=PLAN, state=state, run_row=row, changes=changes, shots=shots,
                         build={"passed": True, "commit": head}, dashboard="0007-dashboard.png", gate=gate_result,
                         alerts=["token ghp_abcdefghijklmnopqrstuvwx leaked"], window_end="2026-11-25T00:00:00+00:00")
    assert "# 진행 보고 0007" in text and "| M1 | 뼈대 | 진행 중 (보완 run 1회) | `r1` |" in text and "| M2 | 생산 | 대기 | `-` |" in text
    assert "사용량 한도 정지 (프로바이더 anthropic)" in text and "재개 예정(UTC): 2026-11-12T03:00:00+00:00" in text
    assert "승인 3 / 전체 9" in text and "미해결로 닫힌 작업 지시서: W2" in text and "배달 실패 메시지 1건" in text
    assert "![600틱](img/0007-ok.png)" in text and "캡처하지 못했습니다: exit code 3" in text
    assert "![ADW 대시보드](img/0007-dashboard.png)" in text and "| tests: `ctest --preset linux` | 8 | 3.2 |" in text
    assert "ghp_" not in text and "<redacted>" in text
    # a branch that does not build is reported with the failing command instead of a picture
    broken = report.render(number=8, plan=PLAN, state=state, run_row=None, changes={"commits": []}, shots=[],
                           build={"passed": False, "results": [{"run": "cmake --build --preset linux", "exit_code": 1, "output": "error: x"}]},
                           dashboard=None, gate=None, alerts=[], window_end=None)
    assert "빌드되지 않아 게임 화면을 캡처하지 못했습니다" in broken and "error: x" in broken and "진행 중인 run이 없습니다" in broken
    # what makes a new report due
    mark = report.fingerprint(state, row, head)
    assert mark == report.fingerprint(state, dict(row), head)
    assert mark != report.fingerprint(state, {**row, "work_items": {"approved": 4, "total": 9}}, head)
    assert mark != report.fingerprint(state, row, base) and mark != report.fingerprint(state, {**row, "state": "in_progress"}, head)


def test_reports_are_published_to_a_branch_of_their_own(repo, tmp_path):
    report = load("report")
    remote = str(repo.parent / "remote.git")
    out = tmp_path / "reports"
    out.mkdir()
    (out / "0001-20261111-1000.md").write_text("# one\n")
    (tmp_path / "p.png").write_bytes(b"png")
    ok, detail = report.publish(tmp_path / "clone", remote, "t3/progress",
                                {"reports/0001-20261111-1000.md": out / "0001-20261111-1000.md", "reports/img/0001-a.png": tmp_path / "p.png",
                                 "README.md": report.index(out)}, "progress: report 0001")
    assert ok, detail
    assert sh("git", "ls-tree", "-r", "--name-only", "t3/progress", cwd=remote).split() == [
        "README.md", "reports/0001-20261111-1000.md", "reports/img/0001-a.png"]
    assert sh("git", "rev-list", "--count", "t3/progress", cwd=remote) == "1"  # a branch without the code's history
    (out / "0002-20261111-1030.md").write_text("# two\n")
    ok, _ = report.publish(tmp_path / "clone", remote, "t3/progress",
                           {"reports/0002-20261111-1030.md": out / "0002-20261111-1030.md", "README.md": report.index(out)}, "progress: report 0002")
    assert ok and sh("git", "rev-list", "--count", "t3/progress", cwd=remote) == "2"
    readme = sh("git", "show", "t3/progress:README.md", cwd=remote)
    assert readme.index("0002-20261111-1030") < readme.index("0001-20261111-1000")  # newest first
    assert report.publish(tmp_path / "clone", remote, "t3/progress", {"README.md": report.index(out)}, "again") == (True, "nothing to publish")
    # a fresh clone directory (a rebuilt host) continues the same branch
    ok, _ = report.publish(tmp_path / "clone2", remote, "t3/progress", {"reports/0003-x.md": "# three\n"}, "progress: report 0003")
    assert ok and sh("git", "rev-list", "--count", "t3/progress", cwd=remote) == "3"


# ---------------------------------------------------------------------------- the watchdog
class FakeDash:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.details: dict[str, dict] = {}
        self.started: list[dict] = []
        self.calls: list[tuple[str, dict | None]] = []
        self.up = True

    def overview(self):
        return {"runs": list(self.rows.values()), "health": {}} if self.up else None

    def call(self, path, body=None, timeout=60):
        self.calls.append((path, body))
        if path == "/api/runs" and body is not None:
            run_id = f"r{len(self.started) + 1}"
            self.started.append(body)
            self.rows[run_id] = {"run": run_id, "state": "in_progress", "work_items": {"approved": 0, "total": 0}}
            return {"run": run_id}
        if path == "/api/models":
            return {"models": [{"id": "claude-opus-5-5", "provider": "anthropic"}, {"id": "gemini-3.8-flash", "provider": "gemini"}]}
        if body is None and path.startswith("/api/runs/"):
            return self.details.get(path.rsplit("/", 1)[1], {"usage_by_agent": [], "dead_letter_rows": [], "escalations": []})
        return {"result": "ok"}

    def posts(self, suffix: str) -> list[dict]:
        return [body for path, body in self.calls if path.endswith(suffix) and body is not None]


def plan(**extra) -> dict:
    base = {"project": "g", "base_branch": "main", "progress_branch": "t3/progress", "builds_branch": "t3/builds", "days": 14,
            "budget_increase_usd": 30, "api_spend_cap_usd": 100, "max_fix_runs": 1, "common": "공통 조건",
            "acceptance": [{"name": "present", "run": "test -f ok.txt"},
                           {"name": "archives", "local": "python3 tools/package.py --all",
                            "run": "python3 -c \"import pathlib; d = pathlib.Path('dist'); d.mkdir(exist_ok=True); (d / 'game-linux-x86_64.tar.gz').write_text('x')\""}],
            "milestones": [{"id": "M1", "title": "뼈대", "goal": "첫 목표"}, {"id": "M2", "title": "생산", "goal": "둘째 목표"}]}
    return {**base, **extra}


@pytest.fixture
def wd(repo, tmp_path, monkeypatch):
    module = load("watchdog")
    monkeypatch.setattr(module.report, "dashboard_shot", lambda url, target: "no browser in tests")
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    monkeypatch.setattr(module, "STARTUP_WINDOW", 0)
    sh("git", "push", "-q", "origin", "main", cwd=repo)
    serve = tmp_path / "serve.sh"
    serve.write_text(f"#!/bin/sh\necho \"$1\" >> {tmp_path / 'serve.calls'}\n")
    serve.chmod(0o755)

    def make(**extra):
        dog = module.Watchdog(plan(**extra), home=tmp_path / "home", game_dir=repo, serve=str(serve), dashboard=FakeDash())
        dog.module = module
        dog.serve_calls = lambda: (tmp_path / "serve.calls").read_text().split() if (tmp_path / "serve.calls").exists() else []
        return dog
    return make


def run_branch(repo: Path, run_id: str, *, base: str = "main", ok: bool = True) -> str:
    ref = f"adw/{run_id}/_base"
    sh("git", "checkout", "-q", "-b", ref, base, cwd=repo)
    (repo / ("ok.txt" if ok else "other.txt")).write_text(run_id + "\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", f"{run_id}: work", cwd=repo)
    sh("git", "checkout", "-q", "main", cwd=repo)
    return ref


def state_of(dog) -> dict:
    return json.loads(dog.state_path.read_text(encoding="utf-8"))


def test_a_milestone_is_started_gated_merged_and_its_builds_published_without_a_pull_request(wd, repo):
    dog = wd()
    remote = str(repo.parent / "remote.git")
    assert dog.tick() == 0
    start = dog.dash.started[0]
    assert start["base_branch"] == "origin/main" and start["instruction"].startswith("[M1] 뼈대\n\n첫 목표")
    assert "- `test -f ok.txt`" in start["instruction"] and "- `python3 tools/package.py --all`" in start["instruction"]
    state = state_of(dog)
    assert state["milestones"]["M1"]["run"] == "r1" and state["started_at"] and state["reports"] == 1
    assert "reports/0001-" in sh("git", "ls-tree", "-r", "--name-only", "t3/progress", cwd=remote)
    assert dog.tick() == 0 and state_of(dog)["reports"] == 1 and len(dog.dash.started) == 1  # nothing changed: no report, no run
    # the run finishes: its branch passes the gate, is merged into the base and pushed; the archives are published
    run_branch(repo, "r1")
    dog.dash.rows["r1"]["state"] = "finished"
    assert dog.tick() == 0
    state = state_of(dog)
    record = state["milestones"]["M1"]
    assert record["merged"] and record["gate"]["passed"] and state["reports"] == 2
    assert sh("git", "show", "main:ok.txt", cwd=remote) == "r1"
    assert sh("git", "log", "-1", "--format=%s", "main", cwd=remote) == "M1: 뼈대 (ADW run r1)"
    assert sh("git", "rev-parse", "main", cwd=remote) == record["merged_commit"]
    assert "M1/game-linux-x86_64.tar.gz" in sh("git", "ls-tree", "-r", "--name-only", "t3/builds", cwd=remote)
    assert "macOS 묶음은 Linux 호스트에서 실행할 수 없어" in sh("git", "show", "t3/builds:README.md", cwd=remote)
    last = sorted((dog.dir / "reports").glob("0002-*.md"))[0].read_text(encoding="utf-8")
    assert "| M1 | 뼈대 | 병합 완료 |" in last and "## 5. 병합 게이트 결과" in last and "결과: 통과" in last
    # the next tick starts M2 on the merged base
    assert dog.tick() == 0 and dog.dash.started[1]["instruction"].startswith("[M2] 생산") and dog.dash.started[1]["base_branch"] == "origin/main"
    assert not any("/pulls" in path or "actions" in path for path, _ in dog.dash.calls)


def test_a_branch_the_gate_turns_down_gets_a_follow_up_run_and_then_waits_for_the_operator(wd, repo):
    dog = wd()
    dog.tick()
    ref = run_branch(repo, "r1", ok=False)
    dog.dash.rows["r1"]["state"] = "finished"
    dog.tick()
    record = state_of(dog)["milestones"]["M1"]
    assert not record["merged"] and record["run"] is None and record["fix_runs"] == 1 and record["fix_base"] == ref
    assert record["gate"]["failed"] == ["present"] and record["previous_runs"] == ["r1"]
    dog.tick()  # the follow-up run starts on the rejected branch, with what failed as its instruction
    fix = dog.dash.started[1]
    assert fix["base_branch"] == ref and fix["instruction"].startswith("[M1 보완] 뼈대")
    assert "$ test -f ok.txt\n종료 코드 1" in fix["instruction"] and "새 기능을 추가하지 말고" in fix["instruction"]
    # it fails again: the follow-up runs are spent, nothing is merged and the report says a decision is needed
    run_branch(repo, "r2", base=ref, ok=False)
    dog.dash.rows["r2"]["state"] = "finished"
    dog.tick()
    record = state_of(dog)["milestones"]["M1"]
    assert not record["merged"] and record["run"] == "r2" and record["fix_runs"] == 1 and len(dog.dash.started) == 2
    assert any("보완 run 1회 뒤에도 병합 게이트를 통과하지 못했습니다" in a for a in dog.alerts)
    assert sh("git", "rev-parse", "main", cwd=str(repo.parent / "remote.git")) == sh("git", "rev-parse", "main", cwd=repo)


def test_an_order_closed_unresolved_blocks_the_merge_even_when_the_commands_pass(wd, repo):
    dog = wd()
    dog.tick()
    run_branch(repo, "r1")
    dog.dash.rows["r1"].update({"state": "finished", "unresolved_work_orders": ["W1"]})
    dog.dash.details["r1"] = {"usage_by_agent": [], "dead_letter_rows": [],
                              "escalations": [{"sender": "director", "work_item": "W1", "summary": "generator values are hardcoded"}]}
    dog.tick()
    record = state_of(dog)["milestones"]["M1"]
    assert not record["merged"] and record["gate"]["passed"] and record["gate"]["unresolved"] == ["W1"]
    assert "W1: generator values are hardcoded" in record["fix_instruction"]


def test_budget_questions_are_approved_only_under_the_api_spend_cap(wd):
    dog = wd()
    dog.tick()
    dog.dash.rows["r1"].update({"state": "paused_budget", "open_question": {"id": "q1", "kind": "budget"}})
    dog.dash.details["r1"] = {"usage_by_agent": [{"models": ["claude-opus-5-5"], "usd": 900.0}, {"models": ["gemini-3.8-flash"], "usd": 20.0}]}
    dog.tick()
    assert dog.dash.posts("/answer") == [{"text": "예산을 증액합니다. 계속 진행하세요.", "budget_usd": 30.0, "question_id": "q1"}]
    dog.dash.details["r1"]["usage_by_agent"][1]["usd"] = 80.0  # 80 + 30 is over the cap of 100; the subscription spend does not count
    dog.tick()
    assert len(dog.dash.posts("/answer")) == 1 and any("상한 100.0 USD 를 넘습니다" in a for a in dog.alerts)
    assert dog.module.api_spend([{"usage_by_agent": [{"models": ["unknown-model"], "usd": 5}, {"models": [], "usd": 2}]}], {}) == 7.0


def test_an_undeliverable_message_is_redelivered_once_and_then_reported(wd):
    dog = wd()
    dog.tick()
    dog.dash.rows["r1"].update({"state": "blocked", "dead_letters": 1})
    dog.dash.details["r1"] = {"usage_by_agent": [], "dead_letter_rows": [{"id": "m1", "type": "TASK", "to": "wkr:develop/core/alice", "error": "boom"}]}
    dog.tick()
    assert dog.dash.posts("/redeliver") == [{"message_id": "m1"}] and state_of(dog)["redelivered"] == ["r1:m1"]
    dog.tick()
    assert len(dog.dash.posts("/redeliver")) == 1
    assert any("재전달 뒤에도 모든 시도에서 실패했습니다" in a for a in dog.alerts) and any("배달 실패 메시지만 남기고 멈췄습니다" in a for a in dog.alerts)
    # a run that is over keeps its dead letters in the ledger: they are not sent again (the restart of the third
    # run cleared the list of what had been redelivered, and the cancelled run's eleven messages went out once more)
    dog.dash.rows["r1"]["state"] = "cancelled"
    dog.dash.details["r1"]["dead_letter_rows"].append({"id": "m2", "type": "REVIEW", "to": "ldr:develop/core", "error": "boom"})
    state = state_of(dog)
    state["redelivered"] = []
    dog.state_path.write_text(json.dumps(state), encoding="utf-8")
    dog.tick()
    assert len(dog.dash.posts("/redeliver")) == 1 and state_of(dog)["redelivered"] == []


def test_a_cancelled_run_is_started_again_and_a_dead_runtime_is_started(wd):
    dog = wd()
    dog.tick()
    dog.dash.rows["r1"]["state"] = "cancelled"
    dog.tick()
    assert state_of(dog)["milestones"]["M1"] == {"run": None, "merged": False, "previous_runs": ["r1"]}
    dog.tick()
    assert state_of(dog)["milestones"]["M1"]["run"] == "r2"
    dog.dash.up = False
    before = state_of(dog)["reports"]
    assert dog.tick() == 1 and dog.serve_calls() == ["start"]  # it did not come up: reported, the tick ends
    assert any("런타임이" in a for a in dog.alerts)
    # PR #14 review: the alert reaches the progress reports, not only this process and the host's log
    state = state_of(dog)
    assert state["reports"] == before + 1
    written = sorted((dog.dir / "reports").glob(f"{state['reports']:04d}-*.md"))
    assert len(written) == 1 and "런타임이" in written[0].read_text(encoding="utf-8")
    assert dog.tick() == 1 and state_of(dog)["reports"] == before + 1  # still down: not a report per tick
    assert dog.tick(True) == 1 and state_of(dog)["reports"] == before + 2  # asked for (--once-report): written


def test_at_the_end_of_the_window_the_run_is_cancelled_the_last_report_written_and_the_runtime_stopped(wd, repo):
    dog = wd()
    dog.tick()
    state = state_of(dog)
    state["started_at"] = dog.module.iso(dog.module.now() - timedelta(days=15))
    dog.state_path.write_text(json.dumps(state), encoding="utf-8")
    dog.tick()
    state = state_of(dog)
    assert state["finished"] and state["final_report"] and state["milestones"]["M1"]["cancelled_at_window_end"]
    assert dog.dash.posts("/cancel") == [{}] and dog.serve_calls() == ["stop"] and len(dog.dash.started) == 1
    reports = state["reports"]
    dog.tick()  # nothing more happens after the end
    assert state_of(dog)["reports"] == reports and len(dog.dash.started) == 1 and dog.serve_calls() == ["stop"]
    assert "test window over: no further runs are started" in (dog.dir / "watchdog.log").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------- the visual check of the gate
LOOK_PLAN = {"look": {"model": "m", "pictures": [{"file": "build/gate.ppm", "caption": "600틱 뒤"}],
                      "always": ["그림이 깨져 있지 않다."]},
             "milestones": [{"id": "M1", "look": ["타일 지도다.", "건물이 보인다."]}, {"id": "M2", "look": ["생산 줄이 보인다."]},
                            {"id": "M3"}]}


def looker(responder):
    """look.py with a scripted model in place of Claude."""
    from adw.agents.executor import AgentExecutor
    from adw.llm.catalog import ModelCatalog, ModelInfo
    from adw.llm.fake_provider import FakeProvider

    provider = FakeProvider(responder)
    catalog = ModelCatalog([ModelInfo(id="m", provider="fake", performance_score=50, price_in=1, price_out=2)])
    return load("look"), AgentExecutor({"fake": provider}, catalog, max_turns=6), provider


def findings(*met: str) -> list[dict]:
    return [{"criterion": i, "met": m, "seen": f"본 것 {i}"} for i, m in enumerate(met, 1)]


def test_the_gate_has_a_model_look_at_the_picture_and_compare_it_with_the_screen_criteria(tmp_path):
    """The organization's renderer drew triangles across the frame where a tile map belonged. Its tests and the
    gate asked only whether the picture was blank, and M1 would have been merged."""
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "gate.ppm").write_bytes(ppm(8, 4))
    assert lib.look_criteria(LOOK_PLAN, "M1") == ["그림이 깨져 있지 않다.", "타일 지도다.", "건물이 보인다."]
    assert lib.look_criteria(LOOK_PLAN, "M3")[-1] == "생산 줄이 보인다." and len(lib.look_criteria(LOOK_PLAN, "M3")) == 4  # what was drawn stays
    assert lib.look_criteria({"milestones": LOOK_PLAN["milestones"]}, "M1") == []  # a plan that does not look

    def sees_a_tile_map(request, step):
        if step == 0:
            assert "- build/gate.ppm: 600틱 뒤" in request.messages[0].content and "3. 건물이 보인다." in request.messages[0].content
            return [("submit", {"description": "안 보고 답함", "findings": findings("yes", "yes", "yes")})]
        if step == 1:  # it answered without looking: turned down
            assert "look at these pictures with `view_image` before you answer: ['build/gate.ppm']" in request.messages[-1].content
            return [("view_image", {"path": "build/gate.ppm"})]
        if step == 2:
            assert request.messages[-1].content.startswith("build/gate.ppm: 8x4 pixels")
            return [("submit", {"description": "바둑판 타일", "findings": findings("yes", "yes")})]
        assert "exactly one finding for each criterion 1 to 3; yours are numbered [1, 2]" in request.messages[-1].content
        return [("submit", {"description": "바둑판 타일 위에 건물", "findings": findings("yes", "yes", "cannot_tell")})]

    look, executor, _ = looker(sees_a_tile_map)
    result = look.check(LOOK_PLAN, "M1", tmp_path, executor=executor)
    assert (result["verdict"], result["exit_code"]) == ("pass", 0) and [f["met"] for f in result["findings"]] == ["yes", "yes", "cannot_tell"]
    text = look.render(result)
    assert text.startswith("화면 확인: 합격") and "그림으로 판단하지 못한 화면 기준:\n- 기준 3. 건물이 보인다." in text and "충족한 화면 기준: 1, 2" in text

    def sees_triangles(request, step):
        if step == 0:
            return [("view_image", {"path": "build/gate.ppm"})]
        return [("submit", {"description": "화면을 가로지르는 삼각형", "findings": findings("no", "no", "cannot_tell")})]

    look, executor, _ = looker(sees_triangles)
    result = look.check(LOOK_PLAN, "M1", tmp_path, executor=executor)
    text = look.render(result)
    assert (result["verdict"], result["exit_code"]) == ("fail", 1)
    assert "화면 확인: 불합격" in text and "모델이 그림에서 본 것: 화면을 가로지르는 삼각형" in text
    assert "어긋난 화면 기준:\n- 기준 1. 그림이 깨져 있지 않다.\n  그림에서 본 것: 본 것 1\n- 기준 2. 타일 지도다." in text

    # no picture: the build did not make one; the model is not asked
    look, executor, provider = looker(sees_triangles)
    missing = look.check(LOOK_PLAN, "M1", tmp_path / "elsewhere", executor=executor)
    assert missing["verdict"] == "fail" and "`build/gate.ppm` 이 없습니다" in missing["problem"] and provider.calls == []
    (tmp_path / "build" / "gate.ppm").write_bytes(b"not a picture")
    unreadable = look.check(LOOK_PLAN, "M1", tmp_path, executor=executor)
    assert unreadable["verdict"] == "fail" and "읽을 수 없습니다" in unreadable["problem"] and provider.calls == []
    (tmp_path / "build" / "gate.ppm").write_bytes(ppm(8, 4))

    # the model cannot be asked: no verdict, which is not a failure of the branch
    def no_model(request, step):
        raise RuntimeError("usage limit reached; token sk-ant-12345678")

    look, executor, _ = looker(no_model)
    undecided = look.check(LOOK_PLAN, "M1", tmp_path, executor=executor)
    assert (undecided["verdict"], undecided["exit_code"]) == ("undecided", lib.UNDECIDED == 75 and 75)
    assert "화면 확인: 판정 보류" in look.render(undecided) and "sk-ant" not in look.render(undecided)
    nothing = look.check({"milestones": [{"id": "M1"}]}, "M1", tmp_path, executor=executor)
    assert nothing["verdict"] == "pass" and "확인하지 않았습니다" in nothing["problem"]


def test_a_gate_step_without_a_verdict_neither_merges_the_branch_nor_orders_a_fix(wd, repo, tmp_path):
    gate = load("gate")
    plan_file = tmp_path / "plan.yaml"
    plan_file.write_text(yaml.safe_dump({**LOOK_PLAN, "acceptance": [{"name": "build", "run": "true"}]}, allow_unicode=True), encoding="utf-8")
    loaded = gate.load_plan(plan_file)
    commands = gate.acceptance_commands(loaded, "M1")
    assert [c["name"] for c in commands] == ["build", "화면 확인"] and commands[1]["local"] is None
    assert commands[1]["run"].endswith(f"look.py --plan {plan_file} --json build/look.json --milestone M1") and "/.venv/bin/python " in commands[1]["run"]
    assert [c["name"] for c in gate.acceptance_commands(loaded, "M1", look=False)] == ["build"]
    with pytest.raises(ValueError, match="load_plan"):
        gate.acceptance_commands(LOOK_PLAN, "M1")  # the criteria would be read from another file than the commands
    # in the watchdog: the visual step cannot reach the model at first
    decided = tmp_path / "decided"
    steps = [{"name": "present", "run": "test -f ok.txt"},
             {"name": "화면 확인", "run": f"sh -c 'test -f {decided} || exit 75'", "abstains": True}]
    dog = wd(acceptance=steps)
    remote = str(repo.parent / "remote.git")
    dog.tick()
    run_branch(repo, "r1")
    dog.dash.rows["r1"]["state"] = "finished"
    dog = wd_with(dog, wd)
    dog.plan["acceptance"] = steps
    assert dog.tick() == 0
    record = state_of(dog)["milestones"]["M1"]
    assert not record["merged"] and record["run"] == "r1" and "fix_runs" not in record and record["gate"]["undecided"] == ["화면 확인"]
    assert record["gate"]["failed"] == [] and any("판정을 내지 못했습니다" in a for a in dog.alerts)
    assert gate.undecided(dog.gate_result) == ["화면 확인"] and gate.failures(dog.gate_result) == [] and not dog.gate_result["passed"]
    report_text = sorted((dog.dir / "reports").glob("*.md"))[-1].read_text(encoding="utf-8")
    assert "| 화면 확인: `sh -c" in report_text and "| 75 |" in report_text
    decided.write_text("")
    dog = wd_with(dog, wd)
    dog.plan["acceptance"] = steps
    assert dog.tick() == 0 and state_of(dog)["milestones"]["M1"]["merged"] and sh("git", "show", "main:ok.txt", cwd=remote) == "r1"
    # a step without a verdict next to one that failed: the failure decides
    mixed = {"results": [{"name": "build", "exit_code": 2}, {"name": "화면 확인", "exit_code": 75, "abstained": True}], "undecided": ["화면 확인"]}
    assert gate.undecided(mixed) == [] and [r["name"] for r in gate.failures(mixed)] == ["build"]
    # only a step that may abstain can: a build that happens to exit with 75 has failed
    plain = gate.run_gate(repo, "adw/r1/_base", [{"name": "build", "run": "sh -c 'exit 75'", "timeout": 60}], tmp_path / "tree75")
    assert plain["undecided"] == [] and [r["name"] for r in gate.failures(plain)] == ["build"] and gate.undecided(plain) == []


def test_a_run_is_told_what_must_be_on_the_screen_and_what_the_model_saw_when_it_was_not(tmp_path):
    watchdog, gate = load("watchdog"), load("gate")
    plan_file = tmp_path / "plan.yaml"
    plan_file.write_text(yaml.safe_dump({**LOOK_PLAN, "common": "공통 조건", "acceptance": [
        {"name": "picture", "run": "./game --screenshot build/gate.ppm"}]}, allow_unicode=True), encoding="utf-8")
    loaded = gate.load_plan(plan_file)
    milestone = {"id": "M1", "title": "뼈대", "goal": "첫 목표"}
    text = watchdog.instruction_for(loaded, milestone)
    assert "- `./game --screenshot build/gate.ppm`\n" in text and "look.py" not in text and "None" not in text
    assert "화면 기준(그림을 보고 판정)" in text and "`build/gate.ppm`(600틱 뒤)" in text and "`view_image`" in text
    assert text.rstrip().endswith("1. 그림이 깨져 있지 않다.\n2. 타일 지도다.\n3. 건물이 보인다.")
    seen = "화면 확인: 불합격\n모델이 그림에서 본 것: 화면을 가로지르는 삼각형\n어긋난 화면 기준:\n- 기준 2. 타일 지도다.\n  그림에서 본 것: 격자가 없다"
    result = {"results": [{"name": "picture", "run": "./game --screenshot build/gate.ppm", "exit_code": 0, "output": ""},
                          {"name": "화면 확인", "run": "python look.py", "exit_code": 1, "output": "x" * 4000 + seen}]}
    fix = watchdog.fix_instruction(loaded, milestone, result, [])
    assert "병합 게이트의 화면 확인에서 불합격했다" in fix and seen in fix and "$ python look.py" not in fix
    assert "병합 게이트에서 실패한 명령" not in fix and fix.count("x") < 3100 and "2. 타일 지도다." in fix.split("수락 기준")[1]
    both = watchdog.fix_instruction(loaded, milestone, {"results": [{"name": "picture", "run": "./game", "exit_code": 3, "output": "segfault"},
                                                                     *result["results"][1:]]}, [])
    assert "$ ./game\n종료 코드 3\nsegfault" in both and "화면 확인에서 불합격했다" in both
    without = watchdog.instruction_for({"common": "", "acceptance": [{"run": "true"}], "milestones": []}, milestone)
    assert "화면 기준" not in without and without.rstrip().endswith("- `true`")


# ---------------------------------------------------------------------------- the operator's pause
def test_an_operator_pause_stops_the_runtime_and_nothing_is_started_gated_or_merged_until_the_resume(wd, repo, capsys):
    """Every hour the operator looks for problems; one that is found is fixed with the test paused, without
    waiting for the user (2026-11-18). A pause that the watchdog undoes at its next tick would be no pause: it
    must not start the runtime, and a finished run must wait with its gate for the rules the fix brings."""
    dog = wd()
    module, remote = dog.module, str(repo.parent / "remote.git")
    dog.tick()
    run_branch(repo, "r1")
    dog.dash.rows["r1"]["state"] = "finished"
    before = state_of(dog)["reports"]
    serve = dog.serve
    said = module.operator_pause(dog.home, serve, pause="게이트의 화면 검사를 고치는 중", keep_running=False, resume=False)
    assert "it reads the pause" in said and dog.serve_calls() == ["stop"]
    assert module.pause_in_force(dog.home)["runtime"] == "stopped"
    dog.dash.up = False  # the runtime is down, on purpose
    fresh = wd()
    fresh.dash = dog.dash
    assert fresh.tick() == 0 and fresh.serve_calls() == ["stop"]  # not started again
    state = state_of(fresh)
    assert not state["milestones"]["M1"]["merged"] and "gate" not in state["milestones"]["M1"]
    assert state["paused"]["reason"] == "게이트의 화면 검사를 고치는 중" and state["reports"] == before + 1
    text = sorted((fresh.dir / "reports").glob(f"{state['reports']:04d}-*.md"))[0].read_text(encoding="utf-8")
    assert "### 운영자가 일시정지한 기록" in text and "| 진행 중 | 멈춤 | 게이트의 화면 검사를 고치는 중 |" in text
    assert "런타임을 내렸고 조직은 일하지 않습니다" in text and "### 확인이 필요한 사항" in text
    assert wd().tick() == 0 and state_of(fresh)["reports"] == before + 1  # one report for the pause, not one per tick
    at = module.pause_in_force(dog.home)["at"]
    assert module.set_pause(dog.home, "다른 사유", keep_running=False)["at"] == at  # the pause began when it began
    # the resume: the pause is recorded, the runtime started, the finished run gated and merged
    # the resume starts the runtime itself: a tick that holds the lock at that moment must not leave it down
    assert "the runtime was started here" in module.operator_pause(dog.home, serve, pause=None, keep_running=False, resume=True)
    assert module.pause_in_force(dog.home) is None and dog.serve_calls() == ["stop", "start"]
    assert "was not paused" not in capsys.readouterr().out
    again = wd()
    again.dash = dog.dash
    assert again.tick() == 1 and again.serve_calls() == ["stop", "start", "start"]  # the runtime of the test never comes up...
    dog.dash.up = True
    assert again.tick() == 0  # ...here it has
    state = state_of(again)
    assert state["milestones"]["M1"]["merged"] and sh("git", "show", "main:ok.txt", cwd=remote) == "r1"
    assert state["paused"] is None and [p["reason"] for p in state["pauses"]] == ["다른 사유"]
    assert state["pauses"][0]["from"] == at and state["pauses"][0]["to"] >= at
    module.operator_pause(dog.home, serve, pause=None, keep_running=False, resume=True)
    assert "the test was not paused" in capsys.readouterr().out


def test_a_pause_that_keeps_the_organization_working_holds_only_the_start_the_gate_and_the_merge(wd, repo, monkeypatch):
    dog = wd()
    module = dog.module
    module.set_pause(dog.home, "수락 기준을 고치는 중", keep_running=True)
    assert dog.tick() == 0 and dog.dash.started == []  # no run is started while the rules are being changed
    assert any("조직은 계속 일합니다" in a for a in dog.alerts)
    module.end_pause(dog.home)
    dog = wd()
    dog.tick()
    assert dog.dash.started and state_of(dog)["milestones"]["M1"]["run"] == "r1"
    # held again while the run works: its budget question is still answered, its dead letters still redelivered
    module.set_pause(dog.home, "수락 기준을 고치는 중", keep_running=True)
    dog.dash.rows["r1"]["open_question"] = {"kind": "budget", "id": "q1"}
    dog.dash.rows["r1"]["state"] = "paused_budget"
    dog = wd_with(dog, wd)
    assert dog.tick() == 0 and dog.dash.posts("/answer")[0]["budget_usd"] == 30 and dog.serve_calls() == []
    # the run finishes: its branch waits
    run_branch(repo, "r1")
    dog.dash.rows["r1"].update({"state": "finished", "open_question": None})
    dog = wd_with(dog, wd)
    assert dog.tick() == 0 and "gate" not in state_of(dog)["milestones"]["M1"]
    # a pause set while the gate is running: the result is dropped, the branch is gated again after the resume
    module.end_pause(dog.home)
    real_gate = module.gate.run_gate

    def gate_during_which_the_operator_pauses(*args, **kwargs):
        module.set_pause(dog.home, "게이트 도중", keep_running=True)
        return real_gate(*args, **kwargs)

    monkeypatch.setattr(module.gate, "run_gate", gate_during_which_the_operator_pauses)
    dog = wd_with(dog, wd)
    assert dog.tick() == 0
    record = state_of(dog)["milestones"]["M1"]
    assert not record["merged"] and "gate" not in record and record["run"] == "r1"
    monkeypatch.setattr(module.gate, "run_gate", real_gate)
    module.end_pause(dog.home)
    dog = wd_with(dog, wd)
    assert dog.tick() == 0 and state_of(dog)["milestones"]["M1"]["merged"]
    assert [p["reason"] for p in state_of(dog)["pauses"]] == ["수락 기준을 고치는 중", "수락 기준을 고치는 중", "게이트 도중"]


def wd_with(previous, make):
    """A watchdog for the next tick (each tick is a process of its own) on the same fake dashboard."""
    dog = make()
    dog.dash = previous.dash
    return dog


def test_a_state_file_written_at_once_keeps_a_dying_tick_from_starting_a_milestone_twice(wd, monkeypatch):
    dog = wd()

    def dies(*args, **kwargs):
        raise KeyboardInterrupt  # the tick is killed while it writes its report

    monkeypatch.setattr(dog, "write_report", dies)
    with pytest.raises(KeyboardInterrupt):
        dog.tick()
    assert state_of(dog)["milestones"]["M1"]["run"] == "r1"
    after = wd_with(dog, wd)
    assert after.tick() == 0 and len(after.dash.started) == 1


# ---------------------------------------------------------------------------- the hourly look
def seen_ok(health, **changes) -> dict:
    at = health.now()
    seen = {"at": health.iso(at), "pause": None, "finished": False, "started_at": health.iso(at - timedelta(days=1)),
            "attempts": 1, "reports": 50, "milestones": {"M1": "running"}, "milestone": "M1", "run": "r1",
            "dashboard": True, "dashboard_failures": [], "serve": "active", "timer": "active", "tick_result": "success",
            "tick_active": "inactive",
            "watchdog_log_minutes": 10, "not_pushed": 0,
            "row": {"state": "in_progress", "messages": 900, "work_items": {"approved": 87, "total": 91}, "cost_usd": 183.9,
                    "errors": 8, "dead_letters": 0, "pending_messages": 1, "paused_until": None},
            "question": None, "last_message": health.iso(at - timedelta(minutes=20)), "inflight": 1,
            "mirror_error": None, "mirror_held": [], "report": "0050-20261118-1908.md", "alerts": [],
            "disk_free_gb": 19.9, "swap_free_mb": 2600, "mem_available_mb": 250, "git": [2, 56], "adw_cli": True}
    for key, value in changes.items():
        if key == "row" and isinstance(value, dict):
            seen["row"] = {**seen["row"], **value}
        else:
            seen[key] = value
    return seen


def test_the_hourly_look_names_what_stopped_the_first_two_starts_and_stays_quiet_when_the_run_moves():
    health = load("health")
    codes = lambda seen, previous=None: [code for code, _ in health.judge(seen, previous)]  # noqa: E731
    assert codes(seen_ok(health)) == []
    assert "VERDICT: OK" in health.render(seen_ok(health), None, [])
    # the first start: a git that cannot merge (errors by the dozen); the second: one task nobody could deliver
    assert codes(seen_ok(health, git=[2, 34])) == ["env"]
    previous = seen_ok(health, row={"errors": 8})
    assert codes(seen_ok(health, row={"errors": 30}), previous) == ["errors-rising"]
    blocked = seen_ok(health, row={"state": "blocked", "dead_letters": 1},
                      alerts=["M1: run r1 이 배달 실패 메시지만 남기고 멈췄습니다."])
    assert codes(blocked) == ["blocked", "dead-letters", "alert"]
    text = health.render(blocked, None, health.judge(blocked, None))
    assert "VERDICT: PROBLEM alert blocked dead-letters" in text and "! blocked: run 이 배달 실패 메시지만 남기고 멈췄습니다" in text
    # what else needs the operator
    assert codes(seen_ok(health, serve="failed", dashboard=False, row=None)) == ["runtime-down"]
    assert codes(seen_ok(health, timer="inactive")) == ["watchdog-down"]
    assert codes(seen_ok(health, tick_result="exit-code")) == ["watchdog-down"]
    assert codes(seen_ok(health, adw_cli=False)) == ["env"]
    assert codes(seen_ok(health, disk_free_gb=1.2)) == ["disk"]
    assert codes(seen_ok(health, not_pushed=2)) == ["report-push"]
    assert codes(seen_ok(health, mirror_held=["adw/ledger-t3"])) == ["mirror"]
    assert codes(seen_ok(health, row=None)) == ["run-missing"]
    assert codes(seen_ok(health, question="clarification")) == ["question"]
    quiet = seen_ok(health)
    quiet["last_message"] = health.iso(health.now() - timedelta(minutes=200))
    assert codes(quiet) == ["silent"]
    # waiting that is part of the run: a usage limit, and a budget question the watchdog answers at its next tick
    assert codes(seen_ok(health, row={"state": "paused_usage_limit", "paused_until": "2026-11-18T21:00:00+00:00"})) == []
    asked = seen_ok(health, row={"state": "paused_budget"}, question="budget")
    assert codes(asked) == []
    earlier = {**seen_ok(health, row={"state": "paused_budget"}), "state_since": health.iso(health.now() - timedelta(minutes=90))}
    assert codes(asked, earlier) == ["budget-wait"]
    # the operator's own pause is named at every look until the test is resumed; the runtime it stopped is no finding
    paused = seen_ok(health, serve="inactive", dashboard=False, row=None, run="r1",
                     pause={"at": health.iso(health.now() - timedelta(minutes=45)), "reason": "게이트를 고치는 중", "runtime": "stopped"},
                     alerts=["운영자가 2026-11-18 부터 테스트를 일시정지했습니다. 사유: 게이트를 고치는 중."])
    found = health.judge(paused, None)
    assert [code for code, _ in found] == ["paused"] and "45분째" in found[0][1] and "게이트를 고치는 중" in found[0][1]
    held = seen_ok(health, pause={"at": health.iso(), "reason": "수락 기준", "runtime": "running"}, serve="failed", dashboard=False, row=None)
    assert codes(held) == ["paused", "runtime-down"]  # the organization was to work on: its runtime is down
    assert codes(seen_ok(health, finished=True, serve="inactive", dashboard=False, row=None)) == []
    assert "VERDICT: FINISHED" in health.render(seen_ok(health, finished=True), None, [])


def test_one_request_the_dashboard_turns_down_is_not_a_runtime_that_is_down(monkeypatch):
    """2026-11-19 10:39: the check asked once, was turned down within a second and reported `runtime-down`. The
    runtime was working: forty requests two minutes later were all answered."""
    health = load("health")
    answers = [(None, "HTTP 400: {\"error\": \"'W1/develop'\"}"), ({"runs": [], "health": {}}, None)]
    waits: list[float] = []
    monkeypatch.setattr(health, "fetch", lambda path, timeout=30: answers.pop(0))
    monkeypatch.setattr(health.time, "sleep", waits.append)
    overview, failures = health.fetch_overview()
    assert overview == {"runs": [], "health": {}} and failures == ["HTTP 400: {\"error\": \"'W1/develop'\"}"] and waits == [10]
    seen = seen_ok(health, dashboard_failures=failures)
    assert health.judge(seen, None) == []  # noted, not a problem
    assert "참고: 대시보드가 1번 실패한 뒤 응답했습니다: HTTP 400" in health.render(seen, None, []) and "VERDICT: OK" in health.render(seen, None, [])
    # down is when it does not answer three times in a row; the verdict says what the requests met
    monkeypatch.setattr(health, "fetch", lambda path, timeout=30: (None, "URLError: <urlopen error [Errno 111] Connection refused>"))
    overview, failures = health.fetch_overview()
    assert overview is None and len(failures) == 3 and waits == [10, 10, 10]
    down = seen_ok(health, dashboard=False, dashboard_failures=failures, row=None)
    found = health.judge(down, None)
    assert [code for code, _ in found] == ["runtime-down"] and "요청 실패: URLError" in found[0][1] and "Connection refused" in found[0][1]


def test_the_hourly_look_reads_the_alerts_of_the_newest_report(tmp_path):
    health = load("health")
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "0001-a.md").write_text("# 진행 보고 0001\n\n### 확인이 필요한 사항\n\n- 옛 문제\n", encoding="utf-8")
    (reports / "0002-b.md").write_text("# 진행 보고 0002\n\n## 2. run\n\n### 확인이 필요한 사항\n\n- M1: 재전달 뒤에도 실패했습니다.\n"
                                       "- 둘째\n\n## 3. 이번 보고의 변경 사항\n\n- 변경\n", encoding="utf-8")
    assert health.newest_report(reports) == ("0002-b.md", ["M1: 재전달 뒤에도 실패했습니다.", "둘째"])
    assert health.newest_report(tmp_path / "none") == (None, [])


def test_the_plan_and_the_seed_of_the_third_run_are_consistent():
    gate = load("gate")
    real = gate.load_plan(SCRIPTS / "milestones.yaml")
    assert [m["id"] for m in real["milestones"]] == ["M1", "M2", "M3", "M4", "M5", "M6"]
    commands = gate.acceptance_commands(real, "M1")
    assert any("tools/package.py --all" in c["run"] for c in commands) and any("verify_build.py" in c["run"] for c in commands)
    config = yaml.safe_load((SCRIPTS / "seed" / ".adw" / "config.yaml").read_text(encoding="utf-8"))
    allowed = config["tools"]["allowed_commands"]
    for command in commands[:-1]:  # every command the instruction lists can be run by a Worker
        local = command["local"].split()
        assert any(local[:len(entry.split())] == entry.split() for entry in allowed), command["local"]
    # the last step looks at a picture that an earlier command made, against what the goal of the milestone promises
    assert commands[-1]["name"] == "화면 확인" and commands[-1]["local"] is None
    for picture in real["look"]["pictures"]:
        assert any(f"--screenshot {picture['file']}" in c["run"] for c in commands[:-1]), picture
    assert len(lib.look_criteria(real, "M1")) == 5 and "격자 지도" in lib.look_criteria(real, "M1")[1]
    # no more than the goal says: a floor of one colour and ore that lies scattered are a correct picture
    assert "한 가지 색이어도 된다" in lib.look_criteria(real, "M1")[1] and "무리" not in lib.look_criteria(real, "M1")[2]
    assert len(lib.look_criteria(real, "M3")) == 9 and lib.look_criteria(real, "M6") == lib.look_criteria(real, "M3")
    rules = (SCRIPTS / "seed" / ".adw" / "rules" / "build.md").read_text(encoding="utf-8")
    assert "`view_image`" in rules and "빈 화면이 아니다" in rules
    assert config["git"]["create_pr"] is False and config["workflow"]["ownership"] == "enforce" and config["checks"]["gate"] is True
    assert config["messenger"]["file"]["mirror"]["branch"] != "adw/ledger"  # the second run's ledger is not restored
    text = (SCRIPTS / "seed" / ".adw" / "rules" / "build.md").read_text(encoding="utf-8") + (SCRIPTS / "seed" / "AGENTS.md").read_text(encoding="utf-8")
    assert "Vulkan" in text and "C++20" in text and "GitHub Actions" in text
    for target in ("linux-x86_64", "windows-x86_64", "macos-arm64", "macos-x86_64"):
        assert (SCRIPTS / "seed" / "cmake" / "toolchains" / f"zig-{target}.cmake").exists()
    manifest = json.loads((SCRIPTS / "seed" / "third_party.json").read_text(encoding="utf-8"))
    assert {p["name"] for p in manifest["packages"]} >= {"glfw", "glfw-macos-prebuilt", "vulkan-headers", "volk", "moltenvk-macos-prebuilt"}


def test_the_collector_reads_annotated_file_names_and_separates_billed_from_nominal_cost(tmp_path, monkeypatch):
    """Two figures of the second run's report were artifacts of the collector: "60% of submissions claim files they
    never wrote" (annotated names compared as raw strings) and one "cost" that added an estimate for subscription
    turns to real API charges."""
    spec = importlib.util.spec_from_file_location("collect_t3", SCRIPTS.parent / "test2" / "collect.py")
    collect = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(collect)
    assert [collect.claimed_path(t) for t in ("src/a.py (created)", "deleted: docs/x.md", "`./tests/t.py`", "src/b.py - new module")] == [
        "src/a.py", "docs/x.md", "tests/t.py", "src/b.py"]
    ledger, traces, out = tmp_path / "ledger", tmp_path / "traces", tmp_path / "out"
    ledger.mkdir()
    (traces / "r1").mkdir(parents=True)

    def msg(seq, type_, sender, to, **kw):
        usage = kw.pop("usage", None)
        return json.dumps({"v": 1, "k": "msg", "seq": seq, "ts": f"2026-11-11T00:00:{seq:02d}+00:00",
                           "env": {"id": f"m{seq}", "run": "r1", "type": type_, "sender": sender, "to": to,
                                   "work_item": kw.pop("work_item", None), "summary": "s", "payload": kw, "usage": usage}})

    (ledger / "r1.jsonl").write_text("\n".join([
        msg(1, "DIRECTIVE", "user", "director", instruction="x", base_branch="main"),
        msg(2, "TASK", "ldr:d/t", "wkr:d/t/a", work_item="W1/d/t/K1", kind="work"),
        msg(3, "SUBMISSION", "wkr:d/t/a", "ldr:d/t", work_item="W1/d/t/K1", files_changed=["src/a.py (created)", "ghost.py"],
            usage={"model": "claude-sonnet-5", "usd": 2.0, "input_tokens": 10, "output_tokens": 1}),
        msg(4, "TASK", "ldr:d/t", "wkr:d/t/a", work_item="W1/d/t/K1", kind="conflict"),
        msg(5, "ARBITRATION", "mgr:d", "log", work_item="W1/d/t/K1", decision="revise", reviewer="ldr:d/t"),
        msg(6, "REVIEW", "ldr:d/t", "wkr:d/t/a", work_item="W1/d/t/K1", verdict="APPROVE", forced=True,
            usage={"model": "gemini-3.8-flash", "usd": 0.5, "input_tokens": 10, "output_tokens": 1}),
        msg(7, "ERROR", "runtime", "user", kind="handler", dead_letter=True),
        msg(8, "STATUS", "runtime", "log", kind="reassign", changes=[]),
    ]) + "\n", encoding="utf-8")
    (traces / "r1" / "wkr_d_t_a.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"k": "turn_start", "agent": "wkr:d/t/a", "model": "claude-sonnet-5", "provider": "anthropic"},
        {"k": "turn_start", "agent": "ldr:d/t", "model": "gemini-3.8-flash", "provider": "gemini"},
        {"k": "audit", "agent": "wkr:d/t/a", "tool": "write_file", "target": "./src/a.py"}]) + "\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["collect.py", "--ledger", str(ledger), "--traces", str(traces), "--out", str(out),
                                      "--repo", str(tmp_path / "none")])
    assert collect.main() == 0
    row = next(csv.DictReader((out / "submissions.csv").open(encoding="utf-8")))
    assert (row["claimed_files"], row["written_files"], row["claimed_not_written"]) == ("2", "1", "1")  # only ghost.py
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["review_limit"] == {"arbitrations": {"revise": 1}, "forced_approvals": 1}
    assert summary["conflict_task_share"] == 0.5 and summary["dead_letters"] == 1 and summary["reassignments"] == 1
    assert (summary["cost_billed_usd"], summary["cost_subscription_nominal_usd"], summary["cost_usd"]) == (0.5, 2.0, 2.5)


# ---------------------------------------------------------------------------- starting over, and not starting at all
def test_a_restart_cancels_the_run_keeps_the_start_as_a_record_and_opens_a_new_window(wd, repo):
    """The first start on the test host stopped on the host's git. Starting over is one command: the run is
    cancelled, the window is counted anew, the reports go on and say why."""
    dog = wd()
    assert dog.tick() == 0
    first = state_of(dog)
    assert first["milestones"]["M1"]["run"] == "r1" and first["started_at"] and first["reports"] == 1
    assert dog.tick(restart="호스트의 git 2.34 가 병합을 실행하지 못함") == 0
    state = state_of(dog)
    assert dog.dash.posts("/r1/cancel") == [{}]
    assert state["attempts"] == [{"started_at": first["started_at"], "ended_at": state["attempts"][0]["ended_at"],
                                  "reason": "호스트의 git 2.34 가 병합을 실행하지 못함", "runs": ["r1"]}]
    assert state["milestones"]["M1"] == {"run": "r2", "merged": False}  # the same tick starts the first milestone again
    assert state["started_at"] >= state["attempts"][0]["ended_at"] and state["redelivered"] == []
    assert state["reports"] == 2  # the numbering goes on
    text = sorted((dog.dir / "reports").glob("0002-*.md"))[0].read_text(encoding="utf-8")
    assert "### 다시 시작한 기록" in text and "지금은 2번째 시작" in text
    assert "| 1 | " in text and "`r1`" in text and "호스트의 git 2.34 가 병합을 실행하지 못함" in text
    # a finished test can be started over as well
    state["finished"], state["final_report"] = True, True
    dog.state_path.write_text(json.dumps(state), encoding="utf-8")
    assert dog.tick() == 0 and len(dog.dash.started) == 2
    assert dog.tick(restart="again") == 0
    state = state_of(dog)
    assert not state["finished"] and "final_report" not in state and len(state["attempts"]) == 2 and len(dog.dash.started) == 3


def test_a_restart_is_refused_once_a_milestone_is_merged(wd, repo):
    dog = wd()
    dog.tick()
    run_branch(repo, "r1")
    dog.dash.rows["r1"]["state"] = "finished"
    dog.tick()
    before = state_of(dog)
    assert before["milestones"]["M1"]["merged"]
    assert dog.tick(restart="start over") == 0
    state = state_of(dog)
    assert state["attempts"] == [] and state["milestones"]["M1"]["merged"] and state["started_at"] == before["started_at"]
    assert any("다시 시작하지 않았습니다" in a for a in dog.alerts)


def test_no_run_is_started_on_a_host_that_has_not_passed_the_preflight(wd, monkeypatch):
    """`안 되면 동작시키지 말고 조치를 먼저 요구한다`: the watchdog starts nothing and says what is missing."""
    dog = wd(require_preflight=True)
    assert dog.tick() == 0
    assert dog.dash.started == [] and state_of(dog)["started_at"] is None
    assert any("사전 점검을 실행한 기록이 없습니다" in a for a in dog.alerts)
    report_text = sorted((dog.dir / "reports").glob("0001-*.md"))[0].read_text(encoding="utf-8")
    assert "run 을 시작하지 않았습니다" in report_text
    result = {"at": "2026-11-17T00:00:00+00:00", "passed": False, "rehearsal": False,
              "checks": [{"name": "git", "ok": False, "required": True, "detail": "git 2.34.1", "action": "upgrade"}]}
    (dog.home / "preflight.json").write_text(json.dumps(result), encoding="utf-8")
    dog.alerts.clear()
    dog.tick()
    assert dog.dash.started == [] and any("사전 점검을 통과하지 못했습니다(git)" in a for a in dog.alerts)
    (dog.home / "preflight.json").write_text(json.dumps({**result, "passed": True, "rehearsal": False, "checks": []}), encoding="utf-8")
    dog.alerts.clear()
    dog.tick()
    assert dog.dash.started == [] and any("리허설을 실행하지 않음" in a for a in dog.alerts)  # the quick checks alone do not count
    (dog.home / "preflight.json").write_text(json.dumps({**result, "passed": True, "rehearsal": True, "checks": []}), encoding="utf-8")
    dog.alerts.clear()
    dog.tick()
    assert len(dog.dash.started) == 1 and dog.alerts == []
    # a git that cannot merge stops the next start whatever the stored result says
    monkeypatch.setattr(dog.module.preflight, "quick", lambda: ["git 2.34.1: 병합에 2.38 이상이 필요합니다. 조치: upgrade"])
    dog.dash.rows["r1"]["state"] = "cancelled"
    dog.tick()
    dog.tick()
    assert len(dog.dash.started) == 1 and any("git 2.34.1" in a for a in dog.alerts)


def test_the_preflight_reads_versions_links_and_a_broken_environment(tmp_path, monkeypatch):
    preflight = load("preflight")
    assert preflight.version_tuple("git version 2.34.1") == (2, 34, 1) and preflight.version_tuple("cmake version 4.4.5\n") == (4, 4, 5)
    assert preflight.version_tuple("nothing") == ()
    assert preflight.check_git().ok  # this machine runs the test suite: its git merges
    answers = {"--version": (0, "git version 2.34.1\n")}
    monkeypatch.setattr(preflight, "run", lambda argv, **kw: answers.get(argv[-1], (0, "")))
    old = preflight.check_git()
    assert not old.ok and "2.34.1" in old.detail and "ppa:git-core/ppa" in old.action
    assert preflight.quick() and "조치:" in preflight.quick()[0]
    # an environment whose python is the system's unversioned link breaks when the default changes
    bin_dir = tmp_path / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python").symlink_to("/usr/bin/python3")
    assert preflight.link_chain(bin_dir / "python")[0] == "/usr/bin/python3"
    monkeypatch.setattr(preflight, "run", lambda argv, **kw: (0, "3.12.1\n"))
    moving = preflight.check_environment("env", bin_dir / "python", ["yaml"], "rebuild")
    assert not moving.ok and "버전 없는 /usr/bin/python3" in moving.detail and moving.action == "rebuild"
    monkeypatch.setattr(preflight, "run", lambda argv, **kw: (1, "ModuleNotFoundError: No module named 'yaml'\n"))
    assert "No module named 'yaml'" in preflight.check_environment("env", bin_dir / "python", ["yaml"], "rebuild").detail
    assert not preflight.check_environment("env", tmp_path / "missing" / "python", ["yaml"], "rebuild").ok
    assert preflight.stored(tmp_path) is None
    (tmp_path / "preflight.json").write_text('{"passed": true}', encoding="utf-8")
    assert preflight.stored(tmp_path) == {"passed": True}


def test_the_preflight_measures_what_an_agent_turn_carries():
    """The preflight called `claude -p` and was content with "ok". The agents' sessions meanwhile carried the
    connectors of the logged-in account: 111,000 input tokens on every model call. The probe is now a turn made
    the way the runtime makes them, and a host where the smallest turn is that heavy does not pass."""
    pf = load("preflight")
    ok, seen, action = pf.turn_result(0, 'a warning line\n{"verdict": "APPROVE", "input_tokens": 1851}\n')
    assert ok and "1,851 토큰" in seen and action is None
    ok, seen, action = pf.turn_result(0, '{"verdict": "APPROVE", "input_tokens": 222914}')
    assert not ok and "222,914 토큰" in seen and "MCP 서버" in action
    ok, seen, action = pf.turn_result(1, "Traceback ...\nAgentError: not logged in (token sk-ant-12345678)")
    assert not ok and "실패했습니다" in seen and "sk-ant" not in seen and "claude setup-token" in action
    assert not pf.turn_result(0, '{"verdict": "REJECT", "input_tokens": 900}')[0] and not pf.turn_result(0, "")[0]
    # the probe is the code of the runtime, not a copy of its options
    assert "ClaudeCodeProvider()" in pf.TURN_PROBE and "AgentExecutor" in pf.TURN_PROBE


def test_the_seed_carries_the_x11_headers_and_is_refreshed_with_a_commit_on_top(repo, tmp_path, monkeypatch):
    """The Linux archive is cross-built and reads nothing of the host, so the X11 headers GLFW needs are part of
    the seed. An existing seed branch is brought up to date by a commit, never when it holds the organization's work."""
    seed = load("seed_repo")
    source = tmp_path / "usr-include-X11"
    for name in seed.X11_NEEDED:
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(f"/* {name} */\n")
    monkeypatch.setattr(seed, "X11_SOURCE", source)
    monkeypatch.setattr(seed, "host_packages", lambda files: {"libx11-dev": "2:1.7.5"})
    third = tmp_path / "third_party"
    (third / "glfw").mkdir(parents=True)
    (third / "glfw" / "LICENSE.md").write_text("zlib\n")
    (third / "VERSIONS.json").write_text(json.dumps({"fetched_at": "t", "packages": [{"name": "glfw", "version": "3.4"}]}))

    def seed_main(*argv: str) -> int:
        monkeypatch.setattr(sys, "argv", ["seed_repo.py", "--game", str(repo), "--branch", "t3/main", *argv])
        return seed.main()

    assert seed_main("--third-party", str(third)) == 0
    files = sh("git", "ls-tree", "-r", "--name-only", "t3/main", cwd=repo).split()
    assert "third_party/x11/include/X11/Xlib.h" in files and "third_party/x11/include/X11/extensions/Xrandr.h" in files
    assert "third_party/glfw/LICENSE.md" in files and "third_party/x11/README.md" in files
    versions = json.loads(sh("git", "show", "t3/main:third_party/VERSIONS.json", cwd=repo))
    assert [p["name"] for p in versions["packages"]] == ["glfw", "x11-headers"]
    assert versions["packages"][1]["packages"] == {"libx11-dev": "2:1.7.5"} and versions["packages"][1]["files"] == len(seed.X11_NEEDED)
    first = sh("git", "rev-parse", "t3/main", cwd=repo)
    assert seed_main() == 0 and sh("git", "rev-parse", "t3/main", cwd=repo) == first  # exists: left alone
    assert seed_main("--refresh") == 0 and sh("git", "rev-parse", "t3/main", cwd=repo) == first  # nothing changed
    (source / "Xlib.h").write_text("/* a newer Xlib.h */\n")
    assert seed_main("--refresh") == 0
    second = sh("git", "rev-parse", "t3/main", cwd=repo)
    assert second != first and sh("git", "rev-parse", "t3/main~1", cwd=repo) == first  # a commit on top, no rewrite
    assert sh("git", "show", "t3/main:third_party/x11/include/X11/Xlib.h", cwd=repo) == "/* a newer Xlib.h */"
    assert "third_party/glfw/LICENSE.md" in sh("git", "ls-tree", "-r", "--name-only", "t3/main", cwd=repo)  # kept, not downloaded
    # a branch that holds work of the organization is not touched
    sh("git", "checkout", "-q", "t3/main", cwd=repo)
    (repo / "game.cpp").write_text("int main() {}\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "M1: work", cwd=repo)
    sh("git", "checkout", "-q", "main", cwd=repo)
    with pytest.raises(SystemExit, match="not seed commits"):
        seed_main("--refresh")
    # a host without the headers is told what to install
    monkeypatch.setattr(seed, "X11_SOURCE", tmp_path / "nowhere")
    with pytest.raises(SystemExit, match="apt-get install -y libx11-dev"):
        seed.add_x11_headers(tmp_path / "tree")

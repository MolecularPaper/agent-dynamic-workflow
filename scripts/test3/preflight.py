#!/usr/bin/env python3
"""Is this host ready to run the third test? Check before anything is started, and say what to do when not.

The first start on the test host failed on things nothing had checked: git 2.34 could not run the merges ADW
uses (the run stopped an hour in, with every merge failing), the environments hung on ``/usr/bin/python3`` and
broke when the system's default Python changed, and the build contract had never been carried out on that
machine. A run is not started on a host that has not passed this check: ``watchdog.py`` reads the result
(``$T3_HOME/preflight.json``) when the plan sets ``require_preflight``.

    preflight.py                    the quick checks (seconds, one small model call)
    preflight.py --rehearsal        also carry out the build contract end to end (rehearsal/run.sh: the gate's
                                    commands, four cross builds, the archive check, a report with pictures)
    preflight.py --no-model-call    skip the model call (it spends a little of the plan's usage)

Exit code 0: every required check passed. Otherwise 1, with one line per failure and the action it needs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import iso, run, scrub  # noqa: E402

ADW_REPO = HERE.parents[1]
HOME = Path(os.environ.get("T3_HOME", Path.home() / "adw-test3"))
MIN_GIT = (2, 38)
ZIG_VERSION = "0.13.0"
RESULT = "preflight.json"
# an environment linked to one of these breaks when the system's default Python changes (it did on the test host)
UNVERSIONED_PYTHONS = ("/usr/bin/python3", "/usr/bin/python", "/usr/local/bin/python3", "/usr/local/bin/python")
APT = "sudo apt-get install -y"


class Check:
    """One line of the result: ``ok`` False fails the preflight unless ``required`` is False (then it is a note)."""

    def __init__(self, name: str, ok: bool, detail: str, action: str = "", required: bool = True) -> None:
        self.name, self.ok, self.detail, self.action, self.required = name, ok, detail, action, required

    def as_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "required": self.required, "detail": self.detail, "action": self.action}


def version_tuple(text: str) -> tuple[int, ...]:
    found = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    return tuple(int(part) for part in found.groups() if part is not None) if found else ()


def link_chain(path: Path) -> list[str]:
    """Every path a symbolic link leads through, in order (``venv/bin/python`` -> ... -> the interpreter)."""
    chain: list[str] = []
    while path.is_symlink() and len(chain) < 16:
        target = os.readlink(path)
        path = Path(target) if os.path.isabs(target) else path.parent / target
        chain.append(str(path))
    return chain


# ---------------------------------------------------------------------------- the checks
def check_git() -> Check:
    """The version, and one real merge the way ADW does it (a version string can lie, a merge cannot)."""
    code, out = run(["git", "--version"])
    version = version_tuple(out) if code == 0 else ()
    upgrade = "sudo add-apt-repository -y ppa:git-core/ppa && sudo apt-get update && sudo apt-get install -y git"
    if not version:
        return Check("git", False, "git 을 실행할 수 없습니다", f"{APT} git")
    shown = ".".join(map(str, version))
    if version[:2] < MIN_GIT:
        return Check("git", False, f"git {shown}: ADW 의 병합(git merge-tree --write-tree)은 {MIN_GIT[0]}.{MIN_GIT[1]} 이상이 필요합니다",
                     upgrade)
    with tempfile.TemporaryDirectory(prefix="adw-preflight-") as tmp:
        ident = ["-c", "user.name=preflight", "-c", "user.email=preflight@example.invalid"]
        steps = [["git", "init", "-q", "-b", "main", tmp],
                 ["git", "-C", tmp, *ident, "commit", "-q", "--allow-empty", "-m", "base"],
                 ["git", "-C", tmp, "branch", "side"],
                 ["git", "-C", tmp, *ident, "commit", "-q", "--allow-empty", "-m", "main moves"]]
        for argv in steps:
            code, out = run(argv)
            if code != 0:
                return Check("git", False, f"git {shown}: 시험 저장소를 만들지 못했습니다 ({out.strip()[:120]})", upgrade)
        code, out = run(["git", "-C", tmp, "merge-tree", "--write-tree", "--name-only", "--no-messages", "main", "side"])
        if code != 0 or not out.strip():
            return Check("git", False, f"git {shown}: merge-tree --write-tree 가 실패했습니다 ({out.strip()[:160]})", upgrade)
    return Check("git", True, f"git {shown}, merge-tree --write-tree 동작")


def check_environment(name: str, python: Path, modules: list[str], rebuild: str) -> Check:
    """An environment imports what it must and does not hang on a path whose meaning the system can change."""
    if not python.exists():
        return Check(name, False, f"{python} 가 없습니다", rebuild)
    code, out = run([str(python), "-c", "import sys, " + ", ".join(modules) + "; print(sys.version.split()[0])"])
    if code != 0:
        return Check(name, False, f"{python} 에서 모듈을 불러오지 못했습니다: {out.strip().splitlines()[-1][:160] if out.strip() else ''}", rebuild)
    moving = [link for link in link_chain(python) if link in UNVERSIONED_PYTHONS]
    if moving:
        return Check(name, False, f"{python} 가 버전 없는 {moving[0]} 에 연결되어 있습니다. 시스템 기본 Python 이 바뀌면 환경이 깨집니다", rebuild)
    return Check(name, True, f"Python {out.strip()} ({python.resolve()})")


def check_tools(venv: Path) -> Check:
    env = {"PATH": f"{venv / 'bin'}:{os.environ.get('PATH', '')}"}
    code, out = run([str(venv / "bin" / "python"), "-m", "ziglang", "version"])
    if code != 0 or out.strip() != ZIG_VERSION:
        return Check("교차 컴파일 도구", False, f"Zig {ZIG_VERSION} 이 아닙니다 ({out.strip()[:80]})",
                     f"bash {HERE / 'host_setup.sh'}")
    missing = [tool for tool in ("cmake", "ninja", "python3") if shutil.which(tool, path=env["PATH"]) is None]
    missing += [tool for tool in ("g++", "glslangValidator", "xvfb-run", "zip") if shutil.which(tool) is None]
    if missing:
        return Check("교차 컴파일 도구", False, f"없는 도구: {', '.join(missing)}",
                     f"{APT} build-essential glslang-tools xvfb xauth zip unzip && bash {HERE / 'host_setup.sh'}")
    code, out = run(["cmake", "--version"], env=env)
    return Check("교차 컴파일 도구", True, f"Zig {ZIG_VERSION}, cmake {'.'.join(map(str, version_tuple(out)))}, ninja, g++, glslangValidator")


def check_x11_headers() -> Check:
    import seed_repo

    missing = [name for name in seed_repo.X11_NEEDED if not (seed_repo.X11_SOURCE / name).is_file()]
    return Check("X11 헤더", not missing, "GLFW 의 X11 백엔드가 쓰는 헤더가 있습니다" if not missing else f"없는 헤더: {missing}",
                 f"{APT} {seed_repo.X11_PACKAGES}")


def check_vulkan() -> Check:
    icd = sorted(Path("/usr/share/vulkan/icd.d").glob("lvp_icd*.json")) if Path("/usr/share/vulkan/icd.d").is_dir() else []
    loader = any(list(Path(d).glob("libvulkan.so.1*")) for d in ("/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu", "/usr/lib64", "/usr/lib"))
    if not icd or not loader:
        return Check("소프트웨어 Vulkan", False, "Mesa lavapipe 드라이버나 Vulkan 로더가 없습니다", f"{APT} mesa-vulkan-drivers libvulkan1")
    return Check("소프트웨어 Vulkan", True, f"lavapipe ({icd[0].name})")


MAX_TURN_TOKENS = 20_000  # input tokens of the smallest agent turn; with the account's connectors it was 220,000
TURN_PROBE = """
import asyncio, json
from adw.agents.executor import AgentExecutor
from adw.agents.schemas import ReviewDecision
from adw.llm.catalog import ModelCatalog, ModelInfo
from adw.llm.claude_code_provider import ClaudeCodeProvider

async def main():
    catalog = ModelCatalog([ModelInfo(id="claude-haiku-4-5", provider="anthropic", performance_score=70, price_in=1, price_out=5)])
    out, usage = await AgentExecutor({"anthropic": ClaudeCodeProvider()}, catalog, max_turns=5).run(
        agent="preflight", model="claude-haiku-4-5", system="You review changes.",
        prompt="The change is trivially correct. Approve it with a one-word comment.", output=ReviewDecision)
    print(json.dumps({"verdict": out.verdict.value, "input_tokens": usage.input_tokens}))

asyncio.run(main())
"""


def turn_result(code: int, out: str) -> tuple[bool, str, str | None]:
    """Judge the probe turn: ``(ok, what was seen, what to do)``. The turn is made the way the runtime makes its
    agents' turns, and what it carried is measured: a host whose Claude Code adds its own MCP servers, plugins or
    settings to every session answers just as well, at a hundred times the tokens."""
    last = out.strip().splitlines()[-1] if out.strip() else ""
    try:
        seen = json.loads(last)
    except ValueError:
        seen = None
    if code != 0 or not isinstance(seen, dict) or seen.get("verdict") != "APPROVE":
        return False, f"에이전트 한 턴이 실패했습니다: {scrub(out.strip()[-300:])}", (
            f"이 호스트에서 `claude` 로 로그인하거나, `claude setup-token` 으로 만든 값을 {HOME / 'env'} 에 CLAUDE_CODE_OAUTH_TOKEN= 으로 적습니다")
    tokens = int(seen.get("input_tokens") or 0)
    if tokens > MAX_TURN_TOKENS:
        return False, (f"에이전트의 가장 작은 한 턴이 입력 {tokens:,} 토큰을 실어 보냅니다(기준 {MAX_TURN_TOKENS:,}). ADW 가 주지 않은 도구나 "
                       "설정이 세션에 실리고 있습니다"), "이 호스트의 Claude Code 가 불러오는 MCP 서버(계정의 커넥터 포함), 플러그인, 설정을 확인합니다"
    return True, f"ADW 의 에이전트와 같은 방식으로 한 턴 성공(입력 {tokens:,} 토큰)", None


def check_claude(adw_python: Path, model_call: bool) -> Check:
    """The CLI the runtime calls Claude with, and (unless skipped) one agent turn with the login this host has."""
    code, out = run([str(adw_python), "-c", "from adw.config import bundled_claude_cli; print(bundled_claude_cli() or '')"])
    cli = out.strip().splitlines()[-1] if code == 0 and out.strip() else (shutil.which("claude") or "")
    if not cli:
        return Check("Claude 호출", False, "claude-agent-sdk 에 내장된 CLI 도, PATH 의 claude 도 없습니다",
                     f"bash {HERE / 'host_setup.sh'}")
    if not model_call:
        return Check("Claude 호출", True, "CLI 있음(모델 호출은 시험하지 않음)")
    env = {}
    secrets = HOME / "env"
    if secrets.is_file():  # the same values serve.sh gives the runtime; never printed
        for line in secrets.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip()
    ok, seen, action = turn_result(*run([str(adw_python), "-c", TURN_PROBE], timeout=300, env=env))
    return Check("Claude 호출", ok, seen, action or "")


def check_game(game: Path, base: str) -> Check:
    if not (game / ".git").exists():
        return Check("게임 저장소", False, f"{game} 에 clone 이 없습니다", f"GAME_REPO_URL=<게임 저장소 URL> bash {HERE / 'host_setup.sh'}")
    login = "`gh auth login --web` 뒤 `gh auth setup-git` 을 실행하거나 deploy key(쓰기 허용)를 등록합니다"
    code, out = run(["git", "-C", str(game), "ls-remote", "--exit-code", "--heads", "origin", base], timeout=120)
    if code != 0:
        return Check("게임 저장소", False, f"원격의 {base} 를 읽지 못했습니다 ({scrub(out.strip()[-160:])})", login)
    code, out = run(["git", "-C", str(game), "push", "--dry-run", "origin", f"refs/remotes/origin/{base}:refs/heads/{base}"], timeout=120)
    if code != 0:
        return Check("게임 저장소", False, f"쓰기 권한이 확인되지 않습니다 ({scrub(out.strip()[-160:])})", login)
    return Check("게임 저장소", True, f"원격 {base} 읽기와 쓰기 권한 확인")


def check_capture(python: Path) -> Check:
    """The headless browser the progress reports capture the dashboard with."""
    probe = ("from playwright.sync_api import sync_playwright\n"
             "with sync_playwright() as p:\n    b = p.chromium.launch(); page = b.new_page(); page.goto('about:blank'); b.close()\nprint('ok')")
    code, out = run([str(python), "-c", probe], timeout=180)
    if code != 0:
        reason = out.strip().splitlines()[-1][:160] if out.strip() else ""
        return Check("보고서 화면 캡처", False, f"헤드리스 브라우저가 실행되지 않습니다 ({reason})",
                     f"{python.parent / 'playwright'} install chromium-headless-shell && sudo {python.parent / 'playwright'} install-deps chromium")
    return Check("보고서 화면 캡처", True, "헤드리스 Chromium 실행")


def check_scheduler() -> Check:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    code, _ = run(["systemctl", "--user", "show-environment"], env={"XDG_RUNTIME_DIR": runtime_dir})
    user = os.environ.get("USER") or str(os.getuid())
    if code == 0:
        code, out = run(["loginctl", "show-user", user, "-p", "Linger"])
        if "Linger=yes" in out:
            return Check("스케줄러", True, "systemd 사용자 서비스(linger 켜짐)")
        return Check("스케줄러", False, "systemd 사용자 서비스는 있지만 linger 가 꺼져 있어 로그아웃하면 멈춥니다",
                     f"sudo loginctl enable-linger {user}")
    if shutil.which("crontab"):
        return Check("스케줄러", True, "crontab(systemd 사용자 서비스 없음)")
    return Check("스케줄러", False, "systemd 사용자 서비스도 crontab 도 쓸 수 없습니다", f"sudo loginctl enable-linger {user}")


def note_memory() -> Check:
    total = 0
    for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines() if Path("/proc/meminfo").exists() else []:
        if line.startswith("MemTotal:"):
            total = int(line.split()[1]) // 1024
    return Check("메모리", total >= 2000, f"{total} MB" + ("" if total >= 2000 else ": 에이전트 하나가 약 300 MB 를 쓰므로 동시 실행 1개로 느리게 진행합니다"),
                 required=False)


def note_wine() -> Check:
    """The same lookup the archive check uses: Ubuntu's wine64 package installs no `wine64` on PATH."""
    import verify_build

    found = verify_build.wine_binary()
    return Check("Wine", bool(found), f"Windows 묶음을 실행해 확인합니다({found})" if found else "없음: Windows 묶음은 형식만 검사하고 실행하지 않습니다",
                 f"{APT} wine64", required=False)


def check_rehearsal(work: Path, third_party: Path | None, model_call: bool = True) -> Check:
    """The build contract, carried out: what the organization will be asked to do must be possible here, and
    what the gate will check must be checkable here (its visual check calls the model)."""
    argv = ["bash", str(HERE / "rehearsal" / "run.sh"), str(work)] + ([str(third_party)] if third_party else [])
    env = {"PATH": f"{HOME / 'venv' / 'bin'}:{os.environ.get('PATH', '')}", **({} if model_call else {"T3_NO_MODEL": "1"})}
    code, out = run(argv, timeout=3 * 3600, env=env)
    tail = [line for line in out.strip().splitlines() if line.strip()][-12:]
    (work / "rehearsal.log").write_text(out, encoding="utf-8")
    if code != 0:
        return Check("빌드 계약 리허설", False, "리허설이 실패했습니다: " + scrub(" / ".join(tail[-4:]))[:400],
                     f"{work / 'rehearsal.log'} 와 {work / 'gate.json'} 의 실패한 명령을 확인합니다")
    return Check("빌드 계약 리허설", True, scrub(" / ".join(line.strip() for line in tail if "passed" in line or "pictures" in line
                                                    or line.startswith("visual check")))[:500])


# ---------------------------------------------------------------------------- the result
def quick() -> list[str]:
    """What must hold every time a run is started (cheap, no network): the problems, each with its action."""
    return [f"{c.detail}. 조치: {c.action}" for c in (check_git(),) if not c.ok]


def stored(home: Path = HOME) -> dict | None:
    try:
        result = json.loads((home / RESULT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", type=Path, default=HERE / "milestones.yaml")
    ap.add_argument("--game-dir", type=Path, default=HOME / "game")
    ap.add_argument("--rehearsal", action="store_true", help="carry out the build contract (long on a small host)")
    ap.add_argument("--no-model-call", action="store_true")
    args = ap.parse_args()
    adw_python = ADW_REPO / ".venv" / "bin" / "python"
    tool_python = HOME / "venv" / "bin" / "python"
    setup = f"bash {HERE / 'host_setup.sh'}"
    checks = [check_git(),
              check_environment("ADW 환경", adw_python, ["adw", "yaml", "pydantic", "claude_agent_sdk"], setup),
              check_environment("도구 환경", tool_python, ["yaml", "ziglang"], setup)]
    base = "t3/main"
    if checks[-1].ok:
        code, out = run([str(tool_python), "-c", "import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))['base_branch'])", str(args.plan)])
        base = out.strip() if code == 0 and out.strip() else base
        checks.append(check_tools(HOME / "venv"))
    checks += [check_x11_headers(), check_vulkan()]
    if checks[1].ok:
        checks.append(check_claude(adw_python, not args.no_model_call))
    checks += [check_game(args.game_dir, base), check_capture(tool_python) if checks[2].ok else
               Check("보고서 화면 캡처", False, "도구 환경이 없어 확인하지 못했습니다", setup), check_scheduler(), note_memory(), note_wine()]
    if args.rehearsal:
        if all(c.ok for c in checks if c.required):
            reuse = args.game_dir / "third_party"
            checks.append(check_rehearsal(HOME / "rehearsal", reuse if reuse.is_dir() else None, not args.no_model_call))
        else:
            checks.append(Check("빌드 계약 리허설", False, "앞의 점검이 실패해 실행하지 않았습니다", "위 항목을 먼저 조치합니다"))
    failed = [c for c in checks if c.required and not c.ok]
    for c in checks:
        mark = "ok  " if c.ok else ("FAIL" if c.required else "note")
        print(f"{mark} {c.name}: {c.detail}")
        if not c.ok and c.action:
            print(f"       조치: {c.action}")
    code, commit = run(["git", "-C", str(ADW_REPO), "rev-parse", "HEAD"])
    HOME.mkdir(parents=True, exist_ok=True)
    (HOME / RESULT).write_text(json.dumps({
        "at": iso(), "passed": not failed, "rehearsal": args.rehearsal and not failed, "adw_commit": commit.strip() if code == 0 else None,
        "checks": [c.as_dict() for c in checks]}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\npreflight: {'passed' if not failed else f'FAILED ({len(failed)})'}" + ("" if args.rehearsal else " (리허설 제외)"))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())

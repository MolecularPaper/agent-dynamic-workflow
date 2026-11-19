#!/usr/bin/env python3
"""One look at the third test run: is anything wrong that an operator has to deal with?

The run stopped twice without anybody noticing (five hours on the host's git, fifteen hours on one task whose
submissions were refused). The progress reports said so, but a report is read only when somebody opens it. This
script is what the operator's hourly check runs: it reads the services, the dashboard, the watchdog's state and
log and the newest report, compares them with what it saw last time, and prints a short status with a verdict.

    health.py              status, then `VERDICT: OK` or `VERDICT: PROBLEM <codes>`; exit code 0 or 1
    health.py --json       the same as JSON

It changes nothing but its own snapshot (`$T3_HOME/health.json`). What to do with a problem is the operator's
part (docs/test3/HOURLY.md): pause with `watchdog.py --pause REASON`, fix, `watchdog.py --resume`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import iso, now, pause_in_force, run, scrub  # noqa: E402

ADW_REPO = HERE.parents[1]
HOME = Path(os.environ.get("T3_HOME", Path.home() / "adw-test3"))
DASHBOARD = os.environ.get("ADW_DASHBOARD", "http://127.0.0.1:8765")
SNAPSHOT = "health.json"
SILENT_MINUTES = 150       # no new message for this long while the run is in progress (one turn may build for an hour)
WATCHDOG_MINUTES = 50      # the timer ticks every 30 minutes
BUDGET_WAIT_MINUTES = 50   # the watchdog answers a budget question at its next tick
ERRORS_RISING = 6          # new errors since the last look (the merge failures of the first start came 40 an hour)
MIN_DISK_GB = 3.0
WAITING_STATES = {"paused_usage_limit": "사용량 한도 대기", "paused_provider_retry": "프로바이더 재시도 대기"}


def parse(moment: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(moment).replace("Z", "+00:00")) if moment else None
    except ValueError:
        return None


def minutes_since(moment: str | None, at: datetime) -> float | None:
    parsed = parse(moment)
    return None if parsed is None else (at - parsed).total_seconds() / 60


def fetch(path: str, timeout: float = 30) -> tuple[dict | None, str | None]:
    """``(answer, None)`` or ``(None, why not)``: the status and the text of an error answer, or what kept the
    request from being answered."""
    try:
        with urllib.request.urlopen(DASHBOARD + path, timeout=timeout) as response:
            body = json.loads(response.read().decode())
        return (body, None) if isinstance(body, dict) else (None, "the answer is not a JSON object")
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}: {exc.read()[:300].decode('utf-8', 'replace').strip()}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def fetch_overview(attempts: int = 3, pause: float = 10) -> tuple[dict | None, list[str]]:
    """The overview, asked for up to ``attempts`` times, and why each failed attempt failed. On 2026-11-19 one
    request was turned down within a second while the runtime was working (forty requests two minutes later were
    all answered): a single failure is noted, not taken for a runtime that is down."""
    failures: list[str] = []
    for attempt in range(attempts):
        body, reason = fetch("/api/overview")
        if body is not None:
            return body, failures
        failures.append(scrub(reason or "?")[:300])
        if attempt + 1 < attempts:
            time.sleep(pause)
    return None, failures


def unit(name: str, *properties: str) -> dict[str, str]:
    env = {"XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}
    code, out = run(["systemctl", "--user", "show", name, *[f"--property={p}" for p in properties]], env=env)
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line) if code == 0 else {}


def newest_report(reports: Path) -> tuple[str | None, list[str]]:
    """The newest progress report and the items of its "확인이 필요한 사항" section."""
    files = sorted(reports.glob("[0-9]*.md"))
    if not files:
        return None, []
    lines = files[-1].read_text(encoding="utf-8").splitlines()
    alerts: list[str] = []
    inside = False
    for line in lines:
        if line.startswith("### 확인이 필요한 사항"):
            inside = True
        elif inside and line.startswith("#"):
            break
        elif inside and line.startswith("- "):
            alerts.append(line[2:].strip())
    return files[-1].name, alerts


def collect(home: Path = HOME) -> dict:
    """Everything the verdict is decided from, read once."""
    at = now()
    state: dict = {}
    try:
        state = json.loads((home / "watchdog" / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    active = next(((m, r) for m, r in (state.get("milestones") or {}).items() if not r.get("merged")), (None, {}))
    overview, failures = fetch_overview()
    rows = {r["run"]: r for r in (overview or {}).get("runs", []) if isinstance(r, dict) and r.get("run")}
    run_id = active[1].get("run")
    row = rows.get(run_id or "")
    detail = fetch(f"/api/runs/{run_id}")[0] if row else None
    messages = (detail or {}).get("messages") or []
    serve = unit("adw-serve.service", "ActiveState")
    timer = unit("adw-watchdog.timer", "ActiveState")
    tick = unit("adw-watchdog.service", "Result", "ActiveState", "ExecMainExitTimestamp")
    log_path = home / "watchdog" / "watchdog.log"
    log_lines = log_path.read_text(encoding="utf-8").splitlines()[-200:] if log_path.exists() else []
    recent = [line for line in log_lines if (minutes_since(line.split(" ", 1)[0], at) or 1e9) <= 120]
    report, alerts = newest_report(home / "watchdog" / "reports")
    disk = shutil.disk_usage(home if home.exists() else Path.home())
    meminfo = {}
    if Path("/proc/meminfo").exists():
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(":")
            meminfo[key] = int(value.split()[0]) // 1024 if value.split() else 0
    git_code, git_out = run(["git", "--version"])
    found = re.search(r"(\d+)\.(\d+)", git_out)
    adw_code, _ = run([str(ADW_REPO / ".venv" / "bin" / "adw"), "--help"], timeout=120)
    health = (overview or {}).get("health") or {}
    return {
        "at": iso(at),
        "pause": pause_in_force(home),
        "finished": bool(state.get("finished")), "started_at": state.get("started_at"),
        "attempts": len(state.get("attempts") or []), "reports": state.get("reports"),
        "milestones": {m: ("merged" if r.get("merged") else "running" if r.get("run") else "waiting")
                       for m, r in (state.get("milestones") or {}).items()},
        "milestone": active[0], "run": run_id,
        "dashboard": overview is not None, "dashboard_failures": failures,
        "serve": serve.get("ActiveState"), "timer": timer.get("ActiveState"),
        "tick_result": tick.get("Result"), "tick_active": tick.get("ActiveState"),
        "watchdog_log_minutes": minutes_since(log_lines[-1].split(" ", 1)[0], at) if log_lines else None,
        "not_pushed": sum(1 for line in recent if "NOT pushed" in line),
        "row": {k: row.get(k) for k in ("state", "messages", "work_items", "cost_usd", "errors", "dead_letters",
                                        "pending_messages", "paused_until", "paused_provider", "arbitrations",
                                        "forced_approvals", "unresolved_work_orders")} if row else None,
        "question": ((row or {}).get("open_question") or {}).get("kind"),
        "last_message": messages[-1]["ts"] if messages else None,
        "inflight": health.get("inflight"),
        "mirror_error": (health.get("ledger_mirror") or {}).get("last_error"),
        "mirror_held": sorted(((health.get("ledger_mirror") or {}).get("held") or {}).keys()),
        "report": report, "alerts": alerts,
        "disk_free_gb": round(disk.free / 1e9, 1), "swap_free_mb": meminfo.get("SwapFree"), "mem_available_mb": meminfo.get("MemAvailable"),
        "git": [int(found.group(1)), int(found.group(2))] if git_code == 0 and found else None,
        "adw_cli": adw_code == 0,
    }


def judge(seen: dict, previous: dict | None) -> list[tuple[str, str]]:
    """The problems of ``seen`` as ``(code, what it means)``; ``previous`` is the snapshot of the last look."""
    at = parse(seen["at"]) or now()
    problems: list[tuple[str, str]] = []
    if seen.get("finished"):
        return problems  # the watchdog stopped the runtime itself; nothing is supposed to run
    pause = seen.get("pause")
    if pause:
        # a pause is the operator's own unfinished work: every look names it until the test is resumed
        waited = minutes_since(pause.get("at"), at)
        problems.append(("paused", f"운영자가 일시정지한 상태입니다({'조직은 계속 일함' if pause.get('runtime') == 'running' else '조직도 멈춤'}, "
                                   f"{f'{waited:.0f}분째' if waited is not None else '시작 시각 모름'}): {scrub(str(pause.get('reason')))[:200]}"))
    stopped = bool(pause) and pause.get("runtime") != "running"
    if seen.get("git") is None or tuple(seen["git"]) < (2, 38):
        problems.append(("env", f"git 이 2.38 미만이거나 실행되지 않습니다({seen.get('git')})"))
    if not seen.get("adw_cli"):
        problems.append(("env", "ADW 의 실행 환경(.venv)이 동작하지 않습니다"))
    if not stopped and (seen.get("serve") != "active" or not seen.get("dashboard")):
        why = "; ".join(seen.get("dashboard_failures") or [])
        problems.append(("runtime-down", f"런타임이 떠 있지 않습니다(유닛 {seen.get('serve')}, 대시보드 응답 {seen.get('dashboard')}"
                                         + (f", 요청 실패: {why}" if why else "") + ")"))
    if seen.get("timer") != "active":
        problems.append(("watchdog-down", f"watchdog 타이머가 꺼져 있습니다({seen.get('timer')})"))
    elif seen.get("tick_result") not in (None, "", "success"):
        problems.append(("watchdog-down", f"마지막 watchdog tick 이 실패했습니다({seen.get('tick_result')})"))
    if seen.get("disk_free_gb") is not None and seen["disk_free_gb"] < MIN_DISK_GB:
        problems.append(("disk", f"디스크 여유가 {seen['disk_free_gb']} GB 입니다"))
    if seen.get("not_pushed", 0) >= 2:
        problems.append(("report-push", f"최근 2시간에 진행 보고 push 가 {seen['not_pushed']}회 실패했습니다"))
    if seen.get("mirror_error") or seen.get("mirror_held"):
        problems.append(("mirror", f"원장 미러: 오류 {seen.get('mirror_error')}, 보류 {seen.get('mirror_held')}"))
    alerts = [a for a in seen.get("alerts", []) if not (pause and "일시정지했습니다" in a)]  # the pause is named once
    row = seen.get("row")
    if seen.get("dashboard") and seen.get("run") and row is None:
        problems.append(("run-missing", f"watchdog 이 기록한 run {seen['run']} 을 런타임이 알지 못합니다"))
    if row is None:
        if seen.get("dashboard") and not seen.get("run") and not pause and previous and not previous.get("run") and \
                (minutes_since(previous.get("at"), at) or 0) >= WATCHDOG_MINUTES:
            problems.append(("not-started", "지난 점검 때도 지금도 진행 중인 run 이 없습니다(watchdog 이 시작하지 못함)"))
        problems += [("alert", scrub(a)[:300]) for a in alerts]
        return problems
    state = str(row.get("state"))
    same_state_since = previous.get("state_since") if previous and (previous.get("row") or {}).get("state") == state \
        and previous.get("run") == seen.get("run") else None
    waited = minutes_since(same_state_since or seen["at"], at) or 0
    if state in ("blocked", "stalled"):
        problems.append((state, "run 이 배달 실패 메시지만 남기고 멈췄습니다" if state == "blocked" else "run 에 처리할 메시지가 없습니다(멈춤)"))
    if row.get("dead_letters"):
        problems.append(("dead-letters", f"배달 실패 메시지 {row['dead_letters']}건"))
    if seen.get("question") and seen["question"] != "budget":
        problems.append(("question", "run 이 사용자에게 질문하고 답을 기다립니다"))
    if state == "paused_budget" and waited >= BUDGET_WAIT_MINUTES:
        problems.append(("budget-wait", f"예산 질문이 {waited:.0f}분째 승인되지 않았습니다"))
    quiet = minutes_since(seen.get("last_message"), at)
    if state == "in_progress" and quiet is not None and quiet >= SILENT_MINUTES:
        problems.append(("silent", f"진행 중인데 {quiet:.0f}분 동안 새 메시지가 없습니다(처리 중 {seen.get('inflight')}건)"))
    if previous and previous.get("run") == seen.get("run") and (previous.get("row") or {}).get("errors") is not None:
        rise = int(row.get("errors") or 0) - int(previous["row"]["errors"] or 0)
        if rise >= ERRORS_RISING:
            problems.append(("errors-rising", f"지난 점검 뒤 오류가 {rise}건 늘었습니다(누계 {row.get('errors')})"))
    problems += [("alert", scrub(a)[:300]) for a in alerts]
    return problems


def render(seen: dict, previous: dict | None, problems: list[tuple[str, str]]) -> str:
    at = parse(seen["at"]) or now()
    lines = [f"3차 테스트 점검 {seen['at']} (시작 {seen.get('attempts', 0) + 1}번째)"]
    end = parse(seen.get("started_at"))
    if end is not None:
        left = end + timedelta(days=14) - at
        lines.append(f"창: {seen['started_at']} 부터 14일, 남은 시간 {left.days}일 {left.seconds // 3600}시간")
    lines.append("마일스톤: " + ", ".join(f"{m} {s}" for m, s in seen.get("milestones", {}).items()))
    lines.append(f"서비스: 런타임 {seen.get('serve')}, 타이머 {seen.get('timer')}, 마지막 tick {seen.get('tick_result')}, "
                 f"보고 {seen.get('report')}")
    row = seen.get("row")
    if row:
        before = (previous or {}).get("row") or {} if previous and previous.get("run") == seen.get("run") else {}

        def delta(key: str, value: float) -> str:
            return f"({value - float(before[key] or 0):+.4g})" if before.get(key) is not None else ""

        items = row.get("work_items") or {}
        quiet = minutes_since(seen.get("last_message"), at)
        lines.append(f"run {seen['run']} [{seen.get('milestone')}]: {WAITING_STATES.get(str(row.get('state')), row.get('state'))}"
                     + (f" ~{row['paused_until']}" if row.get("paused_until") else ""))
        lines.append(f"  작업 항목 {items.get('approved', 0)}/{items.get('total', 0)}, 메시지 {row.get('messages')}{delta('messages', float(row.get('messages') or 0))}, "
                     f"비용 {float(row.get('cost_usd') or 0):.2f}{delta('cost_usd', round(float(row.get('cost_usd') or 0), 2))}, "
                     f"오류 {row.get('errors')}{delta('errors', float(row.get('errors') or 0))}, 배달 실패 {row.get('dead_letters')}, "
                     f"중재 {row.get('arbitrations')}, 한도 수락 {row.get('forced_approvals')}")
        lines.append(f"  마지막 메시지 {quiet:.0f}분 전, 처리 중 {seen.get('inflight')}건" if quiet is not None else "  메시지 없음")
    else:
        lines.append(f"run: 없음(기록된 run {seen.get('run')})")
    lines.append(f"호스트: 디스크 여유 {seen.get('disk_free_gb')} GB, 메모리 여유 {seen.get('mem_available_mb')} MB, 스왑 여유 {seen.get('swap_free_mb')} MB")
    if seen.get("dashboard") and seen.get("dashboard_failures"):
        lines.append(f"참고: 대시보드가 {len(seen['dashboard_failures'])}번 실패한 뒤 응답했습니다: {'; '.join(seen['dashboard_failures'])}")
    if seen.get("finished"):
        lines.append("테스트가 끝났습니다(watchdog 이 종료 처리함).")
    for code, text in problems:
        lines.append(f"! {code}: {text}")
    codes = sorted({code for code, _ in problems})
    lines.append("VERDICT: " + ("FINISHED" if seen.get("finished") else "OK" if not problems else "PROBLEM " + " ".join(codes)))
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    path = HOME / SNAPSHOT
    previous = None
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    seen = collect()
    problems = judge(seen, previous if isinstance(previous, dict) else None)
    state = (seen.get("row") or {}).get("state")
    same = isinstance(previous, dict) and previous.get("run") == seen.get("run") and (previous.get("row") or {}).get("state") == state
    seen["state_since"] = previous.get("state_since") if same and previous.get("state_since") else seen["at"]
    print(json.dumps({"seen": seen, "problems": problems}, ensure_ascii=False, indent=2) if args.json
          else render(seen, previous if isinstance(previous, dict) else None, problems))
    HOME.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(seen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())

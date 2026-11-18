#!/usr/bin/env python3
"""Progress reports of the third test run: one Markdown file per change, with screen captures.

The second test run could only be followed by asking the operator session. Here the test host writes a report
whenever something changed (a work order approved, new commits on the run branch, a milestone merged, a run
paused or blocked), with pictures taken from the game itself: the current branch is built on the host and the
game renders its screen off screen (``--screenshot``), so the picture shows the state of the code at that
commit, not a description of it. A capture of the ADW dashboard is added when a headless browser is installed.

Reports go to a branch of the game repository (``progress_branch`` in the milestones file) as
``reports/NNNN-<time>.md`` with ``reports/img/NNNN-*.png`` and an index in ``README.md``: storage and
synchronization, the only things GitHub is used for in this test.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import iso, ppm_to_png, run, scrub  # noqa: E402

FENCE = "`" * 3
ADW_REPO = str(Path(__file__).resolve().parents[2])  # shown as <adw> in reports: a host path tells the reader nothing
STATE_KO = {
    "in_progress": "진행 중", "waiting_answer": "답변 대기", "paused_budget": "예산 승인 대기",
    "paused_usage_limit": "사용량 한도 정지", "paused_provider_retry": "프로바이더 재시도 대기",
    "blocked": "배달 실패로 정지", "stalled": "멈춤(대기 메시지 없음)", "finished": "완료", "cancelled": "취소됨",
}


def fingerprint(state: dict, run_row: dict | None, head: str | None) -> str:
    """What has to change for a new report to be worth writing."""
    milestones = {k: (v.get("run"), v.get("merged"), v.get("fix_runs", 0)) for k, v in sorted(state.get("milestones", {}).items())}
    row = run_row or {}
    seen = (milestones, state.get("finished"), head, row.get("state"), (row.get("work_items") or {}).get("approved"),
            row.get("dead_letters"), row.get("paused_until"), row.get("unresolved_work_orders"),
            len(state.get("attempts") or []), bool(state.get("paused")), len(state.get("pauses") or []))
    return hashlib.sha256(json.dumps(seen, sort_keys=True, default=str).encode()).hexdigest()[:16]


def git_changes(repo: Path, old: str | None, new: str | None, limit: int = 25) -> dict:
    """Commits and the files they touch between two commits of the run branch."""
    if not new:
        return {"commits": [], "stat": "", "count": 0}
    span = f"{old}..{new}" if old else new
    _, log = run(["git", "-C", str(repo), "log", "--no-merges", f"--max-count={limit}", "--format=%h %s", span])
    _, count = run(["git", "-C", str(repo), "rev-list", "--count", "--no-merges", span])
    stat = ""
    if old:  # vendored libraries are thousands of lines nobody wrote in this change: left out of the listing
        _, stat = run(["git", "-C", str(repo), "diff", "--stat=100", "--stat-count=30", f"{old}...{new}", "--", ".",
                       ":(exclude)third_party"])
    return {"commits": [line for line in log.splitlines() if line.strip()], "stat": stat.strip(),
            "count": int(count.strip() or 0) if count.strip().isdigit() else 0}


def take_shots(tree: Path, shots: list[dict], out_dir: Path, prefix: str, env: dict[str, str] | None = None) -> list[dict]:
    """Run the plan's screenshot commands in a built checkout and convert what they wrote to PNG. Each entry
    is ``{"name", "run", "file", "caption"}``; the result adds ``png`` (a path) or ``problem`` (why there is no
    picture: that is part of the report too)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for i, shot in enumerate(shots, 1):
        entry = {"name": shot.get("name", f"shot{i}"), "caption": shot.get("caption", ""), "run": shot["run"]}
        source = tree / shot["file"]
        source.unlink(missing_ok=True)
        code, output = run(shot["run"], cwd=tree, timeout=int(shot.get("timeout", 300)), env=env)
        if code != 0 or not source.exists():
            entry["problem"] = scrub(f"exit code {code}: {output.strip()[-400:]}" if code != 0 else "no picture was written")
        else:
            target = out_dir / f"{prefix}-{entry['name']}.png"
            try:
                if source.suffix.lower() == ".png":
                    shutil.copyfile(source, target)
                else:
                    ppm_to_png(source, target)
                entry["png"] = target
            except (ValueError, OSError, IndexError) as exc:
                entry["problem"] = f"unreadable picture: {exc}"
        results.append(entry)
    return results


def dashboard_shot(url: str, target: Path) -> str | None:
    """A capture of the ADW dashboard, when Playwright and its Chromium are installed; else the reason."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "Playwright is not installed on the host"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
            page.goto(url, wait_until="networkidle", timeout=30000)
            page.screenshot(path=str(target), full_page=False)
            browser.close()
        return None
    except Exception as exc:  # noqa: BLE001 - a missing browser or a closed port is reported, not raised
        return scrub(str(exc).splitlines()[0][:200])


def usd(value: object) -> str:
    return f"${float(value or 0):,.2f}"


def render(*, number: int, plan: dict, state: dict, run_row: dict | None, changes: dict, shots: list[dict],
           build: dict | None, dashboard: str | None, gate: dict | None, alerts: list[str], window_end: str | None,
           img_dir: str = "img") -> str:
    """The report as Markdown. Every number comes from the overview API, the state file or git."""
    lines = [f"# 진행 보고 {number:04d}", "", f"- 작성 시각(UTC): {iso()}"]
    if window_end:
        lines.append(f"- 테스트 종료 예정(UTC): {window_end}")
    attempts = state.get("attempts") or []
    if attempts:
        lines += ["", "### 다시 시작한 기록", "",
                  f"이 테스트는 {len(attempts)}회 중단하고 다시 시작했습니다. 지금은 {len(attempts) + 1}번째 시작이며, 테스트 기간은 "
                  "이번 시작에서 첫 run 을 투입한 시각부터 셉니다.", "",
                  "| 시작 | 시작 시각(UTC) | 중단 시각(UTC) | run | 중단 사유 |", "|---|---|---|---|---|"]
        for number_, attempt in enumerate(attempts, 1):
            runs = ", ".join(f"`{r}`" for r in attempt.get("runs", [])) or "-"
            lines.append(f"| {number_} | {attempt.get('started_at') or '-'} | {attempt.get('ended_at') or '-'} | {runs} | "
                         f"{scrub(str(attempt.get('reason', ''))).replace('|', '/')} |")
    pauses = [*(state.get("pauses") or []), *([{"from": state["paused"].get("at"), "to": None, **state["paused"]}]
                                               if isinstance(state.get("paused"), dict) else [])]
    if pauses:
        lines += ["", "### 운영자가 일시정지한 기록", "",
                  "운영자가 문제를 고치는 동안 run 시작, 병합 게이트, 병합을 멈춘 기간입니다. 테스트 기간은 그대로 흐릅니다.", "",
                  "| 시작(UTC) | 끝(UTC) | 조직 | 사유 |", "|---|---|---|---|"]
        for pause in pauses:
            lines.append(f"| {pause.get('from') or '-'} | {pause.get('to') or '진행 중'} | "
                         f"{'계속 일함' if pause.get('runtime') == 'running' else '멈춤'} | "
                         f"{scrub(str(pause.get('reason', ''))).replace('|', '/')} |")
    lines += ["", "## 1. 마일스톤", "", "| 마일스톤 | 제목 | 상태 | run |", "|---|---|---|---|"]
    for m in plan.get("milestones", []):
        record = state.get("milestones", {}).get(m["id"], {})
        status = "병합 완료" if record.get("merged") else "진행 중" if record.get("run") else "대기"
        if record.get("fix_runs"):
            status += f" (보완 run {record['fix_runs']}회)"
        lines.append(f"| {m['id']} | {m.get('title', '')} | {status} | `{record.get('run') or '-'}` |")
    lines += ["", "## 2. 현재 run", ""]
    if run_row:
        items = run_row.get("work_items") or {}
        lines += [
            f"- run: `{run_row.get('run')}`, 상태: {STATE_KO.get(str(run_row.get('state')), run_row.get('state'))}"
            + (f" (프로바이더 {run_row['paused_provider']})" if run_row.get("paused_provider") else ""),
            f"- 작업 항목: 승인 {items.get('approved', 0)} / 전체 {items.get('total', 0)}",
            f"- 메시지 {run_row.get('messages', 0)}건, 비용(명목) {usd(run_row.get('cost_usd'))}, 오류 {run_row.get('errors', 0)}건, "
            f"에스컬레이션 {run_row.get('escalations', 0)}건",
            f"- 검토 한도 중재 {run_row.get('arbitrations', 0)}건, 한도에서 수락된 검토 {run_row.get('forced_approvals', 0)}건, "
            f"배달 실패 메시지 {run_row.get('dead_letters', 0)}건",
        ]
        if run_row.get("paused_until"):
            lines.append(f"- 재개 예정(UTC): {run_row['paused_until']}")
        if run_row.get("unresolved_work_orders"):
            lines.append(f"- 미해결로 닫힌 작업 지시서: {', '.join(run_row['unresolved_work_orders'])}")
    else:
        lines.append("- 진행 중인 run이 없습니다.")
    if alerts:
        lines += ["", "### 확인이 필요한 사항", ""] + [f"- {scrub(a)}" for a in alerts]
    lines += ["", "## 3. 이번 보고의 변경 사항", ""]
    if changes.get("commits"):
        lines.append(f"직전 보고 이후 run 브랜치에 커밋 {changes.get('count', len(changes['commits']))}건이 추가되었습니다(최근 {len(changes['commits'])}건 표시).")
        lines += ["", "```", *changes["commits"], "```"]
        if changes.get("stat"):
            lines += ["", "변경된 파일:", "", "```", changes["stat"], "```"]
    else:
        lines.append("직전 보고 이후 run 브랜치에 새 커밋이 없습니다.")
    lines += ["", "## 4. 화면 캡처", ""]
    if build is not None and not build.get("passed", False):
        lines += ["현재 브랜치가 빌드되지 않아 게임 화면을 캡처하지 못했습니다. 실패한 명령과 출력 끝부분은 다음과 같습니다.", ""]
        for r in build.get("results", []):
            if r["exit_code"] != 0:
                lines += [f"`{r['run']}` (종료 코드 {r['exit_code']})", "", "```", r["output"][-800:].strip(), "```", ""]
        if build.get("problem"):
            lines += [f"- {build['problem']}", ""]
    for shot in shots:
        title = shot.get("caption") or shot["name"]
        if shot.get("png"):
            lines += [f"### {title}", "", f"![{title}]({img_dir}/{Path(shot['png']).name})", "",
                      f"캡처 명령: `{shot['run']}` (커밋 `{(build or {}).get('commit', '')[:12]}`, 호스트의 소프트웨어 Vulkan 드라이버로 렌더링)", ""]
        else:
            lines += [f"### {title}", "", f"캡처하지 못했습니다: {shot.get('problem', '')}", ""]
    if not shots and (build is None or build.get("passed", False)):
        lines += ["이 마일스톤에는 캡처 명령이 정의되어 있지 않거나, 캡처할 브랜치가 아직 없습니다.", ""]
    if dashboard:
        lines += ["### ADW 대시보드", "", f"![ADW 대시보드]({img_dir}/{dashboard})", ""]
    if gate is not None:
        lines += ["## 5. 병합 게이트 결과", "", f"- 대상: `{gate.get('ref')}` @ `{(gate.get('commit') or '')[:12]}`, 결과: "
                  + ("통과" if gate.get("passed") else "실패"), "", "| 명령 | 종료 코드 | 소요(초) |", "|---|---|---|"]
        lines += [f"| {r['name']}: `{r['run'].replace(ADW_REPO, '<adw>')}` | {r['exit_code']} | {r['seconds']} |"
                  for r in gate.get("results", [])]
        lines.append("")
        for r in gate.get("results", []):
            if r["exit_code"] != 0:  # what a failed step said: for the visual check, what the model saw in the picture
                tail = "\n".join(str(r.get("output", "")).strip().splitlines()[-30:])
                lines += [f"`{r['name']}` 의 출력(끝부분):", "", FENCE, scrub(tail).replace(FENCE, "(code)"), FENCE, ""]
    return "\n".join(lines).rstrip() + "\n"


def index(reports_dir: Path) -> str:
    """README.md of the progress branch: every report, newest first."""
    rows = []
    for path in sorted(reports_dir.glob("[0-9][0-9][0-9][0-9]-*.md"), reverse=True):
        rows.append(f"- [{path.stem}](reports/{path.name})")
    return ("# 3차 테스트 진행 보고\n\n변경이 있을 때마다 테스트 호스트가 보고서를 추가합니다. 최신 보고가 맨 위에 있습니다.\n\n"
            + ("\n".join(rows) if rows else "아직 보고서가 없습니다.") + "\n")


def publish(clone: Path, remote_url: str, branch: str, add: dict[str, Path | str], message: str) -> tuple[bool, str]:
    """Commit ``add`` (path in the branch -> file to copy, or text) to ``branch`` in the scratch clone ``clone``
    and push it. The branch is created without history when the remote has none."""
    if not (clone / ".git").exists():
        clone.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "init", "-q", str(clone)])
        run(["git", "-C", str(clone), "remote", "add", "origin", remote_url])
    run(["git", "-C", str(clone), "remote", "set-url", "origin", remote_url])
    code, _ = run(["git", "-C", str(clone), "fetch", "-q", "origin", branch], timeout=300)
    if code == 0:
        run(["git", "-C", str(clone), "checkout", "-q", "-B", branch, "FETCH_HEAD"])
    else:
        code, _ = run(["git", "-C", str(clone), "rev-parse", "--verify", "-q", branch])
        run(["git", "-C", str(clone), "checkout", "-q", *(["--orphan"] if code != 0 else []), branch])
    for rel, source in add.items():
        target = clone / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(source, Path):
            shutil.copyfile(source, target)
        else:
            target.write_text(source, encoding="utf-8")
    run(["git", "-C", str(clone), "add", "-A"])
    code, _ = run(["git", "-C", str(clone), "diff", "--cached", "--quiet"])
    if code == 0:
        return True, "nothing to publish"
    author = ["-c", "user.name=adw-test3", "-c", "user.email=adw-test3@users.noreply.github.com"]
    code, out = run(["git", "-C", str(clone), *author, "commit", "-q", "-m", message])
    if code != 0:
        return False, scrub(out.strip()[-300:])
    code, out = run(["git", "-C", str(clone), "push", "-q", "origin", f"HEAD:refs/heads/{branch}"], timeout=600)
    return code == 0, scrub(out.strip()[-300:])

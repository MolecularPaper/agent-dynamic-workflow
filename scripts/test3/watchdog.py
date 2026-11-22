#!/usr/bin/env python3
"""The unattended operator of the third test run. One tick (from a systemd timer or cron, every 30 minutes) does
what the operator session did by hand in the second run, on the machine that runs ADW:

1. keeps ``adw serve`` up (``serve.sh start`` when the dashboard does not answer);
2. approves budget questions while the spend on paid APIs stays under the cap;
3. gives a message that failed on every attempt one more set of attempts, once, and reports it after that;
4. starts the run of the next milestone on the test's base branch;
5. when a run has finished, runs the merge gate on its branch (``gate.py``: build, tests, simulation, picture,
   the three release archives and their verification). A branch that passes is merged into the base branch
   and pushed, and its archives go to the builds branch; one that fails gets a follow-up run with the failing
   commands as its instruction, ``max_fix_runs`` times;
6. at the end of the test window cancels the run in progress, writes the last report and stops the runtime;
7. writes a progress report with screen captures whenever something changed (``report.py``).

GitHub is used for storage and synchronization only: no pull request, no Actions job, no release. Everything
the tick decides is in ``<T3_HOME>/watchdog/state.json`` and its log, and both go to the progress branch.

    watchdog.py --plan scripts/test3/milestones.yaml [--once-report] [--dry-run]
"""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate  # noqa: E402
import preflight  # noqa: E402
import report  # noqa: E402
from lib import PAUSE, iso, look_criteria, now, pause_in_force, run, scrub  # noqa: E402

DASHBOARD = os.environ.get("ADW_DASHBOARD", "http://127.0.0.1:8765")
HOME = Path(os.environ.get("T3_HOME", Path.home() / "adw-test3"))
SUBSCRIPTION_PROVIDERS = {"anthropic"}  # billed by a plan, not per call: outside the API spend cap
STARTUP_WINDOW = 240  # seconds a started runtime gets to restore its ledger and open the dashboard port
MAX_PUBLISH_BYTES = 95 * 1024 * 1024  # GitHub refuses files of 100 MB; a larger archive is reported, not pushed
RESUMED = "resumed.json"   # pauses that are over and not yet in the state file: the next tick records them
LOOK = "화면 확인"          # the name of the gate's visual step (gate.look_command)


class Dashboard:
    """The ADW dashboard API. A failed call is logged and answered with None: the tick goes on with what it has."""

    def __init__(self, base: str, log) -> None:
        self.base, self.log = base, log

    def call(self, path: str, body: dict | None = None, timeout: float = 60) -> dict | None:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method="POST" if body is not None else "GET",
                                         headers={"Content-Type": "application/json"} if body is not None else {})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                parsed = json.loads(response.read().decode())
            return parsed if isinstance(parsed, dict) else None
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode(errors="replace")[:200]
            except (OSError, http.client.HTTPException, ValueError):
                detail = ""
            self.log(f"dashboard {path} -> {exc.code} {detail}")
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            self.log(f"dashboard {path} failed: {exc}")
        return None

    def overview(self) -> dict | None:
        body = self.call("/api/overview")
        return body if body is not None and isinstance(body.get("runs"), list) else None


# ---------------------------------------------------------------------------- decisions (no I/O)
def set_pause(home: Path, reason: str, keep_running: bool) -> dict:
    """Write the marker. No lock is taken: a tick that is running reads the marker before it starts a run, gates
    or merges, so a pause holds from this moment whatever that tick was doing."""
    path = home / "watchdog" / PAUSE
    path.parent.mkdir(parents=True, exist_ok=True)
    marker = {"at": (pause_in_force(home) or {}).get("at") or iso(), "reason": reason,
              "runtime": "running" if keep_running else "stopped"}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(marker, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    return marker


def end_pause(home: Path) -> dict | None:
    """Remove the marker and leave the pause that ended for the next tick to record (None when not paused)."""
    marker = pause_in_force(home)
    if marker is None:
        return None
    done_path = home / "watchdog" / RESUMED
    try:
        done = json.loads(done_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        done = []
    ended = {"from": marker.get("at"), "to": iso(), "reason": marker.get("reason"), "runtime": marker.get("runtime")}
    tmp = done_path.with_suffix(".tmp")
    tmp.write_text(json.dumps([*(done if isinstance(done, list) else []), ended], ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(done_path)
    (home / "watchdog" / PAUSE).unlink(missing_ok=True)
    return ended


def operator_pause(home: Path, serve: str, *, pause: str | None, keep_running: bool, resume: bool) -> str | None:
    """Apply ``--pause REASON [--keep-running]`` or ``--resume`` before the tick; returns what to say when a tick
    is already running (None when neither option was given). The tick that follows writes the report and, after
    a resume, starts the runtime again."""
    if pause is not None:
        marker = set_pause(home, pause, keep_running)
        print(f"paused since {marker['at']} ({marker['runtime']}): {marker['reason']}")
        if not keep_running:
            code, out = run([serve, "stop"], timeout=300)
            print(out.strip() or f"serve.sh stop: exit code {code}")
        return "a tick is running: it reads the pause before it starts a run, gates or merges; its report follows"
    if resume:
        ended = end_pause(home)
        print(f"the pause since {ended['from']} is over ({ended['reason']})" if ended else "the test was not paused")
        # Started here, not left to the tick: on 2026-11-22 the timer's tick held the lock when the operator
        # resumed, this call returned, and the runtime stayed down until it was started by hand.
        code, out = run([serve, "start"], timeout=300)
        print(out.strip() or f"serve.sh start: exit code {code}")
        return "a tick is running: the runtime was started here, the next tick goes on"
    return None


def window_end(state: dict, days: float) -> datetime | None:
    try:
        return datetime.fromisoformat(str(state.get("started_at"))) + timedelta(days=days) if state.get("started_at") else None
    except ValueError:
        return None


def listed_commands(plan: dict, milestone_id: str) -> str:
    return "\n".join(f"- `{c['local']}`" for c in gate.acceptance_commands(plan, milestone_id) if c["local"])


def look_section(plan: dict, milestone_id: str) -> str:
    """What the run is told about the visual check ("" when the plan has no screen criteria): the pictures, the
    criteria, and that its own Workers can look."""
    criteria = look_criteria(plan, milestone_id)
    if not criteria:
        return ""
    pictures = ", ".join(f"`{p['file']}`" + (f"({p['caption']})" if p.get("caption") else "")
                         for p in (plan.get("look") or {}).get("pictures") or [])
    return ("\n화면 기준(그림을 보고 판정): 위 명령이 모두 통과하면, 그 명령이 만든 그림 " + pictures + " 을 모델이 직접 보고 아래 기준과 "
            "대조한다. 분명히 어긋난 기준이 하나라도 있으면 병합하지 않고, 모델이 그림에서 본 것과 어긋난 기준을 지시로 하는 보완 run 을 "
            "시작한다. \"빈 화면이 아니다\"는 화면이 올바르다는 증거가 아니다. Worker 는 `view_image` 도구로 그림을 직접 볼 수 있다. 화면을 "
            "그리는 코드를 만들거나 고친 작업, 그것을 검증하는 작업은 그림을 직접 보고, 본 것을 제출 요약에 적는다.\n"
            + "\n".join(f"{i}. {c}" for i, c in enumerate(criteria, 1)) + "\n")


def instruction_for(plan: dict, milestone: dict) -> str:
    """The directive of a milestone run: its goal, the rules every milestone shares, and what will decide whether
    its branch is merged: the commands the gate runs and what must be on the screen."""
    return (f"[{milestone['id']}] {milestone.get('title', '')}\n\n{milestone['goal'].strip()}\n\n"
            f"{(plan.get('common') or '').strip()}\n\n"
            "수락 기준(기계 검사): 이 run 의 결과 브랜치를 깨끗한 체크아웃에서 받아 아래 명령을 순서대로 실행한다. 모든 명령의 종료 코드가 "
            "0 이어야 기준 브랜치에 병합된다. 하나라도 실패하면 병합하지 않고 실패한 명령과 출력을 지시로 하는 보완 run 을 시작한다.\n"
            f"{listed_commands(plan, milestone['id'])}\n{look_section(plan, milestone['id'])}")


def fix_instruction(plan: dict, milestone: dict, result: dict, unresolved: list[str]) -> str:
    """The directive of a follow-up run on a branch the gate turned down."""
    parts = [f"[{milestone['id']} 보완] {milestone.get('title', '')}",
             "이 run 의 기준 브랜치는 직전 run 의 결과 브랜치다. 새 기능을 추가하지 말고 아래에서 지적된 것만 고친다. 테스트나 검사를 "
             "지우거나 건너뛰거나 약하게 만들어 통과시키지 않는다."]
    failed = gate.failures(result)
    if result.get("problem"):
        parts.append(f"병합 게이트를 시작하지 못했다: {result['problem']}")
    commands = [r for r in failed if r["name"] != LOOK]
    if commands:
        parts.append("병합 게이트에서 실패한 명령(깨끗한 체크아웃에서 실행, 종료 코드와 출력 끝부분):")
        parts += [f"$ {r['run']}\n종료 코드 {r['exit_code']}\n{r['output'][-1500:].strip()}" for r in commands]
    parts += ["병합 게이트의 화면 확인에서 불합격했다. 수락 명령이 만든 그림을 모델이 직접 보고 화면 기준과 대조한 결과다. 그림이 기준대로 "
              "보이도록 고친다. 고친 뒤에는 Worker 가 `view_image` 로 그림을 직접 보고 확인한다.\n" + r["output"][-3000:].strip()
              for r in failed if r["name"] == LOOK]
    if unresolved:
        parts.append("Director 가 검토 한도에서 미해결 사항을 남기고 닫은 작업 지시서가 있다. 각 지시서의 미해결 사항을 해소한다:\n"
                     + "\n".join(f"- {u}" for u in unresolved))
    parts.append(f"{(plan.get('common') or '').strip()}\n\n수락 기준(기계 검사, 모두 종료 코드 0):\n"
                 f"{listed_commands(plan, milestone['id'])}\n{look_section(plan, milestone['id'])}".rstrip())
    return "\n\n".join(parts) + "\n"


def api_spend(details: list[dict], model_provider: dict[str, str]) -> float:
    """Spend on providers billed per call. Fail safe: a usage row counts unless every model of it is known to
    belong to a subscription provider."""
    total = 0.0
    for detail in details:
        for row in detail.get("usage_by_agent", []):
            providers = {model_provider.get(m, "?") for m in row.get("models") or []}
            if not providers or providers - SUBSCRIPTION_PROVIDERS:
                total += float(row.get("usd", 0) or 0)
    return round(total, 4)


# ---------------------------------------------------------------------------- the tick
class Watchdog:
    def __init__(self, plan: dict, *, home: Path, game_dir: Path, serve: str, dry_run: bool = False,
                 dashboard: Dashboard | None = None) -> None:
        self.plan, self.home, self.game, self.serve, self.dry_run = plan, home, game_dir, serve, dry_run
        self.dir = home / "watchdog"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dash = dashboard or Dashboard(DASHBOARD, self.log)
        self.state_path = self.dir / "state.json"
        self.state: dict = {}
        self.alerts: list[str] = []
        self.gate_result: dict | None = None
        self.env = self._tool_env()

    # ----- plumbing
    def log(self, message: str) -> None:
        line = f"{iso()} {scrub(message)}"
        print(line, flush=True)
        with (self.dir / "watchdog.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _tool_env(self) -> dict[str, str]:
        """What gate and screenshot commands run with: the test's Python (cmake, ziglang) first on PATH and the
        software Vulkan driver for off-screen pictures on a host without a GPU."""
        env = {"PATH": f"{self.home / 'venv' / 'bin'}:{os.environ.get('PATH', '')}", "T3_HOME": str(self.home)}
        icd = sorted(Path("/usr/share/vulkan/icd.d").glob("lvp_icd*.json")) if Path("/usr/share/vulkan/icd.d").is_dir() else []
        if icd and "VK_ICD_FILENAMES" not in os.environ:
            env["VK_ICD_FILENAMES"] = str(icd[0])
        return env

    def load(self) -> bool:
        if self.state_path.exists():
            try:
                self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                self.log(f"state.json is unreadable ({exc}); left untouched for the operator, this tick does nothing")
                return False
        if not isinstance(self.state, dict):
            self.log("state.json is not an object; left untouched for the operator, this tick does nothing")
            return False
        for key, default in (("started_at", None), ("finished", False), ("milestones", {}), ("restarts", 0),
                             ("redelivered", []), ("reports", 0), ("fingerprint", None), ("reported_commit", None),
                             ("attempts", []), ("pauses", []), ("paused", None)):
            self.state.setdefault(key, default)
        return True

    def pause(self) -> dict | None:
        """The operator's pause as this tick finds it; the state file carries it into the reports. Pauses that
        ended since the last tick are recorded first."""
        done_path = self.dir / RESUMED
        if done_path.exists() and not self.dry_run:
            try:
                done = json.loads(done_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                done = []
            self.state["pauses"] += [d for d in done if isinstance(d, dict)] if isinstance(done, list) else []
            done_path.unlink(missing_ok=True)
        self.state["paused"] = pause_in_force(self.home)
        return self.state["paused"]

    def held(self, what: str) -> bool:
        """True while the operator's pause is in force. Read again at each step that cannot be taken back: the
        pause may have been set while this tick was building a report or gating."""
        marker = pause_in_force(self.home)
        if marker is None:
            return False
        self.log(f"paused by the operator since {marker.get('at')}: {what} ({marker.get('reason')})")
        return True

    def save(self) -> None:
        if self.dry_run:
            return
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)

    def remote_url(self) -> str:
        return run(["git", "-C", str(self.game), "remote", "get-url", "origin"])[1].strip()

    # ----- 1. the runtime
    def ensure_serve(self) -> bool:
        if self.dash.overview() is not None:
            return True
        if self.dry_run:
            self.log("dashboard unreachable (dry run: not starting the runtime)")
            return False
        self.log("dashboard unreachable: starting the runtime")
        code, out = run([self.serve, "start"], timeout=900, env=self.env)
        if code != 0:
            self.log(f"serve.sh start failed ({code}): {out.strip()[-300:]}")
        deadline = time.monotonic() + STARTUP_WINDOW
        while time.monotonic() < deadline:
            if self.dash.overview() is not None:
                self.state["restarts"] += 1
                return True
            time.sleep(5)
        self.alerts.append(f"런타임이 {STARTUP_WINDOW}초 안에 응답하지 않습니다. 호스트의 serve 로그를 확인해야 합니다.")
        return False

    # ----- 1b. starting over
    def restart(self, rows: dict[str, dict], reason: str) -> bool:
        """Start the test again from the first milestone with a new window (``--restart REASON``): the runs of
        this start are cancelled, what was started is kept as a closed attempt, and the rest of this tick starts
        the first milestone on the base branch. The report numbers go on; the test keeps its number. Refused once
        a milestone is merged: the base branch then holds work that starting over would build on."""
        merged = [m for m, record in self.state["milestones"].items() if record.get("merged")]
        if merged:
            self.alerts.append(f"다시 시작하지 않았습니다: {', '.join(merged)} 이 이미 기준 브랜치에 병합되어 있습니다. "
                               "기준 브랜치를 어떻게 할지 운영자가 먼저 정해야 합니다.")
            self.log(f"restart refused: {merged} already merged into {self.plan['base_branch']}")
            return False
        runs: list[str] = []
        for milestone_id, record in self.state["milestones"].items():
            for run_id in [*record.get("previous_runs", []), *([record["run"]] if record.get("run") else [])]:
                runs.append(run_id)
                row = rows.get(run_id)
                if row is not None and row.get("state") not in ("finished", "cancelled"):
                    self.log(f"restart: cancelling {run_id} ({milestone_id}, {row.get('state')})")
                    if not self.dry_run:
                        self.dash.call(f"/api/runs/{run_id}/cancel", {})
        self.state["attempts"].append({"started_at": self.state.get("started_at"), "ended_at": iso(), "reason": reason,
                                       "runs": runs})
        self.state.update({"started_at": None, "finished": False, "milestones": {}, "redelivered": []})
        for key in ("finished_at", "final_report"):
            self.state.pop(key, None)
        self.log(f"restart: start {len(self.state['attempts'])} is closed ({reason}); the test starts again with a new window")
        return True

    # ----- 2. budget questions
    def approve_budgets(self, rows: dict[str, dict]) -> None:
        asking = [r for r in rows.values() if (r.get("open_question") or {}).get("kind") == "budget"]
        if not asking:
            return
        models = self.dash.call("/api/models") or {}
        provider = {m["id"]: m["provider"] for m in models.get("models", []) if isinstance(m, dict) and "id" in m and "provider" in m}
        details = [d for d in (self.dash.call(f"/api/runs/{run_id}") for run_id in rows) if d]
        if len(details) != len(rows) or not provider:
            self.log("budget questions wait for the next tick: the spend could not be read completely")
            return
        spend, cap, step = api_spend(details, provider), float(self.plan["api_spend_cap_usd"]), float(self.plan["budget_increase_usd"])
        for row in asking:
            question = row["open_question"]
            if spend + step > cap:
                self.alerts.append(f"{row['run']}: 예산 질문을 승인하지 않았습니다. 유료 API 지출 {spend} USD 에 {step} USD 를 더하면 "
                                   f"상한 {cap} USD 를 넘습니다.")
                continue
            self.log(f"{row['run']}: budget question -> +{step} USD (api spend {spend} of {cap})")
            if not self.dry_run:
                self.dash.call(f"/api/runs/{row['run']}/answer", {"text": "예산을 증액합니다. 계속 진행하세요.", "budget_usd": step,
                                                                  "question_id": question.get("id")})

    # ----- 3. undeliverable messages
    def redeliver(self, rows: dict[str, dict]) -> None:
        for row in rows.values():
            # a run that is over keeps its dead letters in the ledger: sending them again serves nobody
            if not row.get("dead_letters") or row.get("state") in ("cancelled", "finished"):
                continue
            detail = self.dash.call(f"/api/runs/{row['run']}") or {}
            for message in detail.get("dead_letter_rows", []):
                key = f"{row['run']}:{message['id']}"
                if key in self.state["redelivered"]:
                    self.alerts.append(f"{row['run']}: {message.get('to')} 에게 보낸 {message.get('type')} 메시지가 재전달 뒤에도 모든 시도에서 "
                                       f"실패했습니다. 마지막 오류: {str(message.get('error', ''))[:200]}")
                    continue
                self.log(f"{row['run']}: redelivering {message.get('type')} to {message.get('to')} ({message['id']}), once")
                if not self.dry_run:
                    self.dash.call(f"/api/runs/{row['run']}/redeliver", {"message_id": message["id"]})
                    self.state["redelivered"].append(key)

    # ----- 4-6. milestones
    def active(self) -> tuple[dict, dict] | None:
        """The first milestone that is not merged, with its record."""
        for milestone in self.plan["milestones"]:
            record = self.state["milestones"].setdefault(milestone["id"], {"run": None, "merged": False})
            if not record.get("merged"):
                return milestone, record
        return None

    def not_ready(self) -> list[str]:
        """Why no run may be started on this host now ([] when it may). The first start on the test host ran for
        an hour on a git that could not merge: a run is started only where the checks have passed."""
        problems = preflight.quick()
        if self.plan.get("require_preflight"):
            result = preflight.stored(self.home)
            if result is None:
                problems.append(f"이 호스트에서 사전 점검을 실행한 기록이 없습니다. 조치: python3 {Path(preflight.__file__).name} --rehearsal")
            elif not result.get("passed") or not result.get("rehearsal"):
                failed = [c["name"] for c in result.get("checks", []) if c.get("required") and not c.get("ok")]
                problems.append("사전 점검을 통과하지 못했습니다" + (f"({', '.join(failed)})" if failed else "(리허설을 실행하지 않음)")
                                + f". 조치: {self.home / preflight.RESULT} 의 조치를 수행한 뒤 사전 점검을 다시 실행합니다")
        return problems

    def advance(self, rows: dict[str, dict], over: bool) -> None:
        current = self.active()
        if current is None:
            return
        milestone, record = current
        run_id = record.get("run")
        if run_id is None:
            if over:
                return
            base = record.get("fix_base") or f"origin/{self.plan['base_branch']}"
            if base.startswith("origin/"):
                code, out = run(["git", "-C", str(self.game), "fetch", "--quiet", "origin", self.plan["base_branch"]], timeout=300)
                if code != 0:
                    self.log(f"git fetch of the base failed ({code}): {out.strip()[-200:]}; the run waits for the next tick")
                    return
            text = record.get("fix_instruction") or instruction_for(self.plan, milestone)
            blocked = self.not_ready()
            if blocked:
                self.log(f"{milestone['id']}: no run is started: {' | '.join(blocked)}")
                self.alerts += [f"{milestone['id']}: run 을 시작하지 않았습니다. {problem}" for problem in blocked]
                return
            if self.held(f"{milestone['id']}: no run is started"):
                return
            self.log(f"{milestone['id']}: starting a run on {base}")
            if self.dry_run:
                return
            answer = self.dash.call("/api/runs", {"instruction": text, "base_branch": base})
            if answer and answer.get("run"):
                record["run"] = answer["run"]
                record.pop("fix_instruction", None)
                self.state["started_at"] = self.state["started_at"] or iso()
                self.save()  # a tick that dies while it writes its report must not start this milestone twice
            return
        row = rows.get(run_id)
        if row is None:
            self.alerts.append(f"{milestone['id']}: 기록된 run {run_id} 을 런타임이 알지 못합니다.")
            return
        if row.get("state") == "cancelled":
            self.log(f"{milestone['id']}: run {run_id} was cancelled; the milestone is started again")
            record.setdefault("previous_runs", []).append(run_id)
            record["run"] = None
            return
        if row.get("state") == "blocked":
            self.alerts.append(f"{milestone['id']}: run {run_id} 이 배달 실패 메시지만 남기고 멈췄습니다.")
        if row.get("state") == "stalled":
            self.alerts.append(f"{milestone['id']}: run {run_id} 에 처리할 메시지가 하나도 없습니다(메시지 유실). 운영자 확인이 필요합니다.")
        if row.get("state") != "finished" or self.held(f"{milestone['id']}: the finished run {run_id} is not gated"):
            return
        self.judge(milestone, record, row)

    def judge(self, milestone: dict, record: dict, row: dict) -> None:
        """A finished run: gate its branch, then merge it or order the fix."""
        run_id = record["run"]
        ref = f"adw/{run_id}/_base"
        commands = gate.acceptance_commands(self.plan, milestone["id"])
        self.log(f"{milestone['id']}: run {run_id} finished; gating {ref} ({len(commands)} commands)")
        if self.dry_run:
            return
        result = gate.run_gate(self.game, ref, commands, self.home / "gate-tree", self.env)
        self.gate_result = result
        unresolved = list(row.get("unresolved_work_orders") or []) if self.plan.get("gate_requires_resolved", True) else []
        record["gate"] = {"at": result["at"], "commit": result.get("commit"), "passed": result["passed"],
                          "failed": [r["name"] for r in gate.failures(result)], "unresolved": unresolved}
        if self.held(f"{milestone['id']}: the gate result of {run_id} is not acted on"):
            record.pop("gate", None)  # the branch is gated again after the pause, by the rules in force then
            self.gate_result = None
            return
        waiting = gate.undecided(result)
        if waiting:
            # no verdict is not a failure: nothing is ordered to be fixed, the branch is gated again at the next tick
            record["gate"]["undecided"] = waiting
            self.alerts.append(f"{milestone['id']}: 병합 게이트의 {', '.join(waiting)} 단계가 판정을 내지 못했습니다(모델을 호출하지 못함). "
                               "병합하지 않았고 보완 run 도 시작하지 않았습니다. 다음 tick 에 다시 검사합니다.")
            self.log(f"{milestone['id']}: gate without a verdict ({waiting}); gated again at the next tick")
            return
        if result["passed"] and not unresolved:
            merged = self.merge(ref, f"{milestone['id']}: {milestone.get('title', '')} (ADW run {run_id})")
            if merged:
                record.update({"merged": True, "merged_commit": merged, "merged_at": iso()})
                self.save()
                self.log(f"{milestone['id']}: merged into {self.plan['base_branch']} at {merged[:12]}")
                self.publish_builds(milestone["id"], Path(result["tree"]) / "dist")
            return
        done = int(record.get("fix_runs", 0))
        if done >= int(self.plan.get("max_fix_runs", 2)):
            self.alerts.append(f"{milestone['id']}: 보완 run {done}회 뒤에도 병합 게이트를 통과하지 못했습니다. 실패: "
                               f"{record['gate']['failed'] or unresolved}. 운영자 결정이 필요합니다.")
            return
        notes = self.open_issues(run_id, unresolved)
        record.update({"fix_runs": done + 1, "fix_base": ref, "run": None,
                       "fix_instruction": fix_instruction(self.plan, milestone, result, notes)})
        record.setdefault("previous_runs", []).append(run_id)
        self.log(f"{milestone['id']}: gate failed ({record['gate']['failed'] or unresolved}); follow-up run {done + 1} is due")

    def open_issues(self, run_id: str, unresolved: list[str]) -> list[str]:
        if not unresolved:
            return []
        detail = self.dash.call(f"/api/runs/{run_id}") or {}
        notes = {e.get("work_item"): str(e.get("summary", ""))[:600] for e in detail.get("escalations", [])
                 if e.get("sender") == "director" and e.get("work_item") in unresolved}
        return [f"{w}: {notes.get(w, '(Director 의 미해결 사항 기록을 읽지 못했다)')}" for w in unresolved]

    def merge(self, ref: str, message: str) -> str | None:
        """Merge ``ref`` into the base branch in a worktree of its own and push the base. Plain git: no pull
        request, no CI job of the hosting service."""
        base, tree = self.plan["base_branch"], self.home / "merge-tree"
        g = ["git", "-C", str(self.game)]
        t = ["git", "-C", str(tree), "-c", "user.name=adw-test3", "-c", "user.email=adw-test3@users.noreply.github.com"]
        steps: list[tuple[str, list[str], int]] = [("fetch", [*g, "fetch", "--quiet", "origin", base], 300),
                                                   ("prune", [*g, "worktree", "prune"], 60)]
        if not (tree / ".git").exists():
            steps.append(("worktree", [*g, "worktree", "add", "--detach", "--force", str(tree), f"origin/{base}"], 600))
        steps += [("reset", [*t, "reset", "--hard", "--quiet"], 120),
                  ("checkout", [*t, "checkout", "--detach", "--quiet", f"origin/{base}"], 300),
                  ("merge", [*t, "merge", "--no-ff", "--no-edit", "-m", message, ref], 300),
                  ("push", [*t, "push", "--quiet", "origin", f"HEAD:refs/heads/{base}"], 600),
                  ("fetch", [*g, "fetch", "--quiet", "origin", base], 300)]
        for label, argv, timeout in steps:
            code, out = run(argv, timeout=timeout)
            if code != 0:
                if label == "merge":
                    run([*t, "merge", "--abort"])
                self.alerts.append(f"{ref} 를 {base} 에 병합하지 못했습니다({label} 단계, 종료 코드 {code}): {out.strip()[-300:]}")
                self.log(f"merge of {ref} into {base} failed at the {label} step ({code}): {out.strip()[-300:]}")
                return None
        return run([*t, "rev-parse", "HEAD"])[1].strip()

    def publish_builds(self, milestone_id: str, dist: Path) -> None:
        if not dist.is_dir():
            self.alerts.append(f"{milestone_id}: 병합은 되었지만 dist/ 가 없어 빌드 산출물을 올리지 못했습니다.")
            return
        files: dict[str, Path | str] = {}
        for path in sorted(dist.iterdir()):
            if not path.is_file():
                continue
            if path.stat().st_size > MAX_PUBLISH_BYTES:
                self.alerts.append(f"{milestone_id}: {path.name} 은 {path.stat().st_size // (1024 * 1024)} MB 로 저장소 파일 한도에 가까워 "
                                   "올리지 않았습니다(호스트의 gate-tree/dist 에 있습니다).")
                continue
            files[f"{milestone_id}/{path.name}"] = path
        if not files:
            return
        files["README.md"] = self.builds_readme(milestone_id, sorted(files))
        ok, detail = report.publish(self.home / "builds-clone", self.remote_url(), self.plan["builds_branch"], files,
                                    f"builds: {milestone_id}")
        self.log(f"{milestone_id}: {len(files) - 1} archive(s) " + ("published to " + self.plan["builds_branch"] if ok else f"NOT published: {detail}"))

    def builds_readme(self, latest: str, names: list[str]) -> str:
        merged = [m["id"] for m in self.plan["milestones"] if self.state["milestones"].get(m["id"], {}).get("merged") or m["id"] == latest]
        return ("# 빌드 산출물\n\n병합 게이트를 통과한 마일스톤의 실행 파일 묶음입니다. 폴더 이름이 마일스톤입니다.\n\n"
                f"- 최신: `{latest}` ({iso()})\n- 올라온 마일스톤: {', '.join(merged)}\n\n"
                + "\n".join(f"- `{n}`" for n in names) + "\n\n"
                "Linux·Windows 묶음은 테스트 호스트에서 실행해 확인했습니다(Windows 는 Wine). macOS 묶음은 Linux 호스트에서 실행할 수 없어 "
                "파일 형식과 번들 구성만 확인했습니다. 서명되지 않은 앱이므로 처음 열 때 Finder 에서 우클릭 후 '열기'를 선택해야 합니다.\n")

    def finish(self, rows: dict[str, dict]) -> None:
        """The test window is over: the run in progress is cancelled, nothing new starts, the runtime stops."""
        current = self.active()
        if current is not None:
            milestone, record = current
            row = rows.get(record.get("run") or "")
            if row is not None and row.get("state") not in ("finished", "cancelled"):
                self.log(f"test window over: cancelling {record['run']} ({milestone['id']}, {row.get('state')})")
                if not self.dry_run:
                    self.dash.call(f"/api/runs/{record['run']}/cancel", {})
                record["cancelled_at_window_end"] = True
        self.state["finished"] = True
        self.state["finished_at"] = iso()
        self.log("test window over: no further runs are started")

    # ----- 7. the progress report
    def write_report(self, rows: dict[str, dict], force: bool = False) -> None:
        current = self.active()
        record = current[1] if current else {}
        run_id = record.get("run") or (record.get("previous_runs") or [None])[-1]
        row = rows.get(run_id or "")
        ref = f"adw/{run_id}/_base" if run_id else f"origin/{self.plan['base_branch']}"
        code, head = run(["git", "-C", str(self.game), "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"])
        if code != 0:
            ref = f"origin/{self.plan['base_branch']}"
            code, head = run(["git", "-C", str(self.game), "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"])
        head = head.strip() if code == 0 else None
        mark = report.fingerprint(self.state, row, head) + ("!" if self.alerts else "")
        if not force and mark == self.state.get("fingerprint"):
            return
        if self.dry_run:
            self.log("a progress report is due (dry run: not written)")
            return
        number = int(self.state["reports"]) + 1
        stamp = now().strftime("%Y%m%d-%H%M")
        out = self.dir / "reports"
        img = out / "img"
        prefix = f"{number:04d}"
        build, shots = None, []
        if head and self.plan.get("report_build"):
            build = gate.run_gate(self.game, ref, [{"name": c.get("name") or c["run"], "run": c["run"], "timeout": int(c.get("timeout", 1800))}
                                                   for c in self.plan["report_build"]], self.home / "report-tree", self.env)
            if build["passed"]:
                shots = report.take_shots(Path(build["tree"]), self.plan.get("screenshots") or [], img, prefix, self.env)
        img.mkdir(parents=True, exist_ok=True)
        problem = report.dashboard_shot(DASHBOARD + "/", img / f"{prefix}-dashboard.png")
        dashboard = f"{prefix}-dashboard.png" if problem is None else None
        end = window_end(self.state, float(self.plan.get("days", 14)))
        text = report.render(number=number, plan=self.plan, state=self.state, run_row=row,
                             changes=report.git_changes(self.game, self.state.get("reported_commit"), head),
                             shots=shots, build=build, dashboard=dashboard, gate=self.gate_result, alerts=self.alerts,
                             window_end=iso(end) if end else None)
        name = f"{prefix}-{stamp}.md"
        (out / name).write_text(text, encoding="utf-8")
        files: dict[str, Path | str] = {f"reports/{name}": out / name, "README.md": report.index(out),
                                        "ops/state.json": json.dumps(self.state, indent=2, ensure_ascii=False) + "\n"}
        files.update({f"reports/img/{p.name}": p for p in sorted(img.glob(f"{prefix}-*.png"))})
        log_path = self.dir / "watchdog.log"
        if log_path.exists():
            files["ops/watchdog.log"] = "\n".join(log_path.read_text(encoding="utf-8").splitlines()[-2000:]) + "\n"
        ok, detail = report.publish(self.home / "progress-clone", self.remote_url(), self.plan["progress_branch"], files,
                                    f"progress: report {prefix}")
        self.log(f"report {name} written" + ("" if ok else f"; NOT pushed: {detail}"))
        self.state.update({"reports": number, "fingerprint": mark, "reported_commit": head or self.state.get("reported_commit")})

    # ----- one tick
    def tick(self, force_report: bool = False, restart: str | None = None) -> int:
        if not self.load():
            return 1
        if self.state["finished"] and not force_report and restart is None:
            self.log("the test is finished; nothing to do")
            return 0
        pause = self.pause()
        if pause is not None and not self.state["finished"]:
            stopped = pause.get("runtime") != "running"
            self.alerts.append(f"운영자가 {pause.get('at')} 부터 테스트를 일시정지했습니다. 사유: {pause.get('reason')}. "
                               + ("런타임을 내렸고 조직은 일하지 않습니다. " if stopped else "조직은 계속 일합니다. ")
                               + "재개할 때까지 run 시작, 병합 게이트, 병합을 하지 않습니다.")
            if restart is not None:
                self.log("restart refused: the test is paused by the operator (--resume first)")
                restart = None
            if stopped:
                # the runtime is down on purpose: it is not started, and nothing of a run is touched
                overview = self.dash.overview() or {"runs": []}
                self.write_report({r["run"]: r for r in overview["runs"] if isinstance(r, dict) and r.get("run")}, force=force_report)
                self.save()
                return 0
        if (not self.state["finished"] or restart is not None) and not self.ensure_serve():
            # The one state that needs a person must not be the one state nothing is reported in: the alert of
            # ensure_serve lives in this process only, and the log is uploaded with a report. It is written when
            # the runtime goes down (the fingerprint changes) and not again on every tick it stays down.
            self.write_report({}, force=force_report)
            self.save()
            return 1
        overview = self.dash.overview() or {"runs": [], "health": {}}
        rows = {r["run"]: r for r in overview["runs"] if isinstance(r, dict) and r.get("run")}
        for branch, why in ((overview.get("health") or {}).get("ledger_mirror") or {}).get("held", {}).items():
            self.alerts.append(f"원장 미러가 {branch} 를 올리지 않고 있습니다: {why}")
        if restart is not None and self.restart(rows, restart):
            force_report = True
        if not self.state["finished"]:
            self.approve_budgets(rows)
            self.redeliver(rows)
            end = window_end(self.state, float(self.plan.get("days", 14)))
            over = end is not None and now() >= end
            if pause is None:
                self.advance(rows, over)
            if over:
                self.finish(rows)
            elif self.active() is None:
                self.state["finished"] = True
                self.state["finished_at"] = iso()
                self.log("every milestone is merged: the test is complete")
            # what this tick started, cancelled or approved is in the report it writes, not in the next one
            fresh = self.dash.overview()
            if fresh is not None:
                rows = {r["run"]: r for r in fresh["runs"] if isinstance(r, dict) and r.get("run")}
        self.write_report(rows, force=force_report or (self.state["finished"] and not self.state.get("final_report")))
        if self.state["finished"] and not self.dry_run:
            self.state["final_report"] = True
            run([self.serve, "stop"], timeout=120, env=self.env)
        self.save()
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", type=Path, default=Path(__file__).with_name("milestones.yaml"))
    ap.add_argument("--game-dir", type=Path, default=HOME / "game")
    ap.add_argument("--serve", default=str(Path(__file__).with_name("serve.sh")))
    ap.add_argument("--once-report", action="store_true", help="write a progress report now, whatever changed")
    ap.add_argument("--restart", metavar="REASON",
                    help="start the test again from the first milestone with a new window; REASON goes into the reports")
    ap.add_argument("--pause", metavar="REASON",
                    help="the operator fixes something: stop the runtime; no run is started, gated or merged until --resume")
    ap.add_argument("--keep-running", action="store_true",
                    help="with --pause: leave the runtime up (the organization works on; only starting, gating and merging wait)")
    ap.add_argument("--resume", action="store_true", help="end the operator's pause and go on")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.resume and args.pause is not None:
        ap.error("--pause and --resume exclude each other")
    plan = gate.load_plan(args.plan)
    (HOME / "watchdog").mkdir(parents=True, exist_ok=True)
    busy = operator_pause(HOME, args.serve, pause=args.pause, keep_running=args.keep_running, resume=args.resume) \
        or "a previous tick is still running; skipping this one"
    lock = (HOME / "watchdog" / "watchdog.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(busy)
        return 0 if args.pause is not None or args.resume else 1
    dog = Watchdog(plan, home=HOME, game_dir=args.game_dir, serve=args.serve, dry_run=args.dry_run)
    return dog.tick(args.once_report or args.pause is not None or args.resume, restart=args.restart)


if __name__ == "__main__":
    sys.exit(main())

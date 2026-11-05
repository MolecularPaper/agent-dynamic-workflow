"""ADW 2차 테스트 감시자(매시 1회 실행).

- 서빙 프로세스 생존 확인(죽었으면 bootstrap.sh로 재기동)
- 대시보드 API로 run 상태 수집: 예산 QUESTION 자동 응답(API 누계 < 상한), 명확화 QUESTION은 운영자 기록으로 남김
- 끝난 마일스톤 run의 PR이 CI 통과·병합 가능이면 병합하고 다음 마일스톤 run 투입
- 프로바이더 정지·오류·원장 미러 상태를 일일 요약 JSON에 기록

표준 라이브러리만 사용한다. GitHub 호출은 GITHUB_TOKEN(REST)이 있으면 urllib, 없으면 `gh api`를 쓴다.
사용: python scripts/test2/watchdog.py --milestones scripts/test2/milestones.yaml --repo OWNER/NAME [--game-dir DIR] [--dry-run]
"""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

DASHBOARD = os.environ.get("ADW_DASHBOARD", "http://127.0.0.1:8765")
STATE_DIR = Path(os.environ.get("TEST2_HOME", Path.home() / "adw-test2")) / "watchdog"
# Billed through a subscription, not an API key: the only usage left out of the API spend cap. Everything else
# counts, including a provider named differently in .adw/config.yaml and a model the catalog does not know, so a
# naming mismatch fails towards the cap, never away from it (the budget answers have no server-side cap).
SUBSCRIPTION_PROVIDERS = {"anthropic"}
FORCE_RESTART_AFTER = 3  # 연속 tick 동안 대시보드가 응답은 하지만 오류를 내면 서빙 프로세스를 강제 재기동한다
STARTUP_WINDOW = 180  # bootstrap 뒤 대시보드가 원장을 복원하고 포트를 열 때까지 기다리는 상한(초): 콜드 부팅에서 50초 넘게 걸린다
STARTUP_POLL = 5  # 그 동안 탐침 간격(초)
BOOTSTRAP_TIMEOUT = 1800  # bootstrap.sh(clone·uv sync·pip 포함) 상한. 멈춘 자식 프로세스가 tick을 영원히 잡아 두지 않게 한다
FETCH_TIMEOUT = 300  # run 시작 전 `git fetch` 상한; 초과하면 다른 fetch 실패처럼 다음 tick으로 미룬다
OPS_BRANCH = "ops/watchdog"  # 게임 저장소의 운영 기록 브랜치: 상태 파일·요약·일지·트레이스·로그. 호스트 VM이 재생성되면 여기서 복원한다.
# adw/ 아래에 두면 안 된다: 원장 미러가 재생성된 호스트에서 refs/heads/adw/*를 로컬로 가져온 뒤 매 동기화마다
# `push --force refs/heads/adw/*`(mirror.py)로 그 시점의 스냅샷으로 되돌려, 이후의 기록이 모두 사라진다
OPS_TIMEOUT = 120  # 운영 기록 브랜치의 clone·fetch·push 상한
EPOCH = "1970-01-01T00:00:00+00:00"  # adopt_run marker that accepts a run of any age


def now() -> datetime:
    return datetime.now(UTC)


USERINFO = re.compile(r"(?<=://)[^/\s@]+@")  # user:token@ in a url
QUERY_SECRET = re.compile(r"([?&][^=&\s]*(?:key|token|secret|sig|password|passwd)[^=&\s]*=)[^&\s'\"]+", re.I)  # ?key=sk-...
BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.I)  # Authorization: Bearer <token>


def scrub(text: str) -> str:
    """``text`` with the secrets a url or a provider message can carry removed: the userinfo of a url (the ops url
    is the one bootstrap cloned with and carries a token for a private repository), the value of a key/token/secret
    query parameter and a bearer token. Everything the watchdog writes to files that are pushed to the game
    repository (its log, the day summary, the question log) passes through it. The watchdog cannot use
    ``adw.secrets.redact`` (standard library only, and the provider keys may live in secrets.yaml rather than in
    cron's environment), so the redaction is by pattern."""
    return BEARER.sub("Bearer <redacted>", QUERY_SECRET.sub(r"\1<redacted>", USERINFO.sub("", text)))


def scrub_deep(obj: object) -> object:
    """``scrub`` applied to every string inside a JSON-like value (the runtime's health snapshot, a question)."""
    if isinstance(obj, str):
        return scrub(obj)
    if isinstance(obj, dict):
        return {k: scrub_deep(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub_deep(v) for v in obj]
    return obj


def log(msg: str) -> None:
    line = f"{now().isoformat(timespec='seconds')} {scrub(msg)}"
    print(line)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / "watchdog.log").open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def write_json(path: Path, obj: dict) -> None:
    """Write through a temporary file and rename it into place: a tick killed mid-write (cron, reboot, OOM, a full
    disk) leaves the previous file whole instead of half of the new one, which no later tick could read."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def error_body(exc: urllib.error.HTTPError) -> str:
    """The first 200 characters of an HTTP error's body. urllib does not pre-read it: ``exc.read()`` is a socket read
    inside the handler, and a reset or a short read there must not escape the handler that was meant to swallow
    the error. The status code is what matters; the body is a courtesy."""
    try:
        return exc.read().decode(errors="replace")[:200]
    except (OSError, http.client.HTTPException, ValueError):
        return "<body unreadable>"


def overview_shaped(body: object) -> bool:
    """Whether a body is this dashboard's overview: the handler always sends ``runs`` (a list) and ``health`` (an
    object). Anything else, however truthy ({"status": "ok"}, {"detail": "Not Found"}), is some other listener on the
    port or a wrong ADW_DASHBOARD, and must be read as a failure rather than walked with .get()."""
    return isinstance(body, dict) and isinstance(body.get("runs"), list) and isinstance(body.get("health", {}), dict)


# ------------------------------------------------------------------ dashboard
def api(path: str, body: dict | None = None) -> dict:
    """One dashboard call. Any failure is logged and answered with ``{}`` so a tick finishes: a 409 on an
    answer (the question was answered elsewhere since the poll) or a 400/500 on one run must not stop the
    budget approvals, merges and the daily summary for every other run, and a process that dies or hangs
    mid-tick (connection refused or reset, the 60 s timeout, a cut-off body) is what the next tick's probe
    is for. An empty answer to ``POST /api/runs`` is reconciled by ``adopt_run`` on the next tick."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(DASHBOARD + path, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json"} if body is not None else {})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            parsed = json.loads(res.read().decode())
        if not isinstance(parsed, dict):  # not this dashboard: json_response always sends an object, so something
            # else holds the port (or ADW_DASHBOARD points elsewhere). A failure, not a view to walk with .get().
            log(f"dashboard {path} answered a {type(parsed).__name__}, not an object")
            return {}
        return parsed
    except urllib.error.HTTPError as exc:
        log(f"dashboard {path} -> {exc.code} {error_body(exc)}")
        return {}
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        # the process died or stopped answering mid-tick: refused, reset, the 60 s timeout, a cut-off JSON body, or a
        # body shorter than its Content-Length (IncompleteRead is an HTTPException, not an OSError)
        log(f"dashboard {path} failed: {exc}")
        return {}


def probe(timeout: float = 60) -> str:
    """``ok`` | ``error`` (the process answers, with an HTTP error) | ``down`` (nothing listens, or nothing answered
    within ``timeout``). The two failures need different cures: a dead process is restarted by bootstrap, a live
    but failing one is left alone for a few ticks and then restarted by force."""
    try:
        with urllib.request.urlopen(DASHBOARD + "/api/overview", timeout=timeout) as res:
            parsed = json.loads(res.read().decode())
        if not overview_shaped(parsed):  # a listener on the port that is not this dashboard: it answers, wrongly
            log(f"dashboard answers /api/overview with a {type(parsed).__name__} that is not an overview")
            return "error"
        return "ok"
    except urllib.error.HTTPError as exc:
        log(f"dashboard answers /api/overview with {exc.code}")
        return "error"
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return "down"


def wait_for_dashboard() -> str:
    """Probe until the dashboard answers (``ok``/``error``) or STARTUP_WINDOW seconds have passed; the last status
    is returned. A serve that bootstrap just started restores its ledger and auto-resumes every run before it
    listens, a minute or more on a cold host, so one probe right after bootstrap reads ``down`` for a process
    that is coming up. Forcing a second restart then kills those auto-resumed handlers mid-start and doubles the
    CLI starts on the cold host; the ones that time out on initialize are acked by the runtime and lost.

    The window is wall-clock time, not a probe count: a process that holds the port but never answers (the
    wedged case the forced restart exists for) eats a whole probe timeout per probe, so each probe here gets
    STARTUP_POLL seconds instead of the usual 60 and the loop stops once the next poll would pass the deadline
    (the overshoot is at most one short probe)."""
    deadline = time.monotonic() + STARTUP_WINDOW
    while True:
        status = probe(timeout=STARTUP_POLL)
        if status != "down" or time.monotonic() + STARTUP_POLL >= deadline:
            return status
        time.sleep(STARTUP_POLL)


def bootstrap(script: str, force: bool) -> int:
    """Run bootstrap.sh and record what it said. Whether it declined ("already running"), relaunched, or failed
    outright (no adw, no GAME_REPO_URL, a uv/git/pip error) is the only trace the operator gets of a restart, and
    the forced-restart escalation rests on that line."""
    env = {**os.environ, "FORCE_RESTART": "1"} if force else os.environ.copy()
    try:
        proc = subprocess.run(["bash", script], check=False, env=env, capture_output=True, text=True, timeout=BOOTSTRAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        log(f"bootstrap{' --force' if force else ''} timed out after {BOOTSTRAP_TIMEOUT} s and was killed")
        return -1
    tail = " | ".join((proc.stdout + proc.stderr).strip().splitlines()[-3:])
    log(f"bootstrap{' --force' if force else ''} exit={proc.returncode}: {tail[:300]}")
    time.sleep(10)
    return proc.returncode


# ------------------------------------------------------------------ github
def gh(method: str, path: str, body: dict | None = None) -> dict | list | None:
    """One GitHub call. Any failure is logged and answered with ``None``, which pr_ready reads as "pr lookup failed"
    and merge_pr as not merged, so a reset, a DNS failure, the read timeout or a cut-off body on api.github.com (the
    longest network path of a tick, taken every hour while a milestone PR waits for CI) costs that call, not the
    tick's log, summary and state."""
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req = urllib.request.Request("https://api.github.com" + path, method=method,
                                     data=json.dumps(body).encode() if body else None,
                                     headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                raw = res.read().decode()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            log(f"github {method} {path} -> {exc.code} {error_body(exc)}")
            return None
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            # api.github.com is not loopback: reset, DNS, the read timeout, a cut-off or short body
            log(f"github {method} {path} failed: {exc}")
            return None
    cmd = ["gh", "api", "-X", method, path]
    if body:
        for k, v in body.items():
            cmd += ["-f", f"{k}={v}"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as exc:  # a hung CLI, or no gh binary at all
        log(f"gh api {method} {path} failed: {exc}")
        return None
    if proc.returncode != 0:
        log(f"gh api {method} {path} failed: {proc.stderr.strip()[:200]}")
        return None
    try:
        return json.loads(proc.stdout) if proc.stdout.strip() else None
    except ValueError as exc:
        log(f"gh api {method} {path} returned no JSON: {exc}")
        return None


def pr_number(pr_url: str) -> int | None:
    try:
        return int(pr_url.rstrip("/").rsplit("/", 1)[1])
    except (ValueError, IndexError):
        return None


def pr_ready(repo: str, number: int) -> tuple[bool, str]:
    pr = gh("GET", f"/repos/{repo}/pulls/{number}")
    if not isinstance(pr, dict):
        return False, "pr lookup failed"
    if pr.get("merged"):
        return True, "already merged"
    if pr.get("state") != "open":
        return False, f"state {pr.get('state')}"
    if pr.get("mergeable") is False:
        return False, "merge conflict"
    checks = gh("GET", f"/repos/{repo}/commits/{pr['head']['sha']}/check-runs")
    runs = checks.get("check_runs", []) if isinstance(checks, dict) else []
    if not runs:
        return False, "no check runs yet"
    pending = [c["name"] for c in runs if c["status"] != "completed"]
    failed = [c["name"] for c in runs if c["status"] == "completed" and c["conclusion"] not in ("success", "neutral", "skipped")]
    if pending:
        return False, f"checks pending: {pending}"
    if failed:
        return False, f"checks failed: {failed}"
    return True, "green"


def merge_pr(repo: str, number: int, dry_run: bool) -> bool:
    if dry_run:
        log(f"[dry-run] would merge {repo}#{number}")
        return True
    res = gh("PUT", f"/repos/{repo}/pulls/{number}/merge", {"merge_method": "merge"})
    ok = isinstance(res, dict) and bool(res.get("merged"))
    log(f"merge {repo}#{number}: {'ok' if ok else 'failed'}")
    return ok


# ------------------------------------------------------------------ runs
def adopt_run(instruction: str, rows: dict[str, dict], taken: set[str], since: str) -> str | None:
    """The run of a start whose answer was lost. ``Runtime.start_run`` posts the DIRECTIVE before it answers, so an
    empty answer to ``POST /api/runs`` (the process died, the read timed out) does not mean that no run exists.
    A tick records ``starting_at`` before the POST; the next tick looks in the overview for a run whose directive
    (the instruction's first SUMMARY_CHARS) opens the milestone instruction and that started at or after the
    marker, and adopts the earliest such run instead of putting a second organisation on the same milestone."""
    try:
        marker = datetime.fromisoformat(str(since))  # the marker is hand-editable: a number is a TypeError here
        marker = marker if marker.tzinfo else marker.replace(tzinfo=UTC)  # a bare date would never match an aware row
    except (TypeError, ValueError):
        return None
    found: list[tuple[datetime, str]] = []
    for run, row in rows.items():
        head = row.get("directive") or ""
        if run in taken or not head or not instruction.startswith(head):
            continue
        try:
            started = datetime.fromisoformat(str(row.get("started_at") or ""))
            if started >= marker:
                found.append((started, run))
        except (ValueError, TypeError):  # no or unparseable start time, or naive against aware
            continue
    return min(found)[1] if found else None


def refresh_base(game_dir: str, base: str) -> bool:
    """Bring the clone's view of the base up to date before a run branches off it. Milestone PRs are merged on
    GitHub (merge_pr) and nothing in the runtime fetches the base: Runtime.start_run records ``base_branch`` as
    given and _build_context runs ``git branch <work> <base>`` in the clone, so a bare ``main`` would stay at the
    clone-time commit and the next milestone would start without the previous one's code and conflict with it.
    A remote-tracking base (``origin/main``; the runtime resolves it and records the PR base as ``main``) is
    current after one fetch. A failed fetch defers the start: a late run beats one on a stale base."""
    if "/" not in base:
        log(f"base {base!r} is a local branch and is not refreshed from the remote: use origin/<branch>")
        return True
    remote, branch = base.split("/", 1)
    try:
        proc = subprocess.run(["git", "-C", game_dir, "fetch", "--quiet", remote, branch], check=False,
                              capture_output=True, text=True, timeout=FETCH_TIMEOUT,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})  # never block on a credential prompt
    except subprocess.TimeoutExpired:
        log(f"git fetch {remote} {branch} in {game_dir} timed out after {FETCH_TIMEOUT} s; the run waits for the next tick")
        return False
    if proc.returncode != 0:
        log(f"git fetch {remote} {branch} in {game_dir} failed ({proc.returncode}): {proc.stderr.strip()[-200:]}")
        return False
    return True


# ------------------------------------------------------------------ spend
def _git(args: list[str], cwd: str | Path | None = None, timeout: int = OPS_TIMEOUT) -> subprocess.CompletedProcess | None:
    """One git command for the ops branch; None on a timeout or a missing binary (logged, never raised)."""
    cmd = ["git", *(["-C", str(cwd)] if cwd else []), *args]
    try:
        return subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (subprocess.TimeoutExpired, OSError) as exc:
        log(f"{' '.join(cmd[:4])} ...: {exc}")
        return None


def ops_clone(game_dir: str, fallback_url: str | None = None) -> Path | None:
    """A checkout of OPS_BRANCH next to the game clone (``<TEST2_HOME>/ops``), created on first use and reset to the
    remote branch on every call so that two hosts that took turns (the VM was rebuilt) never diverge: the remote is
    the base, this host's files are laid over it by the caller. None whenever the remote could not be consulted
    (unreachable, refused, timed out): a branch that cannot be read is not a branch that does not exist, and the
    caller must not start the records over on that mistake."""
    remote = _git(["remote", "get-url", "origin"], game_dir) if Path(game_dir, ".git").exists() else None
    url = remote.stdout.strip() if remote is not None and remote.returncode == 0 else (fallback_url or "")
    if not url:  # a rebuilt host has no game clone before bootstrap runs: the --repo url stands in for it
        log(f"ops: {game_dir} has no origin remote and no --repo url; nothing is persisted or restored")
        return None
    ops = Path(game_dir).parent / "ops"
    if not (ops / ".git").is_dir():
        heads = _git(["ls-remote", "--heads", url, OPS_BRANCH])
        if heads is None or heads.returncode != 0:
            log(f"ops: cannot reach {scrub(url)} to look for {OPS_BRANCH}: {(heads.stderr if heads else '').strip()[:200]}")
            return None
        ops.parent.mkdir(parents=True, exist_ok=True)
        if heads.stdout.strip():  # the branch exists: a shallow clone keeps two weeks of records inside OPS_TIMEOUT
            cloned = _git(["clone", "--quiet", "--depth", "1", "--branch", OPS_BRANCH, "--single-branch", url, str(ops)])
            if cloned is None or cloned.returncode != 0:
                shutil.rmtree(ops, ignore_errors=True)  # a half clone must not pass the .git test next time
                log(f"ops: clone of {OPS_BRANCH} failed: {(cloned.stderr if cloned else 'timed out').strip()[:200]}")
                return None
            return ops
        # the remote answered and has no such branch: this is the first host of the test, start it empty
        if (res := _git(["init", "--quiet", str(ops)])) is None or res.returncode != 0:
            return None
        _git(["checkout", "--quiet", "--orphan", OPS_BRANCH], ops)
        _git(["remote", "add", "origin", url], ops)
        return ops
    fetched = _git(["fetch", "--quiet", "origin", OPS_BRANCH], ops)
    if fetched is None or fetched.returncode != 0:
        if fetched is not None and "couldn't find remote ref" in fetched.stderr:
            return ops  # the branch is not on the remote yet (first push still ahead): the local orphan is current
        log(f"ops: fetch of {OPS_BRANCH} failed: {(fetched.stderr if fetched else 'timed out').strip()[:200]}")
        return None
    _git(["reset", "--quiet", "--hard", f"origin/{OPS_BRANCH}"], ops)
    return ops


def restore_ops(game_dir: str, fallback_url: str | None = None) -> int | None:
    """Bring the watchdog's state directory back from OPS_BRANCH when it is empty (the host was rebuilt). Returns the
    number of files restored, 0 when the branch holds no records yet (the test's first host), and None when the
    records could not be read: the caller then skips the tick, because a fresh host that starts from an empty
    state dispatches the first milestone a second time on top of the run that is still working."""
    ops = ops_clone(game_dir, fallback_url)
    if ops is None:
        return None
    if not (ops / "watchdog").is_dir():
        log(f"ops: nothing to restore from {OPS_BRANCH}")
        return 0
    count = 0
    for src in (ops / "watchdog").rglob("*"):
        if src.is_file():
            dst = STATE_DIR / src.relative_to(ops / "watchdog")
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.name in APPEND_ONLY and dst.is_file():
                # The branch copy is this host's history prefix; the local tail (the ticks that ran while the records
                # were unreadable: their log lines and the questions they recorded) was never pushed and is kept.
                dst.write_text(append_tail(src.read_text(encoding="utf-8"), dst.read_text(encoding="utf-8")), encoding="utf-8")
            elif dst.name.startswith("summary-") and dst.is_file():
                # A day file is merged, not owned: the counters of the ticks that ran without their records
                # (records_unreadable_ticks, restarts) exist only in the local copy, since those ticks never pushed.
                # Everything else is the branch copy's, as for state.json, which must not fork.
                try:
                    branch_day, local_day = json.loads(src.read_text(encoding="utf-8")), json.loads(dst.read_text(encoding="utf-8"))
                except ValueError:
                    branch_day = local_day = None
                if isinstance(branch_day, dict) and isinstance(local_day, dict):
                    # Two disjoint tallies: the branch copy counted the previous host's ticks, the local copy counts
                    # this host's since it was rebuilt (from 0), so the day's total is their sum, not the larger one.
                    for counter in ("records_unreadable_ticks", "restarts"):
                        if isinstance(local_day.get(counter), int) and not isinstance(local_day.get(counter), bool):
                            branch_day[counter] = local_day[counter] + (branch_day[counter] if isinstance(branch_day.get(counter), int) else 0)
                    write_json(dst, branch_day)
                else:
                    shutil.copy2(src, dst)
            else:
                shutil.copy2(src, dst)  # state.json must not fork: the branch copy replaces it
            count += 1
    log(f"ops: restored {count} file(s) from {OPS_BRANCH}")
    return count


APPEND_ONLY = {"watchdog.log", "questions.jsonl"}


def append_tail(restored: str, local: str) -> str:
    """``restored`` followed by whatever of ``local`` it does not already end with."""
    if not local or restored.endswith(local) or restored.startswith(local):
        return restored  # nothing new: the local copy is a tail or a prefix of what the branch already holds
    if local.startswith(restored):
        return local
    return restored + ("" if restored.endswith("\n") or not restored else "\n") + local


def merge_evidence(branch: str, local: str) -> str:
    """``branch`` followed by the lines of ``local`` that do not already end it. The same host's extension appends
    only its new lines; a rebuilt host's file (started over under the same name) is appended once and then
    extended: the longest tail of the branch copy that opens the local file is what was already pushed."""
    pushed, mine = branch.splitlines(keepends=True), local.splitlines(keepends=True)
    for i in range(min(len(pushed), len(mine)), 0, -1):
        if pushed[-i:] == mine[:i]:
            return branch + "".join(mine[i:])
    return (branch if not branch or branch.endswith("\n") else branch + "\n") + local


def persist_ops(game_dir: str, evidence: dict[str, Path], fallback_url: str | None = None) -> bool:
    """Commit the state directory and the ``evidence`` (traces and the redacted log: records that live nowhere
    else; a value is a directory or a single file) to OPS_BRANCH and push. Evidence files are merged by appending
    this host's lines behind the branch copy (see the loop); the state directory is always copied, its files are
    rewritten whole and may shrink (a marker removed, a record repaired). Failures are logged; the tick still
    succeeds."""
    ops = ops_clone(game_dir, fallback_url)
    if ops is None:
        return False
    for name, source in {"watchdog": STATE_DIR, **evidence}.items():
        files = [source] if source.is_file() else [f for f in source.rglob("*") if f.is_file()] if source.is_dir() else []
        for src in files:
            if src.name == "watchdog.lock" or src.suffix == ".tmp":
                continue
            dst = ops / name / (src.name if source.is_file() else src.relative_to(source))
            dst.parent.mkdir(parents=True, exist_ok=True)
            if name != "watchdog" and dst.exists():
                # Evidence is append-only on one host and starts over on a rebuilt host under the same name (the
                # ADW log, a run's trace). src is this host's whole file, so only what follows its overlap with
                # the branch copy is new: appending all of it would repeat every line once per tick.
                dst.write_text(merge_evidence(dst.read_text(encoding="utf-8", errors="replace"),
                                              src.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
                continue
            shutil.copy2(src, dst)
    if (res := _git(["add", "-A", "--", "."], ops)) is None or res.returncode != 0:
        log(f"ops: git add failed: {(res.stderr if res else '').strip()[:200]}")
        return False
    committed = _git(["-c", "user.name=adw-watchdog", "-c", "user.email=adw-watchdog@users.noreply.github.com",
                      "commit", "--quiet", "-m", f"ops sync {now().isoformat(timespec='seconds')}"], ops)
    if committed is None:
        return False
    if committed.returncode != 0:
        # git commit exits non-zero for the no-op and for every real failure (a global commit.gpgsign without a
        # key, a global hook): only an empty index means nothing changed since the last push.
        staged = _git(["diff", "--cached", "--quiet"], ops)
        if staged is not None and staged.returncode == 0:
            return True  # nothing was staged: the branch already holds this tick's files
        log(f"ops: commit to {OPS_BRANCH} failed: {(committed.stderr or committed.stdout).strip()[:200]}")
        return False
    pushed = _git(["push", "--quiet", "origin", f"HEAD:refs/heads/{OPS_BRANCH}"], ops)
    if pushed is None or pushed.returncode != 0:
        log(f"ops: push to {OPS_BRANCH} failed: {(pushed.stderr if pushed else '').strip()[:200]}")
        return False
    return True


def game_config(game_dir: str) -> dict:
    """The game's ``.adw/config.yaml`` as a dict ({} when absent or unreadable)."""
    try:
        cfg = yaml.safe_load(Path(game_dir, ".adw", "config.yaml").read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def operator_path(game_dir: str, value: object) -> Path | None:
    """An operator path the way the runtime resolves it (Config._operator_path): ``~`` and env vars expanded, a
    relative path relative to the project root, None when unset."""
    if not value:
        return None
    path = Path(os.path.expandvars(str(value))).expanduser()
    return path if path.is_absolute() else (Path(game_dir) / path).resolve()


def evidence_paths(game_dir: str, adw_home: Path) -> dict[str, Path | None]:
    """Where the runtime of this game writes what the ops branch keeps: ``logging.trace_dir`` and ``logging.file``
    (operator settings without defaults) and the ledger directory (``messenger.file.dir`` or the runtime's default
    ``<ADW_HOME>/ledger/<project directory name>``)."""
    cfg = game_config(game_dir)
    logging_cfg = cfg.get("logging") if isinstance(cfg.get("logging"), dict) else {}
    file_cfg = (cfg.get("messenger") or {}).get("file") if isinstance(cfg.get("messenger"), dict) else {}
    return {
        "traces": operator_path(game_dir, logging_cfg.get("trace_dir")),
        "log": operator_path(game_dir, logging_cfg.get("file")),
        "ledger": operator_path(game_dir, (file_cfg or {}).get("dir")) or adw_home / "ledger" / Path(game_dir).name,
    }


def provider_of_models(models: dict) -> dict[str, str]:
    table: dict[str, str] = {}
    for m in models.get("models", []) if isinstance(models, dict) else []:
        if isinstance(m, dict) and "id" in m and "provider" in m:
            table[m["id"]] = m["provider"]
    return table


def api_spend(details: list[dict], model_provider: dict[str, str]) -> tuple[float, set[str]]:
    """API spend so far and the model ids the catalog does not map to a provider. Fail safe: only a row billed
    entirely to subscription providers is left out; a row with an unknown model, no model at all, or a mix is
    counted in full."""
    total = 0.0
    unknown: set[str] = set()
    for d in details:
        for row in d.get("usage_by_agent", []):
            models = row.get("models") or []
            unknown.update(m for m in models if m not in model_provider)
            providers = {model_provider.get(m, "?") for m in models}
            if not providers or providers - SUBSCRIPTION_PROVIDERS:
                total += float(row.get("usd", 0))
    return round(total, 4), unknown


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--milestones", required=True)
    ap.add_argument("--repo", required=True, help="OWNER/NAME of the game repository")
    ap.add_argument("--bootstrap", default=str(Path(__file__).with_name("bootstrap.sh")))
    ap.add_argument("--game-dir", default=str(Path(os.environ.get("TEST2_HOME", Path.home() / "adw-test2")) / "adw-autofactory"),
                    help="the game clone adw serve runs in (bootstrap.sh's GAME_DIR); its base is fetched before a run starts")
    ap.add_argument("--adw-home", default=os.environ.get("ADW_HOME", str(Path.home() / ".adw")),
                    help="ADW home: <home>/ledger/<project> tells a lost run from an unloaded one; traces and logs are persisted")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    plan = yaml.safe_load(Path(args.milestones).read_text(encoding="utf-8"))
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # One tick at a time: the down-recovery path (two bootstraps of up to BOOTSTRAP_TIMEOUT each) can outlast the
    # hourly cron interval, and two ticks would each snapshot state.json and overwrite the other's run ids (a second
    # run on the same milestone) while two bootstrap.sh fight over the pidfile. The lock is held until main returns.
    lock = (STATE_DIR / "watchdog.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("a previous tick is still running; skipping this one")
        return 1
    state_path = STATE_DIR / "state.json"
    records_unreadable = False
    pending = False  # the file holds only the counters of ticks that ran without their records, not the records
    if state_path.exists():
        try:
            peek = json.loads(state_path.read_text(encoding="utf-8"))
            pending = isinstance(peek, dict) and bool(peek.get("records_pending"))
        except ValueError:
            pending = False  # the unreadable-file branch below reports it
    restored: int | None = 0  # a positive count means the branch copy replaced the pending file this tick
    if (not state_path.exists() or pending) and not args.dry_run:
        # An empty state directory on a host that has a game clone means the host was rebuilt (the session VM is
        # reclaimed without notice): the record of which run belongs to which milestone lives in OPS_BRANCH.
        # bootstrap's own url comes first: before the first bootstrap there is no clone to read origin from, and
        # the anonymous https url cannot read a private repository (GIT_TERMINAL_PROMPT=0 makes that a failure).
        fallback = os.environ.get("GAME_REPO_URL") or f"https://github.com/{args.repo}"
        restored = restore_ops(args.game_dir, fallback)
        if restored is None:
            # The runtime still gets its probe and bootstrap (this host may have no serving process at all) and
            # the day's summary is still written; only what needs the records is held back: the milestone loop
            # (an empty state would dispatch M1 again on top of its running organisation), the state file (a
            # saved empty state would be taken for the truth by the next tick) and the records push.
            log(f"ops: the records in {OPS_BRANCH} could not be read; this tick keeps the runtime alive, "
                "dispatches nothing and keeps only its counters")
            records_unreadable = True
        elif restored == 0 and pending:
            pending = False  # the branch holds no records: the counters kept so far are the start of the test
    try:
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    except ValueError as exc:  # a half-written file must leave a record and wait for the operator, not a traceback;
        # resetting to an empty state would dispatch M1 again on top of its running organisation
        log(f"state.json is unreadable ({exc}); leaving it untouched for the operator and skipping this tick")
        return 1
    if not isinstance(state, dict) or not isinstance(state.get("milestones", {}), dict):
        log("state.json is not an object with a milestones object; leaving it to the operator and skipping this tick")
        return 1
    # A file the operator repaired by hand parses but may lack a key: fill the defaults (a missing file starts from
    # the same ones) rather than let every later tick die on a KeyError past the point where the summary is written.
    for key, default in (("started_at", None), ("milestones", {}), ("restarts", 0), ("api_errors", 0)):
        state.setdefault(key, default)
    for key in ("restarts", "api_errors"):  # counters used with +=: a value quoted by hand ("2") is a TypeError
        if not isinstance(state[key], int) or isinstance(state[key], bool):
            log(f"state.json {key}={state[key]!r} is not a number; counting from 0")
            state[key] = 0
    state.pop("records_pending", None)  # restored records replaced the pending file, or the test starts from it
    if pending and restored and isinstance(peek, dict):
        # The branch copy replaced the pending file: that file held what the ticks that ran without their records
        # counted since the branch copy was written (a rebuilt host counts from 0), so the two tallies are disjoint
        # and restarts add up (a restart during the stall belongs to this host's count and to the previous host's
        # together). api_errors is the current streak, not a tally, so the longer one stands. On a tick that could
        # not read the branch nothing was replaced and state *is* the pending file: adding would double it.
        for key in ("restarts", "api_errors"):
            if isinstance(peek.get(key), int) and not isinstance(peek.get(key), bool):
                state[key] = state[key] + peek[key] if key == "restarts" else max(state[key], peek[key])

    def save_state() -> None:
        if args.dry_run:
            return  # a rehearsal never changes what the next real tick will do
        if records_unreadable:
            # Only the per-host counters: the restart escalation (FORCE_RESTART_AFTER) must keep counting across
            # ticks that could not read the records, while the flag makes the next tick restore over this file
            # instead of taking it for the records.
            write_json(state_path, {"records_pending": True, "restarts": state["restarts"], "api_errors": state["api_errors"]})
            return
        write_json(state_path, state)

    def write_summary(summary: dict) -> None:
        """Merge into the day's file. A tick that gives up early carries only status/restarts/api_errors, and
        replacing the file would drop the runs, spend, pauses, errors and ledger_mirror an earlier tick recorded
        (the mirror and error state live nowhere else). ``ok_ts`` names the tick those rich fields came from."""
        path = STATE_DIR / f"summary-{'dryrun-' if args.dry_run else ''}{now():%Y%m%d}.json"
        kept: dict = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                kept = loaded if isinstance(loaded, dict) else {}
            except ValueError:
                kept = {}
        ok_ts = summary["ts"] if summary.get("status") == "ok" else kept.get("ok_ts")
        merged = {**kept, **summary, "ok_ts": ok_ts}
        if "records_unreadable" in summary:  # a per-tick boolean would be overwritten by the next healthy tick
            merged["records_unreadable_ticks"] = int(kept.get("records_unreadable_ticks") or 0) + int(bool(summary["records_unreadable"]))
        write_json(path, merged)

    adw_home = Path(args.adw_home).expanduser()
    paths = evidence_paths(args.game_dir, adw_home)
    ledger_dir = paths["ledger"]

    def persist() -> bool:
        if args.dry_run or records_unreadable:
            return False
        # The paths are the game's own settings (neither has a default), read from the checkout the runtime
        # started on and resolved as the runtime resolves them. logging.file is the redacted stream
        # (RedactingFormatter); serve.out next to it is the raw stdout/stderr of the serving process, where a
        # provider error can quote a URL that carries a key, and it stays on the host.
        evidence: dict[str, Path] = {}
        for name, path, what in (("traces", paths["traces"], "logging.trace_dir"), ("logs", paths["log"], "logging.file")):
            if path is None:
                log(f"ops: .adw/config.yaml sets no {what}; the {name} are not persisted")
            elif not path.exists():
                log(f"ops: {what} {path} does not exist yet; the {name} are not persisted this tick")
            else:
                evidence[name] = path
        return persist_ops(args.game_dir, evidence, os.environ.get("GAME_REPO_URL") or f"https://github.com/{args.repo}")

    status = probe()
    if status == "down":
        # "down" covers a closed port and a 60 s timeout alike (TimeoutError is an OSError), so the process may be
        # alive and wedged: when the plain bootstrap declines ("already running") the dashboard is still down and
        # the same tick stops that process and starts a new one. Only a restart that brought it back is counted.
        log("dashboard unreachable: running bootstrap")
        if not args.dry_run:
            bootstrap(args.bootstrap, force=False)
            status = wait_for_dashboard()
            if status != "ok":
                log(f"bootstrap did not bring the dashboard back within {STARTUP_WINDOW} s: forcing a restart")
                bootstrap(args.bootstrap, force=True)
                status = wait_for_dashboard()
            if status == "ok":
                state["restarts"] += 1
    elif status == "error":
        state["api_errors"] = state.get("api_errors", 0) + 1
        if state["api_errors"] >= FORCE_RESTART_AFTER and not args.dry_run:
            log(f"dashboard failed {state['api_errors']} ticks in a row: forcing a restart")
            bootstrap(args.bootstrap, force=True)
            state["api_errors"] = 0
            status = wait_for_dashboard()
            if status == "ok":
                state["restarts"] += 1
    if status != "ok":
        log(f"dashboard {status}; giving up this tick")
        write_summary({"ts": now().isoformat(), "status": status, "restarts": state["restarts"],
                       "api_errors": state.get("api_errors", 0), "milestones": state["milestones"]})
        save_state()
        if not args.dry_run:
            write_summary({"records_pushed": persist()})
        return 1

    overview = api("/api/overview")
    if not overview_shaped(overview):
        # The probe passed and this call did not: the process died in between, or answered 4xx/5xx once. A successful
        # overview always carries runs and health, so {} is a failure, never an idle dashboard. Giving up costs
        # nothing (no rows means no approval, merge or dispatch) and keeps the day's observations: the healthy
        # summary built from an empty view would replace the day's runs, spend, pauses, errors and ledger_mirror
        # with zeros under a fresh ok_ts. It counts as a failing tick, so three in a row still force a restart.
        state["api_errors"] = state.get("api_errors", 0) + 1
        log("dashboard /api/overview gave no overview after a passing probe; giving up this tick")
        # The probe answered ok, so the error branch above never ran: escalate the streak here too, or a listener
        # that holds the port while answering 200 with nothing usable is never restarted.
        if state["api_errors"] >= FORCE_RESTART_AFTER and not args.dry_run:
            log(f"the dashboard gave no overview {state['api_errors']} ticks in a row: forcing a restart")
            bootstrap(args.bootstrap, force=True)
            state["api_errors"] = 0
            if wait_for_dashboard() == "ok":
                state["restarts"] += 1
        write_summary({"ts": now().isoformat(), "status": "error", "restarts": state["restarts"],
                       "api_errors": state["api_errors"], "milestones": state["milestones"]})
        save_state()
        if not args.dry_run:
            write_summary({"records_pushed": persist()})
        return 1
    state["api_errors"] = 0
    rows = {r["run"]: r for r in overview.get("runs", [])}
    health = overview.get("health", {})
    models = api("/api/models")
    model_provider = provider_of_models(models)
    details = {run: api(f"/api/runs/{run}") for run in rows}
    missing = sorted(run for run, d in details.items() if not d)  # a lost detail hides that run's whole spend
    spend, unmapped = api_spend(list(details.values()), model_provider)
    cap = float(plan.get("api_spend_cap_usd", 500))
    if unmapped:
        log(f"models without a catalog provider, counted towards the cap: {sorted(unmapped)}")
    if missing:
        log(f"no detail for {missing}: api spend {spend} is incomplete, budget questions wait for the next tick")

    # questions
    logged_questions: set[tuple[str, str]] = set()
    if (STATE_DIR / "questions.jsonl").exists():
        for line in (STATE_DIR / "questions.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                logged_questions.add((str(rec.get("run")), str((rec.get("question") or {}).get("id"))))
            except (ValueError, AttributeError):
                continue
    for run, row in rows.items():
        q = row.get("open_question")
        if not q:
            continue
        if q.get("kind") == "budget":
            if missing:  # an under-counted spend must not pass the cap; the next tick reads the details again
                log(f"{run}: budget question left open: the spend of {missing} is unknown this tick")
            elif spend + plan["budget_increase_usd"] <= cap:
                log(f"{run}: budget question -> +{plan['budget_increase_usd']} USD (api spend {spend})")
                if not args.dry_run:
                    api(f"/api/runs/{run}/answer", {"text": "예산을 증액합니다. 계속 진행하세요.", "budget_usd": plan["budget_increase_usd"]})
            else:
                log(f"{run}: budget question left open: api spend cap {cap} would be exceeded (spend {spend})")
        else:
            if not args.dry_run and (run, str(q.get("id"))) not in logged_questions:
                # once per question: an open question is seen by every hourly tick until the operator answers it
                with (STATE_DIR / "questions.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": now().isoformat(), "run": run, "question": scrub_deep(q)}, ensure_ascii=False) + "\n")
            log(f"{run}: clarification question waits for the operator")

    # milestones
    ms = plan["milestones"]
    started = None
    if state["started_at"]:
        try:  # a value the operator wrote by hand: a bare date ("2026-10-17" is ISO too) is naive, a typo unparseable
            started = datetime.fromisoformat(str(state["started_at"]))
            started = started if started.tzinfo else started.replace(tzinfo=UTC)
        except (TypeError, ValueError) as exc:
            log(f"state.json started_at={state['started_at']!r} is unusable ({exc}); the day window is not enforced")
    within = started is None or now() < started + timedelta(days=args.days)
    taken = {r["run"] for r in state["milestones"].values() if isinstance(r, dict) and r.get("run")}
    if records_unreadable:
        ms = []  # nothing is dispatched or written off until the records are back
    for i, m in enumerate(ms):
        recordless = m["id"] not in state["milestones"]  # never recorded here, not a record the operator cleared
        rec = state["milestones"].setdefault(m["id"], {})
        if not isinstance(rec, dict):  # a hand-edited record (null, a string): the operator must finish the repair
            log(f"{m['id']}: state.json holds a {type(rec).__name__} here, not a record; operator needed")
            break
        rec.setdefault("run", None)  # a record cleared by hand ("run": null) to re-dispatch the milestone
        rec.setdefault("merged", False)
        if rec["run"] is None:
            if i > 0 and not state["milestones"].get(ms[i - 1]["id"], {}).get("merged"):
                break  # the previous milestone is not done
            if not within:
                log(f"{m['id']}: test window over, not started")
                break
            if rec.get("starting_at"):  # an earlier tick asked for this run and never heard back
                adopted = adopt_run(m["instruction"], rows, taken, rec["starting_at"])
                if adopted:
                    log(f"{m['id']}: adopting run {adopted}, started at {rec['starting_at']} without an answer")
                    rec["run"] = adopted
                    taken.add(adopted)
            if recordless and rec["run"] is None and not rec.get("starting_at"):
                # No record of this milestone at all, yet the runtime may already be working on it or be done: the
                # records never reached the branch (every push refused) or died with a host. A run whose directive
                # opens this instruction is adopted rather than doubled; a cancelled one is not (the operator
                # cancels a run precisely to dispatch the milestone again) and neither is any run when the record
                # exists with "run": null (the operator cleared it to re-dispatch, PLAN.md); a finished one is, so
                # the chain picks up its PR instead of repeating work that is already written.
                live = {r: row for r, row in rows.items() if row.get("state") != "cancelled"}
                adopted = adopt_run(m["instruction"], live, taken, EPOCH)
                if adopted:
                    log(f"{m['id']}: adopting run {adopted}, already working on this milestone without a record of it")
                    rec["run"] = adopted
                    taken.add(adopted)
                    if state["started_at"] is None:
                        state["started_at"] = str(live[adopted].get("started_at") or now().isoformat())
            if rec["run"] is None:
                if (double := adopt_run(m["instruction"], {r: w for r, w in rows.items()
                                                           if w.get("state") not in ("cancelled", "finished")}, taken, EPOCH)):
                    # a cleared record (PLAN.md) does not cancel the run it named: the operator must, and is told
                    log(f"{m['id']}: run {double} is still working on this milestone and is not in any record; "
                        "starting a second one (cancel it from the dashboard if that is not intended)")
                log(f"{m['id']}: starting run")
                if args.dry_run:
                    break
                base = str(plan.get("base_branch", "origin/main"))
                if not refresh_base(args.game_dir, base):
                    log(f"{m['id']}: base {base} could not be refreshed; the run waits for the next tick")
                    break
                rec["starting_at"] = now().isoformat(timespec="seconds")
                save_state()  # the marker must outlive a tick that dies on the POST
                res = api("/api/runs", {"base_branch": base, "instruction": m["instruction"]})
                if not res.get("run"):
                    log(f"{m['id']}: no run id came back; the next tick adopts the run if its DIRECTIVE was posted, else starts it")
                    break
                rec["run"] = res["run"]
                rec.pop("starting_at", None)  # answered: the marker means only a start whose answer was lost
                taken.add(rec["run"])
                if state["started_at"] is None:
                    state["started_at"] = now().isoformat()
                break
            if state["started_at"] is None:
                state["started_at"] = rec["starting_at"]
            rec.pop("starting_at", None)  # the adopted run is recorded: it must not be adopted a second time
        if rec["merged"]:
            continue  # already on main: the record holds its PR, nothing in the overview is needed
        row = rows.get(rec["run"]) or {}
        mirror_error = (health.get("ledger_mirror") or {}).get("last_error")
        lost = not row and ledger_dir.is_dir() and not mirror_error
        if lost and not (ledger_dir / f"{rec['run']}.jsonl").exists():
            # The runtime has never heard of the recorded run and the ledger (restored from the mirror on start) has
            # no file for it: the host was rebuilt before the mirror's first sync carried the run out. Nothing can
            # resume it; the record is cleared so the next tick dispatches the milestone again, and the loss stays
            # on file for the report. Not while the mirror reports an error (the restore may have failed and the
            # file may still come back) and not before the runtime has a ledger directory at all. A merged
            # milestone never gets here: its work is on main and a new run would only duplicate it.
            log(f"{m['id']}: run {rec['run']} is unknown to the runtime and absent from {ledger_dir}: lost; "
                "the next tick dispatches the milestone again")
            state.setdefault("lost_runs", []).append({"milestone": m["id"], "run": rec["run"], "at": now().isoformat()})
            rec["run"] = None
            rec.pop("pr", None)
            break
        if row.get("state") != "finished":
            break  # still working (or waiting): nothing to do for later milestones
        detail = details.get(rec["run"]) or {}
        report = detail.get("final_report") or {}
        if report.get("delivery_error"):
            log(f"{m['id']}: delivery error, operator needed: {report['delivery_error']}")
            break
        number = pr_number(report.get("pr_url") or row.get("pr_url") or "")
        if number is None:
            log(f"{m['id']}: finished without a PR url; operator needed")
            break
        ready, why = pr_ready(args.repo, number)
        if not ready:
            log(f"{m['id']}: PR #{number} not mergeable yet: {why}")
            break
        if why == "already merged" or merge_pr(args.repo, number, args.dry_run):
            if args.dry_run:
                log(f"{m['id']}: [dry-run] would record PR #{number} as merged and start the next milestone")
                break  # nothing happened: the real tick decides
            rec["merged"] = True
            rec["pr"] = number
            continue  # the next milestone starts in this tick
        break

    summary = {
        "ts": now().isoformat(), "status": "ok", "api_spend_usd": spend, "cap_usd": cap, "unmapped_models": sorted(unmapped),
        "spend_incomplete_runs": missing, "records_unreadable": records_unreadable,
        # api_errors is written by the give-up summary too; the healthy tick must overwrite it in the merged day file,
        # or the file keeps the pre-reset streak next to "status": "ok" while state.json says 0
        "restarts": state["restarts"], "api_errors": state.get("api_errors", 0),
        # The runtime's free text (its error strings are the plain str() of what a provider raised, a question is
        # authored by an agent) goes through scrub: the day file is pushed to the game repository with the state dir.
        "runs": {r: scrub_deep({k: row.get(k) for k in ("state", "cost_usd", "messages", "pr_url", "open_question")})
                 for r, row in rows.items()},
        "pauses": scrub_deep(health.get("pauses")), "errors": [scrub(str(e)) for e in health.get("errors", [])[-10:]],
        "ledger_mirror": scrub_deep(health.get("ledger_mirror")),
        "milestones": state["milestones"],
    }
    write_summary(summary)
    save_state()
    log(f"tick done: runs={len(rows)} spend={spend} pauses={len(health.get('pauses') or [])} errors={len(health.get('errors') or [])}")
    if not args.dry_run:
        # A branch that never receives a push looks like "nothing to restore" to a rebuilt host: the day file says
        # so before that happens (the local copy carries it; the next successful push carries it out).
        write_summary({"records_pushed": persist()})
    return 0


if __name__ == "__main__":
    sys.exit(main())

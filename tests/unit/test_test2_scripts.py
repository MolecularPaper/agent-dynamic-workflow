"""The second test's operations scripts (scripts/test2): the collector reads what the runtime actually writes,
and a watchdog rehearsal (--dry-run) changes nothing the next real tick depends on."""

from __future__ import annotations

import csv
import http.client
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import urllib.error
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from adw.domain.envelope import Envelope, MsgType, Usage

ROOT = Path(__file__).resolve().parents[2]
WORKER = "wkr:develop/core/alice"


def load(name: str, *, real_ops: bool = False):
    """Load a script as a module. The watchdog's ops-branch functions reach a git remote (the --repo url when the
    game clone is missing), which a unit test must never do: they are stubbed unless the test asks for the real ones."""
    spec = importlib.util.spec_from_file_location(f"test2_{name}", ROOT / "scripts" / "test2" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if name == "watchdog" and not real_ops:
        module.restore_ops = lambda *a, **k: 0  # a fresh test start: no records to bring back
        module.persist_ops = lambda *a, **k: True
    return module


def fake_clock(monkeypatch, wd) -> dict[str, float]:
    """A monotonic clock the watchdog's sleeps advance: the dashboard startup window is wall-clock time, so a test
    that stubs ``time.sleep`` must also move the clock or ``wait_for_dashboard`` spins until real seconds pass."""
    clock = {"t": 0.0}
    monkeypatch.setattr(wd.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(wd.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    return clock


class ShortBody:
    """A response whose body ends before its Content-Length: the serve process died mid-write and the socket saw a
    clean FIN, so urllib raises IncompleteRead (an HTTPException, not an OSError) from read()."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        raise http.client.IncompleteRead(b"x", 190)


def record(seq: int, env: Envelope) -> str:
    return json.dumps({"v": 1, "k": "msg", "seq": seq, "ts": "t", "env": env.model_dump(mode="json")})


def test_collect_matches_submission_claims_with_the_agents_recorded_writes_and_counts_feedback(tmp_path, monkeypatch):
    collect = load("collect")
    run = "r20261017-120000"
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    envs = [
        Envelope(run=run, type=MsgType.DIRECTIVE, sender="user", to="director", summary="d",
                 payload={"instruction": "x", "base_branch": "main"}),
        Envelope(run=run, type=MsgType.SUBMISSION, sender=WORKER, to="ldr:develop/core", summary="done",
                 work_item="W1/develop/core/K1", payload={"files_changed": ["./a.py", "b.py"], "tests_run": "pytest -q"},
                 usage=Usage(input_tokens=10, output_tokens=5, usd=0.01, model="team-model")),
        Envelope(run=run, type=MsgType.REVIEW, sender="ldr:develop/core", to=WORKER, summary="fix",
                 work_item="W1/develop/core/K1", payload={"verdict": "FEEDBACK"}),
        Envelope(run=run, type=MsgType.REVIEW, sender="ldr:develop/core", to=WORKER, summary="ok",
                 work_item="W1/develop/core/K1", payload={"verdict": "APPROVE"},
                 usage=Usage(input_tokens=1, output_tokens=1, usd=0.0002, model="team-model")),  # a Flash/mini-class turn
        Envelope(run=run, type=MsgType.STATUS, sender="runtime", to="user", summary="limit",
                 payload={"kind": "usage_limit", "provider": "fake", "resumes_at": "2026-10-17T13:00:00+00:00"}),
    ]
    (ledger / f"{run}.jsonl").write_text("\n".join(record(i + 1, e) for i, e in enumerate(envs)) + "\n", encoding="utf-8")
    traces = tmp_path / "traces" / run
    traces.mkdir(parents=True)
    # the shapes agents/trace.py and agents/factory.py write: audit records carry run/agent/tool/target only
    (traces / "wkr_develop_core_alice.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"k": "turn_start", "ts": "t", "run": run, "agent": WORKER, "model": "team-model", "provider": "gpt"},
        {"k": "audit", "ts": "t", "run": run, "agent": WORKER, "tool": "write_file", "target": "a.py"},
        {"k": "audit", "ts": "t", "run": run, "agent": WORKER, "tool": "edit_file", "target": "./a.py"},  # the same file, spelled as the agent did
        {"k": "audit", "ts": "t", "run": run, "agent": WORKER, "tool": "run_command", "target": "pytest -q"},
        {"k": "tool_result", "ts": "t", "run": run, "agent": WORKER, "name": "run_command",
         "arguments": {"command": "pytest -q"}, "result": "1 passed", "is_error": False},
    ]) + "\n", encoding="utf-8")
    out = tmp_path / "report"
    watchdog = tmp_path / "watchdog"
    watchdog.mkdir()
    (watchdog / "summary-20261017.json").write_text("{}", encoding="utf-8")
    (watchdog / "summary-dryrun-20261017.json").write_text("{}", encoding="utf-8")  # a rehearsal, not an operating day
    monkeypatch.setattr(sys, "argv", ["collect.py", "--ledger", str(ledger), "--traces", str(tmp_path / "traces"),
                                      "--repo", str(tmp_path / "no-repo"), "--watchdog", str(watchdog), "--out", str(out)])
    assert collect.main() == 0
    with (out / "submissions.csv").open(encoding="utf-8") as f:
        sub = list(csv.DictReader(f))[0]
    assert (sub["claimed_files"], sub["written_files"], sub["claimed_not_written"]) == ("2", "1", "1")  # ./a.py == a.py; b.py was never written
    with (out / "work_items.csv").open(encoding="utf-8") as f:
        item = list(csv.DictReader(f))[0]
    assert (item["reviews"], item["feedback"], item["last_verdict"]) == ("2", "1", "APPROVE")
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["by_provider"] == {"gpt": {"turns": 2, "usd": 0.0102}}  # the 0.0002 USD turn is not rounded away
    assert summary["pauses"] == 1 and summary["commands"] == 1 and summary["submissions_claiming_unwritten_files"] == 1
    assert summary["watchdog_days"] == 1


def test_watchdog_dry_run_changes_nothing_and_a_real_tick_merges_and_starts_the_next_milestone(tmp_path, monkeypatch):
    wd = load("watchdog")
    monkeypatch.setattr(wd, "now", lambda: datetime(2026, 10, 20, 12, tzinfo=UTC))  # a clock inside the 14-day window of the fixture's started_at (2026-10-17): the wall clock must not decide the test
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"base_branch": "origin/main", "budget_increase_usd": 30, "api_spend_cap_usd": 500,
                                    "milestones": [{"id": "M1", "instruction": "one"}, {"id": "M2", "instruction": "two"}]}))
    before = {"started_at": "2026-10-17T00:00:00+00:00", "milestones": {"M1": {"run": "r1", "merged": False}}, "restarts": 0}
    (state_dir / "state.json").write_text(json.dumps(before), encoding="utf-8")
    calls: list[tuple] = []
    pr = "https://github.com/o/g/pull/7"
    game = str(tmp_path / "game")
    fetch = ("git", ["git", "-C", game, "fetch", "--quiet", "origin", "main"])

    def fake_run(cmd, **kw):
        calls.append(("git", cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_api(path: str, body: dict | None = None) -> dict:
        calls.append((path, body))
        if path == "/api/overview":
            return {"runs": [{"run": "r1", "state": "finished", "pr_url": pr, "cost_usd": 1.0},
                             {"run": "r0", "state": "waiting_question", "open_question": {"kind": "clarification", "id": "q1"}}],
                    "health": {"pauses": [], "errors": []}}
        if path == "/api/models":
            return {"models": [{"id": "m", "provider": "openai"}]}
        if path == "/api/runs/r1":
            return {"final_report": {"pr_url": pr, "delivery_error": None}, "usage_by_agent": [{"agent": "a", "usd": 2.5, "models": ["m"]}]}
        if path == "/api/runs/r0":
            return {"usage_by_agent": []}
        if path == "/api/runs":
            return {"run": "r2"}
        raise AssertionError(path)

    merged: list[tuple[str, str]] = []
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", fake_api)
    monkeypatch.setattr(wd, "pr_ready", lambda repo, number: (True, "green"))
    monkeypatch.setattr(wd, "gh", lambda method, path, body=None: merged.append((method, path)) or {"merged": True})
    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    argv = ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--game-dir", game]

    monkeypatch.setattr(sys, "argv", argv + ["--dry-run"])
    assert wd.main() == 0
    assert json.loads((state_dir / "state.json").read_text(encoding="utf-8")) == before  # a rehearsal persists nothing
    assert merged == [] and not any(path == "/api/runs" for path, _ in calls) and fetch not in calls  # no fetch either
    assert list(state_dir.glob("summary-dryrun-*.json")) and not list(state_dir.glob("summary-2*.json"))
    assert not (state_dir / "questions.jsonl").exists()  # the operator's question log is not duplicated by rehearsals

    monkeypatch.setattr(sys, "argv", argv)
    assert wd.main() == 0
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["milestones"]["M1"] == {"run": "r1", "merged": True, "pr": 7} and state["milestones"]["M2"]["run"] == "r2"
    assert merged == [("PUT", "/repos/o/g/pulls/7/merge")]
    start = ("/api/runs", {"base_branch": "origin/main", "instruction": "two"})
    assert start in calls and calls.index(fetch) < calls.index(start)  # M1 merged on GitHub: the clone sees it before M2 branches off
    summary = json.loads(next(state_dir.glob("summary-2*.json")).read_text(encoding="utf-8"))
    assert summary["api_spend_usd"] == 2.5 and summary["milestones"]["M1"]["merged"] is True
    questions = (state_dir / "questions.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(questions) == 1 and json.loads(questions[0])["run"] == "r0"


def test_watchdog_api_errors_are_logged_not_raised_and_the_probe_tells_a_dead_process_from_a_failing_one(tmp_path, monkeypatch):
    wd = load("watchdog")
    monkeypatch.setattr(wd, "STATE_DIR", tmp_path / "wd")

    def conflict(*args, **kwargs):
        raise urllib.error.HTTPError("http://x/api/runs/r1/answer", 409, "Conflict", None, io.BytesIO(b'{"error": "no open question"}'))

    monkeypatch.setattr(wd.urllib.request, "urlopen", conflict)
    assert wd.api("/api/runs/r1/answer", {"text": "ok"}) == {}  # the tick goes on with the other runs
    assert "409" in (tmp_path / "wd" / "watchdog.log").read_text(encoding="utf-8")
    assert wd.probe() == "error"  # the process answers: not something bootstrap's pid check would restart

    def refused(*args, **kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(wd.urllib.request, "urlopen", refused)
    assert wd.probe() == "down"
    assert wd.api("/api/overview") == {}  # the process died mid-tick: the tick still ends with a summary
    assert "/api/overview failed: <urlopen error connection refused>" in (tmp_path / "wd" / "watchdog.log").read_text(encoding="utf-8")

    class CutOff:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"run": "r1'

    monkeypatch.setattr(wd.urllib.request, "urlopen", lambda *a, **kw: CutOff())
    assert wd.api("/api/runs", {"instruction": "x"}) == {}
    monkeypatch.setattr(wd.urllib.request, "urlopen", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("timed out")))
    assert wd.api("/api/overview") == {} and wd.probe() == "down"
    monkeypatch.setattr(wd.urllib.request, "urlopen", lambda *a, **kw: ShortBody())
    assert wd.api("/api/overview") == {} and wd.probe() == "down"  # the body stopped short of its Content-Length

    class NotThisDashboard:  # something else holds the port and answers 200 with a JSON array
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'[{"not": "an overview"}]'

    monkeypatch.setattr(wd.urllib.request, "urlopen", lambda *a, **kw: NotThisDashboard())
    assert wd.api("/api/overview") == {} and wd.probe() == "error"  # a failure to log and escalate, not a view to .get()
    assert "answered a list, not an object" in (tmp_path / "wd" / "watchdog.log").read_text(encoding="utf-8")

    class OtherService(NotThisDashboard):  # a JSON object, but not an overview: the probe must not call it ok
        def read(self):
            return b'{"status": "ok"}'

    monkeypatch.setattr(wd.urllib.request, "urlopen", lambda *a, **kw: OtherService())
    assert wd.probe() == "error" and wd.api("/api/overview") == {"status": "ok"}  # api() hands it back; the caller checks the shape
    assert not wd.overview_shaped({"status": "ok"}) and not wd.overview_shaped({"runs": [], "health": "down"})
    assert wd.overview_shaped({"runs": [], "health": {}}) and wd.overview_shaped({"runs": [{"run": "r1"}]})
    assert "IncompleteRead(1 bytes read, 190 more expected)" in (tmp_path / "wd" / "watchdog.log").read_text(encoding="utf-8")


def test_watchdog_forces_a_restart_after_repeated_api_errors_and_still_writes_a_summary(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "adw-home"))  # no ledger directory: the lost-run rule stays inactive
    wd = load("watchdog")
    monkeypatch.setattr(wd, "persist_ops", lambda *a, **k: True)  # the ops push is git traffic this test does not record
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500, "milestones": [{"id": "M1", "instruction": "one"}]}))
    (state_dir / "state.json").write_text(json.dumps({"started_at": None, "milestones": {}, "restarts": 0, "api_errors": 2}))
    runs: list[dict] = []
    monkeypatch.setattr(wd, "probe", lambda **kw: "error")
    def fake_run(cmd, **kw):
        runs.append({"cmd": cmd, "force": kw["env"].get("FORCE_RESTART")})
        return subprocess.CompletedProcess(cmd, 0, "stopping adw serve (pid 7) for a forced restart\nadw serve started (pid 9)", "")

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    fake_clock(monkeypatch, wd)
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--bootstrap", "bootstrap.sh"])
    assert wd.main() == 1
    assert runs == [{"cmd": ["bash", "bootstrap.sh"], "force": "1"}]  # the third failing tick restarts by force
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert "bootstrap --force exit=0: stopping adw serve (pid 7) for a forced restart | adw serve started (pid 9)" in log
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["restarts"] == 0 and state["api_errors"] == 0  # the restart did not bring it back: not counted
    summary = json.loads(next(state_dir.glob("summary-2*.json")).read_text(encoding="utf-8"))
    assert summary["status"] == "error"  # the day is never silent, even when the tick gives up


def test_watchdog_escalates_a_down_dashboard_to_a_forced_restart_in_the_same_tick(tmp_path, monkeypatch):
    wd = load("watchdog")
    monkeypatch.setattr(wd, "restore_ops", lambda *a, **k: 0)  # a fresh test start: git traffic this test stubs
    monkeypatch.setattr(wd, "persist_ops", lambda *a, **k: True)
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500, "milestones": [{"id": "M1", "instruction": "one"}]}))
    runs: list[str | None] = []
    monkeypatch.setattr(wd, "STARTUP_WINDOW", 2 * wd.STARTUP_POLL)  # two probes per bootstrap keep the sequences short
    probes = iter(["down"])  # the rehearsal probes once and bootstraps nothing
    monkeypatch.setattr(wd, "probe", lambda **kw: next(probes))
    def fake_run(cmd, **kw):
        if cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 0, "", "")  # the base fetch before M1 starts
        runs.append(kw["env"].get("FORCE_RESTART"))
        return subprocess.CompletedProcess(cmd, 0, "adw serve already running (pid 7)" if len(runs) == 1 else "adw serve started (pid 9)", "")

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    fake_clock(monkeypatch, wd)
    monkeypatch.setattr(wd, "api", lambda path, body=None: {"runs": [], "health": {"pauses": [], "errors": []}} if path == "/api/overview" else {})
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--bootstrap", "b.sh", "--dry-run"])
    assert wd.main() == 1 and runs == []  # a rehearsal neither restarts nor records
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--bootstrap", "b.sh"])
    probes = iter(["down", "down", "down", "ok", "ok"])  # down; still down for the whole window after the plain bootstrap; back after the forced one
    assert wd.main() == 0
    assert runs == [None, "1"]  # plain bootstrap declined (a live pid), then the forced restart
    assert json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["restarts"] == 1
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert "bootstrap exit=0: adw serve already running (pid 7)" in log and "bootstrap --force exit=0: adw serve started (pid 9)" in log
    assert f"did not bring the dashboard back within {2 * wd.STARTUP_POLL} s" in log


def test_watchdog_waits_for_a_restarted_dashboard_instead_of_forcing_a_second_restart(tmp_path, monkeypatch):
    """After bootstrap the new serve restores its ledger and auto-resumes its runs before it listens: a minute
    or more on a cold host. One probe read 'down' for that process and forced a second restart, which killed the
    auto-resumed handlers mid-start; the CLI starts that then timed out on initialize were acked and lost."""
    wd = load("watchdog")
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500, "milestones": [{"id": "M1", "instruction": "one"}]}))
    runs: list[str | None] = []
    slept: list[float] = []
    clock = fake_clock(monkeypatch, wd)
    probes = iter(["down", "down", "down", "ok", "ok"])  # down; coming up for two polls after the plain bootstrap; then listening
    timeouts: list[float] = []
    def fake_probe(timeout=60):
        timeouts.append(timeout)
        return next(probes)

    monkeypatch.setattr(wd, "probe", fake_probe)
    def fake_run(cmd, **kw):
        if cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        runs.append(kw["env"].get("FORCE_RESTART"))
        return subprocess.CompletedProcess(cmd, 0, "adw serve started (pid 9)", "")

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    real_sleep = wd.time.sleep
    monkeypatch.setattr(wd.time, "sleep", lambda s: (slept.append(s), real_sleep(s)))
    monkeypatch.setattr(wd, "api", lambda path, body=None: {"runs": [], "health": {"pauses": [], "errors": []}} if path == "/api/overview" else {})
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--bootstrap", "b.sh"])
    assert wd.main() == 0
    assert runs == [None]  # the plain bootstrap was enough: no forced restart
    assert slept.count(wd.STARTUP_POLL) == 2  # two polls while the process came up (bootstrap's own 10 s wait aside)
    assert timeouts == [60, wd.STARTUP_POLL, wd.STARTUP_POLL, wd.STARTUP_POLL]  # the tick's probe, then short ones while waiting
    assert json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["restarts"] == 1  # and the restart is counted
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert "forcing a restart" not in log
    # the window is wall-clock time: a process that holds the port but never answers burns a probe timeout per
    # probe, and the wait must still end at the window (plus at most one short probe), not after 36 probes
    monkeypatch.setattr(wd, "STARTUP_WINDOW", 180)
    probed: list[float] = []
    def wedged_probe(timeout=60):
        probed.append(timeout)
        clock["t"] += timeout  # the connection is accepted but nothing answers: urlopen waits the whole timeout
        return "down"

    monkeypatch.setattr(wd, "probe", wedged_probe)
    runs.clear()
    start = clock["t"]
    assert wd.main() == 1 and runs == [None, "1"]  # plain bootstrap, then the forced restart, then a give-up
    waited = clock["t"] - start - 2 * 10 - 60  # minus bootstrap's two 10 s waits and the tick's own 60 s probe
    assert waited <= 2 * (wd.STARTUP_WINDOW + wd.STARTUP_POLL)  # two windows, each overshooting by at most one short probe
    assert len(probed) < 2 * (wd.STARTUP_WINDOW // wd.STARTUP_POLL)  # fewer probes than the count a probe-counting loop would make
    assert "did not bring the dashboard back within 180 s" in (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["restarts"] == 1  # a restart that did not come back is not counted


def test_watchdog_adopts_the_run_of_a_start_whose_answer_was_lost_instead_of_starting_a_second_one(tmp_path, monkeypatch):
    wd = load("watchdog")
    monkeypatch.setattr(wd, "restore_ops", lambda *a, **k: 0)  # a fresh test start: git traffic this test stubs
    monkeypatch.setattr(wd, "persist_ops", lambda *a, **k: True)
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    instruction = "AutoFactory M1: " + "x" * 600  # longer than the overview's directive excerpt
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500,
                                    "milestones": [{"id": "M1", "instruction": instruction}, {"id": "M2", "instruction": "two"}]}))
    rows: list[dict] = []
    starts: list[dict | None] = []

    def fake_api(path: str, body: dict | None = None) -> dict:
        if path == "/api/overview":
            return {"runs": rows, "health": {"pauses": [], "errors": []}}
        if path == "/api/runs":
            starts.append(body)
            return {}  # Runtime.start_run posted the DIRECTIVE, then the connection dropped
        return {}

    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", fake_api)
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))  # the base fetch
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g"])
    assert wd.main() == 0
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    marker = state["milestones"]["M1"]["starting_at"]
    assert len(starts) == 1 and state["milestones"]["M1"]["run"] is None and marker and state["started_at"] is None

    # the next tick sees the run the lost start created (and an older run with the same instruction from before)
    rows[:] = [{"run": "r-old", "state": "finished", "directive": instruction[:500], "started_at": "2026-01-01T00:00:00+00:00"},
               {"run": "r-new", "state": "in_progress", "directive": instruction[:500], "started_at": "2099-01-01T00:00:00+00:00"},
               {"run": "r-other", "state": "in_progress", "directive": "something else", "started_at": "2099-01-01T00:00:00+00:00"}]
    assert wd.main() == 0
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert len(starts) == 1  # no second run on the same milestone
    assert state["milestones"]["M1"] == {"run": "r-new", "merged": False} and state["started_at"] == marker  # marker consumed
    assert "M2" not in state["milestones"] or state["milestones"]["M2"]["run"] is None

    # the marker is gone once the run is recorded. A record the operator clears to null is the manual's way to
    # re-dispatch the milestone (PLAN.md): it is a record, not the absence of one, so r-new is not taken back and a
    # new start follows (the intervention rule cancels the old run first). Adoption is for the records that were
    # lost: a milestone with no record at all (see test_watchdog_adopts_a_live_run_before_dispatching_...).
    state["milestones"]["M1"]["run"] = None
    (state_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    assert wd.main() == 0
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert len(starts) == 2 and state["milestones"]["M1"]["run"] is None and state["milestones"]["M1"]["starting_at"]
    # the operator cancels the run and clears the record (the intervention rule): a cancelled run is never adopted,
    # with or without a marker, and the milestone is started again
    rows[1]["state"] = "cancelled"
    state["milestones"]["M1"] = {"run": None, "merged": False}
    (state_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    assert wd.main() == 0
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert len(starts) == 3 and state["milestones"]["M1"]["run"] is None  # a new start was asked for (its answer was lost too)

    # a start that was never asked for is not adopted: a marker is required
    two = {"r-two": {"directive": "two", "started_at": "2099-01-01T00:00:00+00:00"}}
    assert wd.adopt_run("two", two, set(), "garbage") is None
    assert wd.adopt_run("two", two, {"r-two"}, marker) is None
    # the marker is hand-editable (PLAN.md documents it): a number is not a TypeError that kills the tick, and a
    # bare date is read as UTC so that it still matches the aware start times the overview reports
    assert wd.adopt_run("two", two, set(), 12345) is None
    assert wd.adopt_run("two", two, set(), "2026-01-01") == "r-two"


def test_watchdog_does_not_start_a_run_on_a_base_it_could_not_refresh(tmp_path, monkeypatch):
    wd = load("watchdog")
    monkeypatch.setattr(wd, "restore_ops", lambda *a, **k: 0)  # a fresh test start: git traffic this test stubs
    monkeypatch.setattr(wd, "persist_ops", lambda *a, **k: True)
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"base_branch": "origin/main", "budget_increase_usd": 30, "api_spend_cap_usd": 500,
                                    "milestones": [{"id": "M1", "instruction": "one"}]}))
    starts: list[dict | None] = []
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", lambda path, body=None: starts.append(body) or {} if path == "/api/runs"
                        else {"runs": [], "health": {"pauses": [], "errors": []}})
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 128, "", "fatal: unable to access"))
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--game-dir", str(tmp_path / "game")])
    assert wd.main() == 0
    assert starts == []  # a stale base would put M2 on a main without M1: the start waits for the next tick
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert "starting_at" not in state["milestones"]["M1"] and state["started_at"] is None
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert "git fetch origin main" in log and "fatal: unable to access" in log and "could not be refreshed" in log


def test_watchdog_counts_every_usage_not_billed_to_a_subscription_towards_the_api_cap():
    wd = load("watchdog")
    model_provider = {"claude-x": "anthropic", "gpt-x": "openai", "grok-x": "xai"}
    details = [{"usage_by_agent": [
        {"agent": "a", "usd": 10.0, "models": ["claude-x"]},            # subscription: not API spend
        {"agent": "b", "usd": 1.0, "models": ["gpt-x"]},                # API key
        {"agent": "c", "usd": 2.0, "models": ["grok-x", "claude-x"]},   # mixed: counted in full
        {"agent": "d", "usd": 4.0, "models": ["x-ai-grok"]},            # not in the catalog: counted, and reported
        {"agent": "e", "usd": 8.0, "models": []},                       # no model recorded: counted
    ]}]
    assert wd.api_spend(details, model_provider) == (15.0, {"x-ai-grok"})
    assert wd.api_spend(details, {}) == (25.0, {"claude-x", "gpt-x", "grok-x", "x-ai-grok"})  # an empty catalog fails towards the cap


def test_watchdog_gh_failures_are_logged_and_read_as_not_ready(tmp_path, monkeypatch):
    wd = load("watchdog")
    monkeypatch.setattr(wd, "STATE_DIR", tmp_path / "wd")
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def reset(*args, **kwargs):
        raise urllib.error.URLError("connection reset by peer")

    monkeypatch.setattr(wd.urllib.request, "urlopen", reset)
    assert wd.gh("GET", "/repos/o/g/pulls/7") is None
    assert wd.pr_ready("o/g", 7) == (False, "pr lookup failed")  # the milestone loop breaks; the tick goes on
    monkeypatch.setattr(wd.urllib.request, "urlopen", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("timed out")))
    assert wd.merge_pr("o/g", 7, dry_run=False) is False

    class CutOff:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"merged": tr'

    monkeypatch.setattr(wd.urllib.request, "urlopen", lambda *a, **kw: CutOff())
    assert wd.gh("PUT", "/repos/o/g/pulls/7/merge", {"merge_method": "merge"}) is None
    log = (tmp_path / "wd" / "watchdog.log").read_text(encoding="utf-8")
    assert "github GET /repos/o/g/pulls/7 failed: <urlopen error connection reset by peer>" in log
    assert "failed: timed out" in log and "merge o/g#7: failed" in log and "PUT /repos/o/g/pulls/7/merge failed" in log

    class BodyDrops(io.RawIOBase):
        def read(self, *args):
            raise ConnectionResetError("connection reset while reading the error body")

    def bad_gateway(*args, **kwargs):  # urllib does not pre-read the body: exc.read() is a socket read in the handler
        raise urllib.error.HTTPError("https://api.github.com/x", 502, "Bad Gateway", None, BodyDrops())

    monkeypatch.setattr(wd.urllib.request, "urlopen", bad_gateway)
    assert wd.gh("GET", "/repos/o/g/pulls/7") is None and wd.api("/api/overview") == {}
    monkeypatch.setattr(wd.urllib.request, "urlopen", lambda *a, **kw: ShortBody())
    assert wd.gh("GET", "/repos/o/g/pulls/7") is None and wd.pr_ready("o/g", 7) == (False, "pr lookup failed")
    log = (tmp_path / "wd" / "watchdog.log").read_text(encoding="utf-8")
    assert "github GET /repos/o/g/pulls/7 -> 502 <body unreadable>" in log and "dashboard /api/overview -> 502 <body unreadable>" in log

    monkeypatch.delenv("GITHUB_TOKEN")  # the gh CLI fallback
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "not json", ""))
    assert wd.gh("GET", "/repos/o/g/pulls/7") is None
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, kw["timeout"])))
    assert wd.gh("GET", "/repos/o/g/pulls/7") is None
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: (_ for _ in ()).throw(FileNotFoundError("gh")))
    assert wd.gh("GET", "/repos/o/g/pulls/7") is None
    log = (tmp_path / "wd" / "watchdog.log").read_text(encoding="utf-8")
    assert "returned no JSON" in log and "timed out after 60 seconds" in log and "failed: gh" in log


def test_watchdog_child_processes_have_timeouts_and_the_fetch_never_prompts(tmp_path, monkeypatch):
    wd = load("watchdog")
    monkeypatch.setattr(wd, "STATE_DIR", tmp_path / "wd")
    fake_clock(monkeypatch, wd)
    seen: list[dict] = []

    def hang(cmd, **kw):
        seen.append(kw)
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(wd.subprocess, "run", hang)
    assert wd.refresh_base(str(tmp_path / "game"), "origin/main") is False  # deferred like any other fetch failure
    assert seen[-1]["timeout"] == 300 and seen[-1]["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert wd.bootstrap("b.sh", force=True) != 0
    assert seen[-1]["timeout"] == 1800
    log = (tmp_path / "wd" / "watchdog.log").read_text(encoding="utf-8")
    assert "git fetch origin main" in log and "timed out after 300 s" in log
    assert "bootstrap --force timed out after 1800 s" in log


def test_watchdog_runs_one_tick_at_a_time(tmp_path, monkeypatch):
    wd = load("watchdog")
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500, "milestones": []}))
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", lambda path, body=None: {"runs": [], "health": {"pauses": [], "errors": []}})
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g"])
    held = (state_dir / "watchdog.lock").open("w")  # the previous hourly tick, still in its 62-minute recovery path
    wd.fcntl.flock(held, wd.fcntl.LOCK_EX | wd.fcntl.LOCK_NB)
    assert wd.main() == 1
    assert not (state_dir / "state.json").exists() and not list(state_dir.glob("summary-*.json"))  # nothing overwritten
    assert "a previous tick is still running; skipping this one" in (state_dir / "watchdog.log").read_text(encoding="utf-8")
    held.close()  # releases the lock
    assert wd.main() == 0 and (state_dir / "state.json").exists()


def test_watchdog_leaves_a_half_written_state_file_to_the_operator_and_writes_files_atomically(tmp_path, monkeypatch):
    wd = load("watchdog")
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500, "milestones": [{"id": "M1", "instruction": "one"}]}))
    good = json.dumps({"started_at": "2026-10-17T00:00:00+00:00", "milestones": {"M1": {"run": "r1", "merged": False}}, "restarts": 0}, indent=2)
    (state_dir / "state.json").write_text(good[: len(good) // 2], encoding="utf-8")  # a tick was killed mid-write
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", lambda path, body=None: {"runs": [], "health": {"pauses": [], "errors": []}})
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g"])
    assert wd.main() == 1
    assert (state_dir / "state.json").read_text(encoding="utf-8") == good[: len(good) // 2]  # not reset: M1 would be dispatched again
    assert not list(state_dir.glob("summary-*.json"))
    assert "state.json is unreadable" in (state_dir / "watchdog.log").read_text(encoding="utf-8")

    # the writer that prevents the half file in the first place: a cut-off write leaves the previous content whole
    path = state_dir / "state.json"
    path.write_text(good, encoding="utf-8")
    original = Path.write_text

    def cut_off(self, text, *args, **kwargs):
        original(self, text[: len(text) // 2], *args, **kwargs)
        raise OSError("No space left on device")

    monkeypatch.setattr(wd.Path, "write_text", cut_off)
    with pytest.raises(OSError):
        wd.write_json(path, {"started_at": None, "milestones": {}, "restarts": 9})
    monkeypatch.setattr(wd.Path, "write_text", original)
    assert path.read_text(encoding="utf-8") == good
    wd.write_json(path, {"restarts": 9})
    assert json.loads(path.read_text(encoding="utf-8")) == {"restarts": 9} and not list(state_dir.glob("*.tmp"))


def test_watchdog_summary_of_a_failed_tick_keeps_the_days_earlier_observations(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "adw-home"))  # no ledger directory: the lost-run rule stays inactive
    wd = load("watchdog")
    monkeypatch.setattr(wd, "persist_ops", lambda *a, **k: True)  # the ops push is git traffic this test does not record
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500, "milestones": []}))
    overview = {"runs": [{"run": "r1", "state": "in_progress", "cost_usd": 1.5}],
                "health": {"pauses": [], "errors": ["mirror push failed"], "ledger_mirror": {"last_push": "t0"}}}
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", lambda path, body=None: overview if path == "/api/overview" else {})
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g"])
    assert wd.main() == 0
    path = next(state_dir.glob("summary-2*.json"))
    healthy = json.loads(path.read_text(encoding="utf-8"))
    assert healthy["runs"]["r1"]["state"] == "in_progress" and healthy["ok_ts"] == healthy["ts"]

    # the day's next tick gives up (dashboard down, neither bootstrap brings it back): the file keeps what it had
    monkeypatch.setattr(wd, "probe", lambda **kw: "down")
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))
    fake_clock(monkeypatch, wd)
    assert wd.main() == 1
    merged = json.loads(path.read_text(encoding="utf-8"))
    assert merged["status"] == "down" and merged["ok_ts"] == healthy["ts"]  # the rich fields are the 10:00 observation
    assert merged["runs"] == healthy["runs"] and merged["ledger_mirror"] == {"last_push": "t0"} and merged["errors"] == ["mirror push failed"]

    # two error ticks, then the dashboard recovers: the streak counter in the day file follows state.json back to 0
    monkeypatch.setattr(wd, "probe", lambda **kw: "error")
    assert wd.main() == 1 and wd.main() == 1
    assert json.loads(path.read_text(encoding="utf-8"))["api_errors"] == 2
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    assert wd.main() == 0
    recovered = json.loads(path.read_text(encoding="utf-8"))
    assert recovered["status"] == "ok" and recovered["api_errors"] == 0
    assert json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["api_errors"] == 0

    # the probe passes but the overview call itself fails: the tick gives up instead of recording an empty "ok" view
    before_lost = json.loads(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(wd, "api", lambda path, body=None: {"status": "ok"})  # some other service on the port: an object, not an overview
    assert wd.main() == 1
    lost = json.loads(path.read_text(encoding="utf-8"))
    assert lost["status"] == "error" and lost["ok_ts"] == before_lost["ts"] and lost["runs"] == healthy["runs"]
    assert lost["ledger_mirror"] == {"last_push": "t0"} and lost["api_spend_usd"] == before_lost["api_spend_usd"]
    assert json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["api_errors"] == 1  # counts towards the forced restart
    assert "gave no overview after a passing probe" in (state_dir / "watchdog.log").read_text(encoding="utf-8")
    forced: list[str | None] = []
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: forced.append(kw["env"].get("FORCE_RESTART")) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(wd, "api", lambda path, body=None: {"runs": "abc", "health": {}})  # the right keys, the wrong shapes
    assert wd.main() == 1 and forced == []  # two in a row
    monkeypatch.setattr(wd, "api", lambda path, body=None: {})
    assert wd.main() == 1 and forced == ["1"]  # the third lost overview escalates like the error branch: a forced restart
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["api_errors"] == 0 and state["restarts"] == 1  # the probe stub still says ok after the restart
    assert "gave no overview 3 ticks in a row: forcing a restart" in (state_dir / "watchdog.log").read_text(encoding="utf-8")
    monkeypatch.setattr(wd, "api", lambda path, body=None: overview if path == "/api/overview" else {})

    path.write_text("{not json", encoding="utf-8")  # an unreadable day file is replaced, not fatal
    assert wd.main() == 0
    again = json.loads(path.read_text(encoding="utf-8"))
    assert again["status"] == "ok" and again["ok_ts"] == again["ts"]


def test_watchdog_does_not_approve_a_budget_question_while_a_runs_spend_is_unknown(tmp_path, monkeypatch):
    wd = load("watchdog")
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500, "milestones": []}))
    answers: list[tuple[str, dict | None]] = []
    details = {"r1": {"usage_by_agent": [{"agent": "a", "usd": 100.0, "models": ["m"]}]}, "r2": {}}  # r2's detail call failed

    def fake_api(path: str, body: dict | None = None) -> dict:
        if path == "/api/overview":
            return {"runs": [{"run": "r1", "state": "waiting_question", "open_question": {"kind": "budget", "id": "q1"}},
                             {"run": "r2", "state": "in_progress"}], "health": {"pauses": [], "errors": []}}
        if path == "/api/models":
            return {"models": [{"id": "m", "provider": "openai"}]}
        if path.startswith("/api/runs/") and path.endswith("/answer"):
            answers.append((path, body))
            return {"result": "answered"}
        return details.get(path.rsplit("/", 1)[1], {})

    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", fake_api)
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g"])
    assert wd.main() == 0
    assert answers == []  # 100 + 30 <= 500 on paper, but r2's spend is unknown: nothing is approved on an incomplete sum
    summary = json.loads(next(state_dir.glob("summary-2*.json")).read_text(encoding="utf-8"))
    assert summary["spend_incomplete_runs"] == ["r2"] and summary["api_spend_usd"] == 100.0
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert "no detail for ['r2']: api spend 100.0 is incomplete" in log and "r1: budget question left open: the spend of ['r2'] is unknown" in log

    details["r2"] = {"usage_by_agent": [{"agent": "b", "usd": 390.0, "models": ["m"]}]}  # the next tick reads it: 490 + 30 > 500
    assert wd.main() == 0
    assert answers == []
    details["r2"] = {"usage_by_agent": [{"agent": "b", "usd": 300.0, "models": ["m"]}]}  # 400 + 30 <= 500: approved
    assert wd.main() == 0
    assert answers == [("/api/runs/r1/answer", {"text": "예산을 증액합니다. 계속 진행하세요.", "budget_usd": 30})]
    assert json.loads(next(state_dir.glob("summary-2*.json")).read_text(encoding="utf-8"))["spend_incomplete_runs"] == []


def test_bootstrap_provisions_the_game_venv_until_the_install_actually_finished(tmp_path):
    """The venv step is keyed on a completion stamp, not on the interpreter: an interrupted pip run must be retried."""
    script = ROOT / "scripts" / "test2" / "bootstrap.sh"
    text = script.read_text(encoding="utf-8")
    assert 'if [ ! -f "$VENV/.provisioned" ]; then' in text and 'touch "$VENV/.provisioned"' in text
    # an interpreter is reused only together with its pip: bin/python appears before ensurepip finishes
    assert '{ [ -x "$VENV/bin/python" ] && [ -x "$VENV/bin/pip" ]; } || python3.11 -m venv' in text
    block = text[text.index('if [ ! -f "$VENV/.provisioned" ]'):]
    block = block[: block.index("fi\n") + 3]
    # the stamp is the last statement of the block: nothing after the install can be skipped by it
    assert block.rstrip().endswith('touch "$VENV/.provisioned"\nfi')
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0


def test_bootstrap_fast_forwards_the_main_checkout_before_the_runtime_reads_its_config():
    """The runtime loads .adw/config.yaml and .adw/models.yaml from the checkout at start, so a clone left at the
    clone-time commit would run with a stale catalog (seen on 2026-10-23: a run staffed from the Claude-only
    package catalog because the operator catalog commit was never checked out). The pull has no clean-tree
    precondition (the dashboard's settings save and `adw models sync` dirty this checkout by design; git's own
    ff-only merge refuses to clobber a modified file) and every skip or failure is printed."""
    text = (ROOT / "scripts" / "test2" / "bootstrap.sh").read_text(encoding="utf-8")
    assert 'symbolic-ref --short -q HEAD)" = "main" ]; then' in text and "status --porcelain" not in text
    pull = 'GIT_TERMINAL_PROMPT=0 git -C "$GAME_DIR" pull --ff-only --quiet origin main'
    assert pull in text and text.index("git clone -q") < text.index(pull) < text.index('serve --dashboard -C "$GAME_DIR"')
    assert "could not fast-forward" in text  # a failed pull warns and the runtime still starts
    assert "is not on main; starting on" in text  # a skipped pull is never silent


def test_watchdog_fills_the_defaults_of_a_hand_repaired_state_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_HOME", str(tmp_path / "adw-home"))  # no ledger directory: the lost-run rule stays inactive
    wd = load("watchdog")
    monkeypatch.setattr(wd, "now", lambda: datetime(2026, 10, 20, 12, tzinfo=UTC))  # a clock inside the 14-day window of the fixture's started_at (2026-10-17): the wall clock must not decide the test
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500, "milestones": [{"id": "M1", "instruction": "one"}]}))
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", lambda path, body=None: {"runs": [], "health": {"pauses": [], "errors": []}} if path == "/api/overview" else {"run": "r1"})
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g"])
    (state_dir / "state.json").write_text(json.dumps({"milestones": {"M1": {"run": "r1", "merged": False}}}), encoding="utf-8")
    assert wd.main() == 0  # the operator's minimal repair parses: restarts/started_at/api_errors are filled, not KeyErrors
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state == {"milestones": {"M1": {"run": "r1", "merged": False}}, "started_at": None, "restarts": 0, "api_errors": 0}
    assert list(state_dir.glob("summary-2*.json"))

    # values the operator may write by hand: a bare date (naive ISO), a typo, a cleared record, a null record
    (state_dir / "state.json").write_text(json.dumps({"started_at": "2026-10-17", "milestones": {"M1": {}}, "restarts": 0}), encoding="utf-8")
    assert wd.main() == 0  # the date is read as UTC and the cleared record is re-dispatched, not a TypeError/KeyError
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["milestones"]["M1"] == {"run": "r1", "merged": False}  # an answered start leaves no starting_at marker
    (state_dir / "state.json").write_text(json.dumps({"started_at": "nope", "milestones": {"M1": None}, "restarts": 0}), encoding="utf-8")
    assert wd.main() == 0  # the tick still finishes: the window is not enforced and the null record waits for the operator
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert "started_at='nope' is unusable" in log and "M1: state.json holds a NoneType here, not a record; operator needed" in log
    assert json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["milestones"]["M1"] is None  # left as it was

    (state_dir / "state.json").write_text(json.dumps({"milestones": {}, "restarts": "2", "api_errors": "0"}), encoding="utf-8")
    assert wd.main() == 0  # quoted counters are counted from 0 with a log line, not a TypeError on +=
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["restarts"] == 0 and state["api_errors"] == 0
    assert "state.json restarts='2' is not a number; counting from 0" in (state_dir / "watchdog.log").read_text(encoding="utf-8")

    for broken in ("[1, 2]", "null", '{"milestones": []}'):  # the wrong shape is left to the operator, like a half file
        (state_dir / "state.json").write_text(broken, encoding="utf-8")
        assert wd.main() == 1
        assert (state_dir / "state.json").read_text(encoding="utf-8") == broken
    assert "not an object with a milestones object" in (state_dir / "watchdog.log").read_text(encoding="utf-8")


def _git(*args: str, cwd=None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_watchdog_persists_its_records_to_the_ops_branch_and_restores_them_on_a_rebuilt_host(tmp_path, monkeypatch):
    """The session VM is reclaimed without notice: state.json, summaries, traces and logs live only in the game
    repository's ops branch. A fresh host restores the state before its first tick (no second M1) and never shrinks a
    record that an earlier host already pushed."""
    wd = load("watchdog", real_ops=True)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    game = tmp_path / "game"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(game)], check=True, capture_output=True)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "--allow-empty", "-m", "init", cwd=game)
    _git("push", "--quiet", "origin", "HEAD:refs/heads/main", cwd=game)
    adw_home = tmp_path / "adw-home"
    trace = adw_home / "traces" / "g" / "r1" / "director.jsonl"
    trace.parent.mkdir(parents=True)
    trace.write_text('{"k": "turn_start"}\n{"k": "turn_end"}\n', encoding="utf-8")
    (adw_home / "logs").mkdir()
    (adw_home / "logs" / "redacted.log").write_text("redacted line\n", encoding="utf-8")  # logging.file: RedactingFormatter
    (adw_home / "logs" / "serve.out").write_text("raw stderr of the serving process\n", encoding="utf-8")
    (game / ".adw").mkdir()
    (game / ".adw" / "config.yaml").write_text(yaml.safe_dump({"project": "g", "logging": {
        "file": str(adw_home / "logs" / "redacted.log"), "trace_dir": str(adw_home / "traces" / "g")}}))
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"project": "g", "budget_increase_usd": 30, "api_spend_cap_usd": 500,
                                    "milestones": [{"id": "M1", "instruction": "one"}]}))
    starts: list[dict | None] = []
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", lambda path, body=None: (starts.append(body) or {"run": "r1"}) if path == "/api/runs"
                        else {"runs": [{"run": "r1", "state": "in_progress"}] if starts else [], "health": {"pauses": [], "errors": []}})
    real_run = subprocess.run

    def fake_run(cmd, **kw):  # the base fetch of the game clone is stubbed; the ops branch uses real git
        if cmd[:2] == ["git", "-C"] and "fetch" in cmd and str(game) in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kw)

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    argv = ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--game-dir", str(game), "--adw-home", str(adw_home)]
    monkeypatch.setattr(sys, "argv", argv)
    assert wd.main() == 0 and len(starts) == 1
    files = _git("ls-tree", "-r", "--name-only", f"refs/heads/{wd.OPS_BRANCH}", cwd=remote).splitlines()
    assert "watchdog/state.json" in files and "traces/r1/director.jsonl" in files and "logs/redacted.log" in files
    assert not any(f.endswith("watchdog.lock") for f in files)
    assert "logs/serve.out" not in files  # the unredacted stream never leaves the host
    assert wd.OPS_BRANCH == "ops/watchdog" and not wd.OPS_BRANCH.startswith("adw/")  # outside the mirror's force-pushed refs/heads/adw/*

    # the host is rebuilt: an empty state directory, a short fresh trace file; the records come back from the branch
    shutil.rmtree(state_dir)
    state_dir.mkdir()
    trace.write_text('{"k": "turn_start", "host": "b"}\n', encoding="utf-8")
    shutil.rmtree(game.parent / "ops")
    assert wd.main() == 0
    assert len(starts) == 1  # M1 was not dispatched a second time: its run id was restored
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["milestones"]["M1"]["run"] == "r1"
    assert "ops: restored" in (state_dir / "watchdog.log").read_text(encoding="utf-8")
    kept = _git("show", f"refs/heads/{wd.OPS_BRANCH}:traces/r1/director.jsonl", cwd=remote)
    assert kept.splitlines() == ['{"k": "turn_start"}', '{"k": "turn_end"}', '{"k": "turn_start", "host": "b"}']  # both hosts
    summary = json.loads((state_dir / "summary-" + f"{wd.now():%Y%m%d}.json").read_text(encoding="utf-8")) if False else \
        json.loads(next(state_dir.glob("summary-2*.json")).read_text(encoding="utf-8"))
    assert summary["records_pushed"] is True and summary["records_unreadable_ticks"] == 0
    # unset settings are said out loud rather than silently leaving the evidence behind; a relative logging.file is
    # resolved against the project like the runtime does
    (game / ".adw" / "config.yaml").write_text(yaml.safe_dump({"project": "g", "logging": {"file": ".adw/adw.log"}}))
    assert wd.evidence_paths(str(game), adw_home) == {"traces": None, "log": (game / ".adw" / "adw.log").resolve(),
                                                      "ledger": adw_home / "ledger" / "game"}
    assert wd.main() == 0
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert "sets no logging.trace_dir; the traces are not persisted" in log and "adw.log does not exist yet" in log


def test_watchdog_marks_a_recorded_run_the_runtime_never_loaded_as_lost(tmp_path, monkeypatch):
    """A run recorded in state.json but unknown to the runtime and absent from the restored ledger died with its
    host before the mirror carried it out: it is written off (lost_runs) and the milestone is dispatched again on
    the next tick. A run that is in the ledger but not loaded is left alone."""
    wd = load("watchdog")
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    adw_home = tmp_path / "adw-home"
    (adw_home / "ledger" / "game").mkdir(parents=True)  # the runtime's default: <ADW_HOME>/ledger/<project directory name>
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"project": "g", "budget_increase_usd": 30, "api_spend_cap_usd": 500,
                                    "milestones": [{"id": "M1", "instruction": "one"}, {"id": "M2", "instruction": "two"}]}))
    (state_dir / "state.json").write_text(json.dumps({"started_at": "2026-10-23T13:32:33+00:00",
                                                       "milestones": {"M1": {"run": "r-gone", "merged": False}}, "restarts": 0}), encoding="utf-8")
    starts: list[dict | None] = []
    # a clock inside the 14-day window of the fixture's started_at: once the wall clock passed 2026-11-06 the
    # re-dispatch below was refused as "test window over" and the test failed on the calendar, not on the code
    monkeypatch.setattr(wd, "now", lambda: datetime(2026, 10, 24, 12, tzinfo=UTC))
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", lambda path, body=None: (starts.append(body) or {"run": "r-new"}) if path == "/api/runs"
                        else {"runs": [], "health": {"pauses": [], "errors": []}})
    monkeypatch.setattr(wd, "persist_ops", lambda *a, **k: True)
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--game-dir", str(tmp_path / "game"),
                                      "--adw-home", str(adw_home)])
    assert wd.main() == 0
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["milestones"]["M1"] == {"run": None, "merged": False} and state["lost_runs"][0]["run"] == "r-gone"
    assert starts == []  # the loss is recorded this tick; the dispatch is the next tick's (its own fetch and marker)
    assert "r-gone is unknown to the runtime and absent from" in (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert wd.main() == 0 and len(starts) == 1  # next tick: dispatched again
    # a run that has a ledger file is not written off: the runtime may not have loaded it yet
    (adw_home / "ledger" / "game" / "r-new.jsonl").write_text("", encoding="utf-8")
    assert wd.main() == 0 and len(starts) == 1
    assert json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["milestones"]["M1"]["run"] == "r-new"
    # a merged milestone needs nothing from its run: a merged record whose run has left the ledger (merged within the
    # mirror interval of a rebuild) keeps its run and PR, and the milestone is not dispatched again
    (state_dir / "state.json").write_text(json.dumps({"started_at": "2026-10-23T13:32:33+00:00", "restarts": 0,
                                                       "milestones": {"M1": {"run": "r-merged", "merged": True, "pr": 7},
                                                                      "M2": {"run": "r2", "merged": False}}}), encoding="utf-8")
    (adw_home / "ledger" / "game" / "r2.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(wd, "api", lambda path, body=None: (starts.append(body) or {"run": "r-dup"}) if path == "/api/runs"
                        else {"runs": [{"run": "r2", "state": "in_progress"}], "health": {"pauses": [], "errors": []}})
    assert wd.main() == 0 and len(starts) == 1
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["milestones"]["M1"] == {"run": "r-merged", "merged": True, "pr": 7} and "lost_runs" not in state
    # ... and the chain goes on: a merged M1 without a row does not stop M2 from being dispatched
    (state_dir / "state.json").write_text(json.dumps({"started_at": "2026-10-23T13:32:33+00:00", "restarts": 0,
                                                       "milestones": {"M1": {"run": "r-merged", "merged": True, "pr": 7}}}), encoding="utf-8")
    monkeypatch.setattr(wd, "api", lambda path, body=None: (starts.append(body) or {"run": "r-m2"}) if path == "/api/runs"
                        else {"runs": [], "health": {"pauses": [], "errors": []}})
    assert wd.main() == 0 and [b["instruction"] for b in starts if b] == ["one", "two"]
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["milestones"]["M1"] == {"run": "r-merged", "merged": True, "pr": 7} and state["milestones"]["M2"]["run"] == "r-m2"


def _ops_remote_with_state(tmp_path, state: dict, extra: dict[str, str] | None = None):
    """A bare game remote whose adw/ops branch already holds a watchdog state file (and ``extra`` files of the state
    directory, by name), plus a game clone of it."""
    wd = load("watchdog", real_ops=True)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(seed)], check=True, capture_output=True)
    _git("checkout", "--quiet", "--orphan", wd.OPS_BRANCH, cwd=seed)
    (seed / "watchdog").mkdir()
    (seed / "watchdog" / "state.json").write_text(json.dumps(state), encoding="utf-8")
    for name, text in (extra or {}).items():
        (seed / "watchdog" / name).write_text(text, encoding="utf-8")
    (seed / "watchdog" / "watchdog.log").write_text("2026-10-23T09:00:00+00:00 the previous host's lines\n", encoding="utf-8")
    (seed / "watchdog" / "questions.jsonl").write_text('{"run": "r-live", "question": {"id": "q-old"}}\n', encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "records", cwd=seed)
    _git("push", "--quiet", "origin", f"HEAD:refs/heads/{wd.OPS_BRANCH}", cwd=seed)
    game = tmp_path / "game"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(game)], check=True, capture_output=True)
    return wd, remote, game


def test_watchdog_skips_the_tick_when_the_ops_records_exist_but_cannot_be_read(tmp_path, monkeypatch):
    """A clone that times out or a remote that refuses is not a branch that does not exist: starting from an empty
    state would dispatch a second run on the milestone that is still working."""
    wd0 = load("watchdog")
    today = f"summary-{wd0.now():%Y%m%d}.json"  # the previous host pushed today's day file before the records stalled
    # the previous host restarted the dashboard 7 times and ran 3 ticks without its records today: both counts are
    # on the branch, and this host's own stall ticks add to them rather than compete with them
    wd, remote, game = _ops_remote_with_state(tmp_path, {"started_at": "2026-10-23T13:50:34+00:00", "restarts": 7,
                                                          "milestones": {"M1": {"run": "r-live", "merged": False}}},
                                              {today: json.dumps({"status": "ok", "records_unreadable_ticks": 3, "restarts": 7,
                                                                  "api_spend_usd": 1.5})})
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"project": "g", "budget_increase_usd": 30, "api_spend_cap_usd": 500,
                                    "milestones": [{"id": "M1", "instruction": "one"}]}))
    starts: list[dict | None] = []
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    live = {"run": "r-live", "state": "waiting_question", "open_question": {"kind": "clarification", "id": "q-new", "text": "which map size?"}}
    monkeypatch.setattr(wd, "api", lambda path, body=None: (starts.append(body) or {"run": "r-dup"}) if path == "/api/runs"
                        else {"runs": [live], "health": {"pauses": [], "errors": []}})
    real_git = wd._git

    def slow_clone(args, cwd=None, timeout=wd.OPS_TIMEOUT):
        if args and args[0] == "clone":
            return None  # subprocess.TimeoutExpired inside _git
        return real_git(args, cwd, timeout)

    monkeypatch.setattr(wd, "_git", slow_clone)
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--game-dir", str(game),
                                      "--adw-home", str(tmp_path / "adw-home")])
    # the rebuilt host has no serving process: the tick still runs its recovery and writes the day's summary, but
    # dispatches nothing and saves no state (an empty state saved now would be the truth of the next tick)
    probes = iter(["down", "ok"])
    monkeypatch.setattr(wd, "probe", lambda **kw: next(probes, "ok"))
    bootstraps: list[bool] = []
    monkeypatch.setattr(wd, "bootstrap", lambda script, force: bootstraps.append(force) or 0)
    assert wd.main() == 0
    assert bootstraps == [False] and list(state_dir.glob("summary-2*.json"))
    pending = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert starts == [] and pending == {"records_pending": True, "restarts": 1, "api_errors": 0}  # counters only
    summary = json.loads(next(state_dir.glob("summary-2*.json")).read_text(encoding="utf-8"))
    assert summary["records_unreadable"] is True and summary["milestones"] == {}
    assert summary["records_unreadable_ticks"] == 1 and summary["records_pushed"] is False
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert f"clone of {wd.OPS_BRANCH} failed" in log and "could not be read; this tick keeps the runtime alive" in log
    assert not (game.parent / "ops").exists()  # a half clone is not left behind to pass the .git test next time

    # the remote itself cannot be reached: same outcome, the records are not declared absent; and the error streak
    # keeps counting across these ticks, so the forced restart still escalates on the third
    def unreachable(args, cwd=None, timeout=wd.OPS_TIMEOUT):
        if args and args[0] == "ls-remote":
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: unable to access")
        return real_git(args, cwd, timeout)

    monkeypatch.setattr(wd, "_git", unreachable)
    monkeypatch.setattr(wd, "probe", lambda **kw: "error")
    bootstraps.clear()
    for _ in range(3):
        assert wd.main() == 1 and starts == []
    assert bootstraps == [True]  # FORCE_RESTART_AFTER reached on the third failing tick
    assert "cannot reach" in (state_dir / "watchdog.log").read_text(encoding="utf-8")
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")

    # the records can be read again: restored over the pending counters, and the live run is kept instead of
    # dispatched twice
    # the one restart that brought the dashboard back is counted once, however many stall ticks follow it: a tick
    # that could not read the branch keeps the pending counters as they are (nothing replaced them, so nothing adds)
    assert json.loads((state_dir / "state.json").read_text(encoding="utf-8"))["restarts"] == 1
    monkeypatch.setattr(wd, "_git", real_git)
    assert wd.main() == 0 and starts == []
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["milestones"]["M1"]["run"] == "r-live" and "records_pending" not in state
    assert state["restarts"] == 8  # the previous host's 7 and this host's 1 during the stall, both counted, neither twice
    summary = json.loads((state_dir / today).read_text(encoding="utf-8"))
    # the stall stays visible: the branch's day file (pushed by the previous host) is merged with the local one, not
    # copied over it, and the two hosts' tallies are disjoint, so they add: 3 ticks there + 1 here
    assert summary["records_unreadable"] is False and summary["records_unreadable_ticks"] == 4 and summary["restarts"] == 8
    # the append-only files keep the stall ticks' tail behind the branch's history: the lines that explain why no
    # milestone moved, and the question a stall tick recorded, survive the restore
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert log.startswith("2026-10-23T09:00:00+00:00 the previous host's lines\n")
    assert "could not be read; this tick keeps the runtime alive" in log and "cannot reach" in log
    questions = [json.loads(line) for line in (state_dir / "questions.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [q["question"]["id"] for q in questions] == ["q-old", "q-new"]
    assert wd.append_tail("a\nb\n", "b\n") == "a\nb\n" and wd.append_tail("a\n", "a\nc\n") == "a\nc\n" and wd.append_tail("a", "c\n") == "a\nc\n"


def test_watchdog_never_logs_the_credential_of_the_ops_url(tmp_path, monkeypatch):
    """The ops url is bootstrap's credentialed url (GAME_REPO_URL or the clone's origin) and watchdog.log is pushed
    to that repository: the userinfo never reaches the log, from the f-string or from a tool's message."""
    wd = load("watchdog", real_ops=True)
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    url = "https://x-access-token:ghs_SECRET123@127.0.0.1:9/o/game.git"  # port 9: nothing listens, refused at once
    assert wd.ops_clone(str(tmp_path / "nogame"), url) is None
    real_git = wd._git
    monkeypatch.setattr(wd, "_git", lambda args, cwd=None, timeout=wd.OPS_TIMEOUT:
                        subprocess.CompletedProcess(["git", *args], 128, "", f"fatal: unable to access '{url}'") if args[0] == "ls-remote"
                        else real_git(args, cwd, timeout))
    assert wd.ops_clone(str(tmp_path / "nogame"), url) is None  # a tool that echoes the url unmasked
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert "ghs_SECRET123" not in log and "x-access-token" not in log
    assert "cannot reach https://127.0.0.1:9/o/game.git" in log
    assert wd.scrub("git ls-remote --heads https://u:p@h/x and ssh://u@h/y") == "git ls-remote --heads https://h/x and ssh://h/y"


def test_persist_ops_reports_a_commit_that_fails_instead_of_a_push_that_never_happened(tmp_path, monkeypatch):
    """git commit exits non-zero for the no-op and for a real failure alike (the operator's global commit.gpgsign
    without a key, a global hook): a failed commit must not be taken for "nothing changed", or the day file says
    records_pushed while the branch receives nothing until the host is reclaimed."""
    wd, remote, game = _ops_remote_with_state(tmp_path, {"milestones": {}})
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    (state_dir / "state.json").write_text(json.dumps({"milestones": {"M1": {"run": "r1", "merged": False}}}), encoding="utf-8")
    real_git = wd._git

    def signing_fails(args, cwd=None, timeout=wd.OPS_TIMEOUT):
        if "commit" in args:
            return subprocess.CompletedProcess(["git", *args], 128, "", "error: gpg failed to sign the data\nfatal: failed to write commit object")
        return real_git(args, cwd, timeout)

    monkeypatch.setattr(wd, "_git", signing_fails)
    assert wd.persist_ops(str(game), {}) is False  # the index held the new state: this is a failure, not a no-op
    assert "ops: commit to ops/watchdog failed: error: gpg failed to sign the data" in (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert _git("show", f"refs/heads/{wd.OPS_BRANCH}:watchdog/state.json", cwd=remote) == '{"milestones": {}}'  # the branch is as it was
    monkeypatch.setattr(wd, "_git", real_git)
    assert wd.persist_ops(str(game), {}) is True  # the same files commit and push once git works again
    assert wd.persist_ops(str(game), {}) is True  # and a tick with nothing new is still a no-op, not a failure
    assert json.loads(_git("show", f"refs/heads/{wd.OPS_BRANCH}:watchdog/state.json", cwd=remote))["milestones"]["M1"]["run"] == "r1"


def test_persist_ops_always_copies_the_state_but_never_shrinks_evidence(tmp_path, monkeypatch):
    """state.json is rewritten whole and legitimately gets shorter (an adopted run drops its starting_at marker);
    traces only grow, so a shorter copy from a rebuilt host must not replace the longer one in the branch."""
    wd, remote, game = _ops_remote_with_state(tmp_path, {"milestones": {}})
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    traces = tmp_path / "traces"
    traces.mkdir()
    (state_dir / "state.json").write_text(json.dumps({"milestones": {"M1": {"run": None, "merged": False, "starting_at": "2026-10-23T13:50:00+00:00"}}}), encoding="utf-8")
    (traces / "director.jsonl").write_text("1\n2\n3\n", encoding="utf-8")
    assert wd.persist_ops(str(game), {"traces": traces})
    shorter = json.dumps({"milestones": {"M1": {"run": "r1", "merged": False}}})
    (state_dir / "state.json").write_text(shorter, encoding="utf-8")
    (traces / "director.jsonl").write_text("1\n", encoding="utf-8")  # a fresh host started the file over
    assert wd.persist_ops(str(game), {"traces": traces})
    assert _git("show", f"refs/heads/{wd.OPS_BRANCH}:watchdog/state.json", cwd=remote) == shorter
    assert _git("show", f"refs/heads/{wd.OPS_BRANCH}:traces/director.jsonl", cwd=remote) == "1\n2\n3\n1"  # the new host's line is kept
    (traces / "director.jsonl").write_text("1\n2\n", encoding="utf-8")  # the new host's file grows: only its new line follows
    assert wd.persist_ops(str(game), {"traces": traces})
    assert _git("show", f"refs/heads/{wd.OPS_BRANCH}:traces/director.jsonl", cwd=remote) == "1\n2\n3\n1\n2"
    # the ADW log is one file per host under a stable name: a rebuilt host's lines follow the previous host's, and
    # every later tick of the rebuilt host appends only what it added (not its whole file again)
    log_a = tmp_path / "adw.log"
    log_a.write_text("host A line 1\nhost A line 2\n", encoding="utf-8")
    assert wd.persist_ops(str(game), {"logs": log_a})
    log_a.write_text("host B line 1\n", encoding="utf-8")
    assert wd.persist_ops(str(game), {"logs": log_a})
    assert _git("show", f"refs/heads/{wd.OPS_BRANCH}:logs/adw.log", cwd=remote) == "host A line 1\nhost A line 2\nhost B line 1"
    log_a.write_text("host B line 1\nhost B line 2\n", encoding="utf-8")
    assert wd.persist_ops(str(game), {"logs": log_a})
    assert wd.persist_ops(str(game), {"logs": log_a})  # a tick with nothing new changes nothing
    assert _git("show", f"refs/heads/{wd.OPS_BRANCH}:logs/adw.log", cwd=remote) == "host A line 1\nhost A line 2\nhost B line 1\nhost B line 2"


def test_watchdog_redacts_the_runtimes_free_text_before_it_is_written(tmp_path, monkeypatch):
    """The day summary and the question log sit in the state directory that is pushed to the game repository; the
    runtime's error strings are the plain str() of what a provider raised and a question is agent-authored text."""
    wd = load("watchdog")
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500, "milestones": []}))
    err = ("wkr:develop/core/alice SUBMISSION: openai 401 Unauthorized for url "
           "https://api.openai.com/v1/responses?key=sk-proj-SECRET123&x=1 (Authorization: Bearer ghs_TOKEN456)")
    overview = {"runs": [{"run": "r0", "state": "waiting_question",
                          "open_question": {"kind": "clarification", "id": "q1", "text": "see https://u:p@h/x?api_token=ABC"}}],
                "health": {"pauses": [{"provider": "openai", "kind": "retry", "until": "t", "attempt": 1, "runs": ["r0"]}],
                           "errors": [err], "ledger_mirror": {"last_error": "push https://x-access-token:ghs_SECRET@github.com/o/g failed"}}}
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", lambda path, body=None: overview if path == "/api/overview" else {})
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g"])
    assert wd.main() == 0
    pushed = "".join(f.read_text(encoding="utf-8") for f in state_dir.iterdir() if f.is_file() and f.name != "watchdog.lock")
    for secret in ("SECRET123", "TOKEN456", "api_token=ABC", "u:p@", "ghs_SECRET"):
        assert secret not in pushed, secret
    summary = json.loads(next(state_dir.glob("summary-2*.json")).read_text(encoding="utf-8"))
    assert summary["errors"] == ["wkr:develop/core/alice SUBMISSION: openai 401 Unauthorized for url "
                                 "https://api.openai.com/v1/responses?key=<redacted>&x=1 (Authorization: Bearer <redacted>)"]
    assert summary["runs"]["r0"]["open_question"]["text"] == "see https://h/x?api_token=<redacted>"
    assert summary["ledger_mirror"]["last_error"] == "push https://github.com/o/g failed"
    question = json.loads((state_dir / "questions.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert question["question"]["text"] == "see https://h/x?api_token=<redacted>" and question["question"]["id"] == "q1"
    assert wd.scrub("Bearer abc.def-ghi, token=plain") == "Bearer <redacted>, token=plain"  # a bare word is left alone


def test_watchdog_adopts_a_live_run_before_dispatching_a_milestone_it_has_no_record_of(tmp_path, monkeypatch):
    """The records never reached the branch (every push refused) or died with a host: a rebuilt watchdog starts from
    an empty state while the runtime, restored from the ledger mirror, is still working on M1. The live run whose
    directive opens the instruction is adopted; a cancelled one is not (the operator cancels to re-dispatch)."""
    wd = load("watchdog")
    state_dir = tmp_path / "wd"
    state_dir.mkdir()
    monkeypatch.setattr(wd, "STATE_DIR", state_dir)
    plan = tmp_path / "milestones.yaml"
    instruction = "AutoFactory M1: " + "x" * 600
    plan.write_text(yaml.safe_dump({"budget_increase_usd": 30, "api_spend_cap_usd": 500,
                                    "milestones": [{"id": "M1", "instruction": instruction}, {"id": "M2", "instruction": "two"}]}))
    rows = [{"run": "r-cancelled", "state": "cancelled", "directive": instruction[:500], "started_at": "2026-10-23T13:11:34+00:00"},
            {"run": "r-live", "state": "in_progress", "directive": instruction[:500], "started_at": "2026-10-23T13:50:34+00:00"}]
    starts: list[dict | None] = []
    monkeypatch.setattr(wd, "probe", lambda **kw: "ok")
    monkeypatch.setattr(wd, "api", lambda path, body=None: (starts.append(body) or {"run": "r-dup"}) if path == "/api/runs"
                        else {"runs": rows, "health": {"pauses": [], "errors": []}})
    monkeypatch.setattr(wd.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(sys, "argv", ["watchdog.py", "--milestones", str(plan), "--repo", "o/g", "--game-dir", str(tmp_path / "game")])
    assert wd.main() == 0
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert starts == [] and state["milestones"]["M1"]["run"] == "r-live" and state["started_at"] == "2026-10-23T13:50:34+00:00"
    assert "adopting run r-live, already working on this milestone without a record of it" in (state_dir / "watchdog.log").read_text(encoding="utf-8")
    # with only the cancelled run in the overview the milestone is dispatched
    rows[:] = rows[:1]
    (state_dir / "state.json").write_text(json.dumps({"milestones": {}}), encoding="utf-8")
    assert wd.main() == 0 and [b["instruction"] for b in starts if b] == [instruction]
    # a run that finished while the records were stranded is adopted too: the chain picks up its PR instead of
    # implementing the milestone again from the same base
    rows[:] = [{"run": "r-done", "state": "finished", "directive": instruction[:500], "started_at": "2026-10-23T13:50:34+00:00",
                "pr_url": "https://github.com/o/g/pull/7"}]
    starts.clear()
    merged: list[tuple[str, str]] = []
    monkeypatch.setattr(wd, "pr_ready", lambda repo, number: (True, "green"))
    monkeypatch.setattr(wd, "gh", lambda method, path, body=None: merged.append((method, path)) or {"merged": True})
    (state_dir / "state.json").write_text(json.dumps({"milestones": {}}), encoding="utf-8")
    assert wd.main() == 0
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert state["milestones"]["M1"] == {"run": "r-done", "merged": True, "pr": 7} and merged == [("PUT", "/repos/o/g/pulls/7/merge")]
    assert [b["instruction"] for b in starts if b] == ["two"] and state["milestones"]["M2"]["run"] == "r-dup"  # M2 follows in the same tick
    # a record the operator cleared to null (PLAN.md: the way to re-dispatch a milestone) is not an absent record:
    # the live run is left alone and the milestone is dispatched again, as the manual says
    rows[:] = [{"run": "r-live", "state": "in_progress", "directive": instruction[:500], "started_at": "2026-10-23T13:50:34+00:00"}]
    starts.clear()
    (state_dir / "state.json").write_text(json.dumps({"milestones": {"M1": {"run": None, "merged": False}}}), encoding="utf-8")
    assert wd.main() == 0
    state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert [b["instruction"] for b in starts if b] == [instruction] and state["milestones"]["M1"]["run"] == "r-dup"
    log = (state_dir / "watchdog.log").read_text(encoding="utf-8")
    assert log.count("adopting run r-live") == 1  # only the recordless tick adopted it
    assert "M1: run r-live is still working on this milestone and is not in any record; starting a second one" in log

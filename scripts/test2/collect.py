"""ADW 2차 테스트 자료 집계: 원장 JSONL·트레이스 JSONL·git·watchdog 요약을 `report/`의 CSV·JSON으로 모은다.

사용: python scripts/test2/collect.py --ledger ~/.adw/ledger/adw-autofactory --traces ~/.adw/traces/adw-autofactory \
        --repo ~/adw-test2/adw-autofactory --watchdog ~/adw-test2/watchdog --out report
출력(검증 포인트 번호는 docs/test2/PLAN.md 3단계):
  runs.csv          run별 상태·메시지 수·비용·PR (전체)
  agents.csv        run·에이전트별 모델·턴·토큰·비용 (포인트 2 모델 배치)
  pauses.csv        STATUS usage_limit/retry 타임라인 (포인트 3 한도 중단·재개)
  work_items.csv    작업 항목별 메시지 수·피드백 라운드·최종 판정 (포인트 1·6 업무 분할·작업량)
  submissions.csv   SUBMISSION 주장 파일 vs 트레이스의 실제 write_file 대상 (포인트 5 환각)
  commands.csv      트레이스의 run_command 호출(명령·종료 코드) (포인트 5 tests_run 대조)
  questions.csv / errors.csv / escalations.csv
  summary.json      합계와 프로바이더별 비용·턴·오류
표준 라이브러리만 사용한다.
"""

from __future__ import annotations

import argparse
import csv
import json
import posixpath
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

SUBSCRIPTION_PROVIDERS = {"anthropic"}  # billed by a plan: their "usd" is a list-price estimate, not a charge
ANNOTATION = re.compile(r"^\s*(?:created|modified|deleted|added|updated|new|removed|renamed|edited)\s*:\s*", re.I)
TRAILER = re.compile(r"\s+\(|\s+-\s+|\s+—\s+|:\s+|\s+->\s+")


def claimed_path(text: object) -> str:
    """The path in one ``files_changed`` entry of a submission. Agents annotate the entries ("a.py (created)",
    "deleted: b.py", "c.py - new module", "`d.py`"), and comparing the raw strings with the audited tool calls
    counted every annotated entry as a file that was claimed but never written (the second test run's figure of
    60% was mostly that; a hand check of ten flagged submissions found three real ones, one file each)."""
    value = ANNOTATION.sub("", str(text).strip().strip("`'\""))
    value = TRAILER.split(value, 1)[0]
    return posixpath.normpath(value.strip().strip("`'\""))


def read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", required=True)
    ap.add_argument("--traces", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--watchdog", default=None)
    ap.add_argument("--out", default="report")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    runs_rows, agents_rows, pauses_rows, items_rows, subs_rows = [], [], [], [], []
    questions_rows, errors_rows, escalations_rows, commands_rows = [], [], [], []
    by_provider: dict[str, Counter] = defaultdict(Counter)
    counters: Counter = Counter()  # record types added after the second run: rulings, forced approvals, dead letters

    # model -> provider from the trace turn_start records (the catalog is not needed here)
    trace_root = Path(args.traces).expanduser()
    model_provider: dict[str, str] = {}
    # (run, agent) -> files an agent wrote through the tools. The audit records carry run/agent/tool/target only
    # (agents/factory.py), so the match with a SUBMISSION is by its sender, not by work item.
    writes: dict[tuple[str, str], set[str]] = defaultdict(set)
    for tf in sorted(trace_root.glob("*/*.jsonl")) if trace_root.is_dir() else []:
        run = tf.parent.name
        for rec in read_jsonl(tf):
            k = rec.get("k")
            if k == "turn_start" and rec.get("model"):
                model_provider[rec["model"]] = rec.get("provider", "?")
            if k == "audit" and rec.get("tool") in ("write_file", "edit_file", "delete_file"):  # tools/fs.py
                writes[(run, str(rec.get("agent")))].add(str(rec.get("target")))
            if k == "tool_result" and rec.get("name") == "run_command":
                result = str(rec.get("result", ""))
                commands_rows.append({"run": run, "agent": rec.get("agent"), "work_item": rec.get("work_item"),
                                      "ts": rec.get("ts"), "command": json.dumps(rec.get("arguments"), ensure_ascii=False)[:200],
                                      "is_error": rec.get("is_error"), "result_head": result[:120].replace("\n", " ")})

    for lf in sorted(Path(args.ledger).expanduser().glob("*.jsonl")):
        run = lf.stem
        records = read_jsonl(lf)
        envs = [r["env"] for r in records if r.get("k") == "msg" and isinstance(r.get("env"), dict)]
        acked = {r.get("env_id") for r in records if r.get("k") == "ack"}
        by_type = Counter(e.get("type") for e in envs)
        cost = sum(float((e.get("usage") or {}).get("usd") or 0) for e in envs)
        final = next((e for e in envs if e.get("type") == "FINAL_REPORT"), None)
        directive = next((e for e in envs if e.get("type") == "DIRECTIVE"), None)
        runs_rows.append({"run": run, "messages": len(envs), "acked": len(acked), "finished": bool(final),
                          "cancelled": by_type.get("CANCEL", 0) > 0, "cost_usd": round(cost, 4),
                          "started_at": directive.get("ts") if directive else None, "ended_at": final.get("ts") if final else None,
                          "pr_url": (final or {}).get("payload", {}).get("pr_url"),
                          "delivery_error": (final or {}).get("payload", {}).get("delivery_error"),
                          "errors": by_type.get("ERROR", 0), "escalations": by_type.get("ESCALATION", 0),
                          "questions": by_type.get("QUESTION", 0), "work_orders": by_type.get("WORK_ORDER", 0),
                          "tasks": by_type.get("TASK", 0), "submissions": by_type.get("SUBMISSION", 0),
                          "reviews": by_type.get("REVIEW", 0)})
        agent_tot: dict[str, dict] = {}
        for e in envs:
            u = e.get("usage")
            if u:
                a = agent_tot.setdefault(e["sender"], {"run": run, "agent": e["sender"], "turns": 0, "input_tokens": 0,
                                                       "output_tokens": 0, "usd": 0.0, "models": set()})
                a["turns"] += 1
                a["input_tokens"] += int(u.get("input_tokens") or 0)
                a["output_tokens"] += int(u.get("output_tokens") or 0)
                a["usd"] += float(u.get("usd") or 0)
                if u.get("model"):
                    a["models"].add(u["model"])
                    p = model_provider.get(u["model"], "?")
                    by_provider[p]["turns"] += 1
                    # micro-dollars: a cheap turn (Flash/mini class, 0.0002-0.0004 USD) would round to 0 in milli-dollars
                    by_provider[p]["usd_micro"] += int(round(float(u.get("usd") or 0) * 1_000_000))
            t = e.get("type")
            payload = e.get("payload") or {}
            counters["messages"] += 1
            if t == "ARBITRATION":
                counters[f"arbitration_{payload.get('decision')}"] += 1
            elif t == "REVIEW" and payload.get("forced"):
                counters["forced_approvals"] += 1
            elif t == "ERROR" and payload.get("dead_letter"):
                counters["dead_letters"] += 1
            elif t == "STATUS" and payload.get("kind") in ("reassign", "redeliver"):
                counters[f"{payload['kind']}s"] += 1
            elif t == "TASK":
                counters["tasks"] += 1
                if payload.get("kind") in ("conflict", "sync"):
                    counters["conflict_tasks"] += 1
            if t == "STATUS" and (e.get("payload") or {}).get("kind") in ("usage_limit", "retry"):
                pauses_rows.append({"run": run, "ts": e.get("ts"), **{k: e["payload"].get(k) for k in ("kind", "provider", "attempt", "resumes_at", "message_id")}})
            elif t == "QUESTION":
                questions_rows.append({"run": run, "ts": e.get("ts"), "id": e.get("id"), "kind": (e.get("payload") or {}).get("kind"),
                                       "summary": e.get("summary", "")[:200], "answered": any(x.get("reply_to") == e.get("id") for x in envs)})
            elif t == "ERROR":
                errors_rows.append({"run": run, "ts": e.get("ts"), "to": e.get("to"), "retryable": (e.get("payload") or {}).get("retryable"),
                                    "summary": e.get("summary", "")[:200]})
            elif t == "ESCALATION":
                escalations_rows.append({"run": run, "ts": e.get("ts"), "sender": e.get("sender"), "work_item": e.get("work_item"),
                                         "summary": e.get("summary", "")[:200]})
            elif t == "SUBMISSION":
                claimed = (e.get("payload") or {}).get("files_changed") or []
                # Both sides are strings the agent wrote, and the audit records the raw `path` argument (tools/base.py)
                # before the sandbox resolves it: "./a.py", "a/./b.py" and "a/../a/b.py" are one file to Sandbox.resolve
                # but three strings here. Compare normalized paths, and count written files after normalizing too.
                actual = {posixpath.normpath(str(w)) for w in writes.get((run, str(e.get("sender"))), set())}
                subs_rows.append({"run": run, "ts": e.get("ts"), "sender": e.get("sender"), "work_item": e.get("work_item"),
                                  "claimed_files": len(claimed), "written_files": len(actual),
                                  "claimed_not_written": len({claimed_path(c) for c in claimed} - actual),
                                  "tests_run_claimed": (e.get("payload") or {}).get("tests_run"),
                                  "summary": e.get("summary", "")[:160]})
        for a in agent_tot.values():
            a["models"] = "|".join(sorted(a["models"]))
            a["usd"] = round(a["usd"], 4)
            agents_rows.append(a)
        per_item: dict[str, dict] = {}
        for e in envs:
            wi = e.get("work_item")
            if not wi:
                continue
            row = per_item.setdefault(wi, {"run": run, "work_item": wi, "messages": 0, "submissions": 0, "reviews": 0,
                                           "feedback": 0, "last_verdict": None})
            row["messages"] += 1
            t = e.get("type")
            if t == "SUBMISSION":
                row["submissions"] += 1
            elif t == "REVIEW":  # a feedback round is a REVIEW whose verdict is FEEDBACK (domain/envelope.py)
                row["reviews"] += 1
                row["last_verdict"] = e.get("verdict") or (e.get("payload") or {}).get("verdict")
                if row["last_verdict"] == "FEEDBACK":
                    row["feedback"] += 1
        items_rows.extend(per_item.values())

    write_csv(out / "runs.csv", runs_rows, list(runs_rows[0].keys()) if runs_rows else ["run"])
    write_csv(out / "agents.csv", agents_rows, ["run", "agent", "models", "turns", "input_tokens", "output_tokens", "usd"])
    write_csv(out / "pauses.csv", pauses_rows, ["run", "ts", "kind", "provider", "attempt", "resumes_at", "message_id"])
    write_csv(out / "work_items.csv", items_rows, ["run", "work_item", "messages", "submissions", "reviews", "feedback", "last_verdict"])
    write_csv(out / "submissions.csv", subs_rows, ["run", "ts", "sender", "work_item", "claimed_files", "written_files",
                                                   "claimed_not_written", "tests_run_claimed", "summary"])
    write_csv(out / "commands.csv", commands_rows, ["run", "agent", "work_item", "ts", "command", "is_error", "result_head"])
    write_csv(out / "questions.csv", questions_rows, ["run", "ts", "id", "kind", "summary", "answered"])
    write_csv(out / "errors.csv", errors_rows, ["run", "ts", "to", "retryable", "summary"])
    write_csv(out / "escalations.csv", escalations_rows, ["run", "ts", "sender", "work_item", "summary"])

    repo = Path(args.repo).expanduser()
    git_log = ""
    if (repo / ".git").exists():
        git_log = subprocess.run(["git", "-C", str(repo), "log", "--all", "--format=%h %aI %an %s", "--no-color"],
                                 capture_output=True, text=True).stdout
        (out / "git-log.txt").write_text(git_log, encoding="utf-8")
    watchdog_summaries = sorted(Path(args.watchdog).expanduser().glob("summary-2*.json")) if args.watchdog else []  # not the summary-dryrun-* rehearsals
    by_provider_usd = {p: round(c["usd_micro"] / 1_000_000, 6) for p, c in by_provider.items()}
    summary = {
        "runs": len(runs_rows), "finished": sum(r["finished"] for r in runs_rows),
        "cost_usd": round(sum(r["cost_usd"] for r in runs_rows), 4),
        # two different things under one "usd": what paid APIs charged, and what the subscription's turns would
        # have cost at list price (an estimate that is never invoiced)
        "cost_billed_usd": round(sum(v for p, v in by_provider_usd.items() if p not in SUBSCRIPTION_PROVIDERS), 4),
        "cost_subscription_nominal_usd": round(sum(v for p, v in by_provider_usd.items() if p in SUBSCRIPTION_PROVIDERS), 4),
        "by_provider": {p: {"turns": c["turns"], "usd": round(c["usd_micro"] / 1_000_000, 6)} for p, c in sorted(by_provider.items())},
        "review_limit": {"arbitrations": {k[len("arbitration_"):]: v for k, v in sorted(counters.items()) if k.startswith("arbitration_")},
                         "forced_approvals": counters["forced_approvals"]},
        "conflict_task_share": round(counters["conflict_tasks"] / counters["tasks"], 4) if counters["tasks"] else 0.0,
        "dead_letters": counters["dead_letters"], "redeliveries": counters["redelivers"], "reassignments": counters["reassigns"],
        "pauses": len(pauses_rows), "errors": len(errors_rows), "escalations": len(escalations_rows),
        "questions": len(questions_rows), "submissions": len(subs_rows),
        "submissions_claiming_unwritten_files": sum(1 for s in subs_rows if s["claimed_not_written"]),
        "commands": len(commands_rows), "commits": len(git_log.splitlines()),
        "watchdog_days": len(watchdog_summaries),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

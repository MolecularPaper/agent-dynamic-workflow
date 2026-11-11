#!/usr/bin/env python3
"""The merge gate of the third test run: commands on a clean checkout of a branch, on the test host.

The second test run gated its milestones on GitHub (a pull request and its Actions jobs), and a payment
failure on the account kept those jobs from starting for eleven days. Here GitHub only stores the code. The
gate checks out the run's branch in a directory of its own, runs the milestone's acceptance commands there
(build, tests, a simulation without a window, an off-screen picture, the release archives, their
verification), and the watchdog merges the branch only when every command exits with 0.

    gate.py --repo <clone> --ref <branch> --plan milestones.yaml [--milestone M1] [--tree <dir>] [--json out]

The checkout directory is kept between calls (``--tree``): a C++ build that starts from the last one's objects
takes a fraction of a full build.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import iso, run, scrub  # noqa: E402

OUTPUT_TAIL = 3000
ADW_REPO = Path(__file__).resolve().parents[2]


def acceptance_commands(plan: dict, milestone_id: str | None) -> list[dict]:
    """The plan's commands for every milestone plus the milestone's own, as ``{"name", "run", "local",
    "timeout"}``. ``{adw}`` in a command is this repository: the gate runs its own copy of a checking script,
    never the one in the branch under test. ``local`` is the same step as the agents can run it inside the game
    repository (what the run's instruction lists)."""
    commands = list(plan.get("acceptance") or [])
    for m in plan.get("milestones") or []:
        if m.get("id") == milestone_id:
            commands += list(m.get("acceptance") or [])
    return [{"name": c.get("name") or c["run"], "run": c["run"].replace("{adw}", str(ADW_REPO)),
             "local": c.get("local") or c["run"], "timeout": int(c.get("timeout", 900))} for c in commands]


def checkout(repo: Path, ref: str, tree: Path) -> tuple[str | None, str]:
    """Put ``ref`` into the worktree ``tree`` (created on first use, reused afterwards with its build
    directory); returns ``(commit, "")`` or ``(None, reason)``."""
    code, sha = run(["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"])
    if code != 0:
        return None, f"unknown ref {ref}: {sha.strip()[-200:]}"
    sha = sha.strip()
    if not (tree / ".git").exists():
        tree.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "-C", str(repo), "worktree", "prune"])
        code, out = run(["git", "-C", str(repo), "worktree", "add", "--detach", "--force", str(tree), sha], timeout=900)
        if code != 0:
            return None, f"git worktree add failed: {out.strip()[-300:]}"
        return sha, ""
    # tracked files go to the commit; untracked build output (ignored by the project's .gitignore) stays
    for args in (["reset", "--hard", "--quiet"], ["checkout", "--detach", "--quiet", sha]):
        code, out = run(["git", "-C", str(tree), *args], timeout=900)
        if code != 0:
            return None, f"git {args[0]} failed in {tree}: {out.strip()[-300:]}"
    return sha, ""


def run_gate(repo: Path, ref: str, commands: list[dict], tree: Path, env: dict[str, str] | None = None) -> dict:
    """Run ``commands`` in a checkout of ``ref``. Every command runs even after a failure (the report shows all
    of what is broken, not the first of it), except when the checkout itself fails."""
    started = time.time()
    sha, problem = checkout(repo, ref, tree)
    result: dict = {"ref": ref, "commit": sha, "at": iso(), "tree": str(tree), "results": [], "passed": False}
    if sha is None:
        result["problem"] = problem
        return result
    for command in commands:
        began = time.time()
        code, output = run(command["run"], cwd=tree, timeout=command["timeout"], env=env)
        result["results"].append({"name": command["name"], "run": command["run"], "exit_code": code,
                                  "seconds": round(time.time() - began, 1), "output": scrub(output[-OUTPUT_TAIL:])})
    result["passed"] = bool(commands) and all(r["exit_code"] == 0 for r in result["results"])
    result["seconds"] = round(time.time() - started, 1)
    return result


def failures(result: dict) -> list[dict]:
    return [r for r in result.get("results", []) if r["exit_code"] != 0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--ref", required=True)
    ap.add_argument("--plan", type=Path, required=True)
    ap.add_argument("--milestone")
    ap.add_argument("--tree", type=Path)
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()
    plan = yaml.safe_load(args.plan.read_text(encoding="utf-8"))
    tree = args.tree or args.repo.parent / "gate-tree"
    result = run_gate(args.repo, args.ref, acceptance_commands(plan, args.milestone), tree)
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.json:
        args.json.write_text(text + "\n", encoding="utf-8")
    for r in result["results"]:
        print(f"{'ok  ' if r['exit_code'] == 0 else 'FAIL'} {r['name']} ({r['seconds']}s)")
    print("gate:", "passed" if result["passed"] else f"failed ({result.get('problem') or len(failures(result))} command(s))")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

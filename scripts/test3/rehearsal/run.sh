#!/usr/bin/env bash
# Rehearsal of the third test run on this host, before any game code exists: the build contract is carried out
# end to end on real binaries, so that what the organization will be asked to do is known to be possible here.
#   seed (with third_party and the X11 headers) -> a "run branch" holding the rehearsal project, which builds
#   GLFW from the seeded source the way the contract says -> gate.py with the real acceptance commands
#   (configure, build, ctest, headless simulation, off-screen picture, four cross builds packed into three
#   platform archives, archive verification, and the visual check: a model looks at the picture) -> the same
#   visual check on a picture that must fail and on one that must pass -> a progress report with pictures the
#   program rendered itself.
# No ADW runtime is involved. The model is called three times, for the visual checks (T3_NO_MODEL=1 leaves them
# out). Needs what host_setup.sh installs, with the test's tool environment first on PATH (cmake, ninja, python3
# with ziglang and yaml).
#   scripts/test3/rehearsal/run.sh <work-dir> [third_party directory to reuse instead of downloading]
# Exit code 0: the gate passed, the three pictures were rendered, the three platform archives verified, and the
# visual check accepted the tile map of the rehearsal program and the organization's repaired frame and turned
# down its broken one.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
T3=$(cd "$HERE/.." && pwd)
WORK=${1:?work directory}
REUSE=${2:-}
PY=${PYTHON:-python3}
mkdir -p "$WORK" && cd "$WORK"

echo "== game repository with the seed and a run branch"
rm -rf "$WORK/remote.git" "$WORK/game" "$WORK/gate-tree" "$WORK/report" "$WORK/run-tree"
git init -q --bare "$WORK/remote.git"
git init -q -b scratch "$WORK/game"
git -C "$WORK/game" remote add origin "$WORK/remote.git"
git -C "$WORK/game" -c user.name=rehearsal -c user.email=r@example.invalid commit -q --allow-empty -m init
if [ -n "$REUSE" ]; then
  "$PY" "$T3/seed_repo.py" --game "$WORK/game" --branch t3/main --third-party "$REUSE"
else
  "$PY" "$T3/seed_repo.py" --game "$WORK/game" --branch t3/main
fi
git -C "$WORK/game" push -q origin t3/main
RUN=r20260101-000000-0000
git -C "$WORK/game" worktree add -q -b "adw/$RUN/_base" "$WORK/run-tree" t3/main
cp -r "$HERE/project/." "$WORK/run-tree/"
mkdir -p "$WORK/run-tree/src" && cp "$T3/toolchain_check/main.cpp" "$WORK/run-tree/src/main.cpp"
git -C "$WORK/run-tree" add -A
git -C "$WORK/run-tree" -c user.name=rehearsal -c user.email=r@example.invalid commit -q -m "rehearsal project"
git -C "$WORK/game" worktree remove --force "$WORK/run-tree"

echo "== merge gate (the real acceptance commands of milestones.yaml)"
ICD=$(ls /usr/share/vulkan/icd.d/lvp_icd*.json 2>/dev/null | head -1 || true)
[ -n "$ICD" ] || { echo "no software Vulkan driver (mesa-vulkan-drivers) on this host"; exit 1; }
VK_ICD_FILENAMES=$ICD "$PY" "$T3/gate.py" --repo "$WORK/game" --ref "adw/$RUN/_base" --plan "$T3/milestones.yaml" \
  --milestone M1 --tree "$WORK/gate-tree" --json "$WORK/gate.json" ${T3_NO_MODEL:+--no-look} || true

# The frame the organization's renderer drew on 2026-11-18: triangles across the screen where a tile map belonged.
# Its tests and this gate passed it ("not blank"). The visual check must turn it down, on this host, with this login.
BROKEN=skipped
FIXED=skipped
if [ -z "${T3_NO_MODEL:-}" ]; then
  echo "== visual check on a picture that must fail"
  set +e
  "$(cd "$T3/../.." && pwd)/.venv/bin/python" "$T3/look.py" --plan "$T3/milestones.yaml" --milestone M1 --tree "$HERE" \
    --picture broken-render.png --json "$WORK/look-broken.json" >"$WORK/look-broken.txt" 2>&1
  BROKEN=$?
  set -e
  head -4 "$WORK/look-broken.txt" | cut -c1-400
  # The frame of the same renderer after the organization repaired it (2026-11-20): one floor colour, ore squares
  # scattered over the grid, two miner-belt-storage chains. The first wording of the criteria turned this correct
  # picture down ("tiles that fill the screen", "ore in a cluster"): the goal asks for neither.
  echo "== visual check on a picture that must pass"
  set +e
  "$(cd "$T3/../.." && pwd)/.venv/bin/python" "$T3/look.py" --plan "$T3/milestones.yaml" --milestone M1 --tree "$HERE" \
    --picture fixed-render.png --json "$WORK/look-fixed.json" >"$WORK/look-fixed.txt" 2>&1
  FIXED=$?
  set -e
  head -4 "$WORK/look-fixed.txt" | cut -c1-400
fi

echo "== progress report with pictures"
VK_ICD_FILENAMES=$ICD "$PY" - "$WORK" "$T3" "$RUN" "$BROKEN" "$FIXED" <<'PYEOF'
import json, subprocess, sys
from pathlib import Path
work, t3, run_id, broken, fixed = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
sys.path.insert(0, str(t3))
import yaml
import report
import verify_build
plan = yaml.safe_load((t3 / "milestones.yaml").read_text(encoding="utf-8"))
gate_result = json.loads((work / "gate.json").read_text(encoding="utf-8"))
for r in gate_result.get("results", []):
    print(f"  {'ok  ' if r['exit_code'] == 0 else 'FAIL'} {r['name']} ({r['seconds']}s)")
    if r["exit_code"] != 0:
        print("       " + "\n       ".join(r["output"].strip().splitlines()[-12:]))
out = work / "report"
shots = report.take_shots(work / "gate-tree", plan["screenshots"], out / "img", "0001") if gate_result["passed"] else []
verify = work / "gate-tree" / "build" / "verify.json"
state = {"milestones": {"M1": {"run": run_id, "merged": False}}, "started_at": None}
row = {"run": run_id, "state": "finished", "work_items": {"approved": 0, "total": 0}, "messages": 0, "cost_usd": 0.0}
text = report.render(number=1, plan=plan, state=state, run_row=row,
                     changes=report.git_changes(work / "game", "t3/main", f"adw/{run_id}/_base"), shots=shots,
                     build={"passed": gate_result["passed"], "commit": gate_result.get("commit", ""), "results": gate_result.get("results", [])},
                     dashboard=None, gate=gate_result,
                     alerts=["리허설: ADW 런타임과 모델 호출 없이 점검용 프로그램으로 실행한 결과입니다. 게임이 아닙니다."],
                     window_end=None)
out.mkdir(parents=True, exist_ok=True)
(out / "0001-rehearsal.md").write_text(text, encoding="utf-8")
pictures = [Path(s["png"]).name for s in shots if s.get("png")]
problems = [] if gate_result["passed"] else ["the gate failed"]
looked = [r for r in gate_result.get("results", []) if r["name"] == "화면 확인"]
if broken != "skipped":
    if not looked:
        problems.append("the gate did not include the visual check")
    if broken != "1":
        problems.append("the visual check did not turn down the broken frame (exit code " + broken
                        + (": no verdict, the model could not be called" if broken == "75" else "") + f"); see {work / 'look-broken.txt'}")
    if fixed != "0":
        problems.append("the visual check did not accept the repaired frame (exit code " + fixed
                        + (": no verdict, the model could not be called" if fixed == "75" else "") + f"); see {work / 'look-fixed.txt'}")
print("visual check:", "left out (T3_NO_MODEL)" if broken == "skipped" else
      f"tile map {'accepted' if looked and looked[0]['exit_code'] == 0 else 'NOT accepted'}, broken frame "
      f"{'turned down' if broken == '1' else 'NOT turned down'}, repaired frame {'accepted' if fixed == '0' else 'NOT accepted'}")
if gate_result["passed"] and len(pictures) != len(plan["screenshots"]):
    problems.append(f"{len(plan['screenshots']) - len(pictures)} of {len(plan['screenshots'])} pictures were not rendered")
print("gate passed:", gate_result["passed"], "| pictures:", pictures)
if verify.exists():
    v = json.loads(verify.read_text(encoding="utf-8"))
    for platform in ("linux", "windows", "macos"):
        print(f"  {platform}: passed={v[platform]['passed']} executed={v[platform].get('executed')} {v[platform].get('architectures')}")
        if not v[platform]["passed"]:
            problems.append(f"the {platform} archive did not verify: {v[platform].get('problems')}")
    if verify_build.host_runs_x86_64() and not v["linux"].get("executed"):
        problems.append("the Linux archive was not run on this x86_64 host")
elif gate_result["passed"]:
    problems.append("the archive verification left no result")
# What the commands leave behind and git does not ignore would count as a Worker's change outside its paths
# (CMake + Zig left a file named "-" next to the sources; one Worker could not submit because of it).
stray = subprocess.run(["git", "-C", str(work / "gate-tree"), "status", "--porcelain", "--untracked-files=all"],
                       capture_output=True, text=True).stdout.splitlines()
if stray:
    problems.append(f"the commands left files that git does not ignore: {[line[3:] for line in stray][:10]}")
if problems:
    print("rehearsal FAILED: " + "; ".join(problems))
    sys.exit(1)
print("rehearsal passed")
PYEOF

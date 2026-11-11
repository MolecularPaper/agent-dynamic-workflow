#!/usr/bin/env bash
# Rehearsal of the third test run's pipeline on real binaries, before any game code exists:
#   seed -> a "run branch" holding the rehearsal project -> gate.py with the real acceptance commands
#   (configure, build, ctest, headless simulation, off-screen picture, three-platform archives, archive
#   verification) -> a progress report with pictures the program rendered itself.
# No ADW runtime and no model call is involved. Needs the packages host_setup.sh installs and a toolchain check
# directory (check.sh) for the prebuilt GLFW libraries; MoltenVK is taken from conda-forge.
#   scripts/test3/rehearsal/run.sh <work-dir> [toolchain-check-dir]
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
T3=$(cd "$HERE/.." && pwd)
WORK=${1:?work directory}
CHECK=${2:-$WORK/toolchain-check}
PY=${PYTHON:-python3}
mkdir -p "$WORK" && cd "$WORK"
[ -d "$CHECK/glfw" ] || bash "$T3/toolchain_check/check.sh" "$CHECK"
export PATH="$CHECK/zigenv/bin:$PATH"

echo "== third-party binaries for the rehearsal project"
TP=$WORK/third_party
mkdir -p "$TP/include" "$TP/prebuilt/windows" "$TP/prebuilt/macos/arm64" "$TP/prebuilt/macos/x86_64"
cp -r "$CHECK/inc/." "$TP/include/"
cp "$CHECK/libglfw3dll.a" "$CHECK"/glfw/win64/glfw/*.dll "$TP/prebuilt/windows/"
cp "$CHECK/glfw/mac-arm64/glfw/libglfw.3.dylib" "$TP/prebuilt/macos/arm64/"
cp "$CHECK/glfw/mac-x64/glfw/libglfw.3.dylib" "$TP/prebuilt/macos/x86_64/"
"$CHECK/zigenv/bin/python" -c "import zstandard" 2>/dev/null || "$CHECK/zigenv/bin/pip" install -q zstandard
for spec in arm64:osx-arm64:moltenvk-1.4.2-h372eee9_0.conda x86_64:osx-64:moltenvk-1.4.2-h1d53343_0.conda; do
  IFS=: read -r arch plat file <<<"$spec"
  [ -f "$TP/prebuilt/macos/$arch/libMoltenVK.dylib" ] && continue
  curl -sS -m 300 -o "$WORK/$file" "https://conda.anaconda.org/conda-forge/$plat/$file"
  "$CHECK/zigenv/bin/python" - "$WORK/$file" "$TP/prebuilt/macos/$arch/libMoltenVK.dylib" <<'PYEOF'
import io, sys, tarfile, zipfile, zstandard
with zipfile.ZipFile(sys.argv[1]) as z:
    pkg = next(n for n in z.namelist() if n.startswith("pkg-"))
    raw = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(z.read(pkg))).read()
with tarfile.open(fileobj=io.BytesIO(raw)) as t:
    lib = next(m for m in t.getmembers() if m.isfile() and "libMoltenVK" in m.name and m.name.endswith(".dylib"))
    open(sys.argv[2], "wb").write(t.extractfile(lib).read())
PYEOF
done

echo "== game repository with the seed and a run branch"
rm -rf "$WORK/remote.git" "$WORK/game" "$WORK/gate-tree" "$WORK/report"
git init -q --bare "$WORK/remote.git"
git init -q -b scratch "$WORK/game"
git -C "$WORK/game" remote add origin "$WORK/remote.git"
git -C "$WORK/game" -c user.name=rehearsal -c user.email=r@example.invalid commit -q --allow-empty -m init
"$PY" "$T3/seed_repo.py" --game "$WORK/game" --branch t3/main --no-third-party >/dev/null
git -C "$WORK/game" push -q origin t3/main
RUN=r20260101-000000-0000
git -C "$WORK/game" worktree add -q -b "adw/$RUN/_base" "$WORK/run-tree" t3/main
cp -r "$HERE/project/." "$WORK/run-tree/"
mkdir -p "$WORK/run-tree/src" && cp "$T3/toolchain_check/main.cpp" "$WORK/run-tree/src/main.cpp"
cp -r "$TP" "$WORK/run-tree/third_party"
git -C "$WORK/run-tree" add -A
git -C "$WORK/run-tree" -c user.name=rehearsal -c user.email=r@example.invalid commit -q -m "rehearsal project"
git -C "$WORK/game" worktree remove --force "$WORK/run-tree"

echo "== merge gate (the real acceptance commands of milestones.yaml)"
ICD=$(ls /usr/share/vulkan/icd.d/lvp_icd*.json | head -1)
VK_ICD_FILENAMES=$ICD "$PY" "$T3/gate.py" --repo "$WORK/game" --ref "adw/$RUN/_base" --plan "$T3/milestones.yaml" \
  --milestone M1 --tree "$WORK/gate-tree" --json "$WORK/gate.json" || true

echo "== progress report with pictures"
VK_ICD_FILENAMES=$ICD "$PY" - "$WORK" "$T3" "$RUN" <<'PYEOF'
import json, sys
from pathlib import Path
work, t3, run_id = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(t3))
import yaml
import report
plan = yaml.safe_load((t3 / "milestones.yaml").read_text(encoding="utf-8"))
gate_result = json.loads((work / "gate.json").read_text(encoding="utf-8"))
out = work / "report"
shots = report.take_shots(work / "gate-tree", plan["screenshots"], out / "img", "0001")
verify = work / "gate-tree" / "build" / "verify.json"
state = {"milestones": {"M1": {"run": run_id, "merged": False}}, "started_at": None}
row = {"run": run_id, "state": "finished", "work_items": {"approved": 0, "total": 0}, "messages": 0, "cost_usd": 0.0}
text = report.render(number=1, plan=plan, state=state, run_row=row,
                     changes=report.git_changes(work / "game", "t3/main", f"adw/{run_id}/_base"), shots=shots,
                     build={"passed": True, "commit": gate_result.get("commit", "")}, dashboard=None, gate=gate_result,
                     alerts=["리허설: ADW 런타임과 모델 호출 없이 점검용 프로그램으로 실행한 결과입니다. 게임이 아닙니다."],
                     window_end=None)
(out / "0001-rehearsal.md").write_text(text, encoding="utf-8")
print("gate passed:", gate_result["passed"], "| pictures:", [s.get("png") and Path(s["png"]).name for s in shots])
if verify.exists():
    v = json.loads(verify.read_text(encoding="utf-8"))
    for platform in ("linux", "windows", "macos"):
        print(f"  {platform}: passed={v[platform]['passed']} executed={v[platform].get('executed')} {v[platform].get('architectures')}")
PYEOF
echo "== rehearsal done: $WORK/report/0001-rehearsal.md"

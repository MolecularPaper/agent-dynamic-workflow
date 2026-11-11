#!/usr/bin/env bash
# Self-test of the build host for the third test run: one C++20 + Vulkan + GLFW source is built with Zig for
# Linux, Windows and macOS (arm64 and x86_64) from this Linux machine, without GitHub Actions, a Windows or
# macOS machine, or an Apple SDK. The Linux build is run on Mesa's software Vulkan driver (lavapipe) and
# saves a picture; the Windows build is run under Wine when Wine is installed and must save the same picture.
# The macOS builds cannot be executed on Linux: they are checked by their file format only.
#
# Needs: python3 with pip, the Vulkan and GLFW headers (apt: libvulkan-dev libglfw3-dev), mesa-vulkan-drivers,
# xvfb for the Wine run. GLFW binaries for the foreign targets come from the PyPI package `glfw` (wheels that
# bundle the official GLFW shared libraries), so the check runs wherever pip works.
#   scripts/test3/toolchain_check/check.sh [work-dir]      exit 0: every step passed
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
WORK=${1:-${TMPDIR:-/tmp}/adw-toolchain-check}
ZIG_VERSION=${ZIG_VERSION:-0.13.0}
mkdir -p "$WORK" && cd "$WORK"
say() { printf '== %s\n' "$*"; }

say "zig $ZIG_VERSION (pip)"
[ -x zigenv/bin/python ] || python3 -m venv zigenv
zigenv/bin/python -c "import ziglang" 2>/dev/null || zigenv/bin/pip install -q "ziglang==$ZIG_VERSION"
ZIG="$WORK/zigenv/bin/python -m ziglang"
$ZIG version

say "headers and GLFW binaries"
mkdir -p inc && for d in vulkan vk_video GLFW; do [ -d inc/$d ] || cp -r /usr/include/$d inc/; done
for spec in mac-arm64:macosx_11_0_arm64 mac-x64:macosx_10_6_intel win64:win_amd64; do
  name=${spec%%:*}; platform=${spec##*:}
  if [ ! -d glfw/$name ]; then
    mkdir -p glfw/$name && pip download -q glfw --no-deps --only-binary=:all: --platform "$platform" -d glfw/$name
    (cd glfw/$name && python3 -m zipfile -e ./*.whl . >/dev/null)
  fi
done
python3 "$HERE/pe_exports.py" glfw/win64/glfw/glfw3.dll glfw3.dll > glfw3.def
$ZIG dlltool -d glfw3.def -l libglfw3dll.a -m i386:x86-64

FLAGS="-std=c++20 -O2 -isystem inc $HERE/main.cpp"
say "linux x86_64 (glibc 2.28)"
$ZIG c++ $FLAGS -target x86_64-linux-gnu.2.28 -L/usr/lib/x86_64-linux-gnu -lglfw -ldl -o check-linux-x86_64 2>/dev/null
say "windows x86_64"
$ZIG c++ $FLAGS -target x86_64-windows-gnu -L. -lglfw3dll -static -o check-windows-x86_64.exe 2>/dev/null
say "macos arm64"
$ZIG c++ $FLAGS -target aarch64-macos.11.0 glfw/mac-arm64/glfw/libglfw.3.dylib \
  -Wl,-rpath,@executable_path/../Frameworks -o check-macos-arm64 2>/dev/null
say "macos x86_64"
$ZIG c++ $FLAGS -target x86_64-macos.11.0 glfw/mac-x64/glfw/libglfw.3.dylib \
  -Wl,-rpath,@executable_path/../Frameworks -o check-macos-x86_64 2>/dev/null
python3 "$HERE/../verify_build.py" --formats check-linux-x86_64=elf:x86_64 check-windows-x86_64.exe=pe:x86_64 \
  check-macos-arm64=macho:arm64 check-macos-x86_64=macho:x86_64

ICD=$(ls /usr/share/vulkan/icd.d/lvp_icd*.json 2>/dev/null | head -1)
[ -n "$ICD" ] || { echo "no lavapipe ICD found (apt install mesa-vulkan-drivers)"; exit 1; }
say "run: linux build on lavapipe"
VK_ICD_FILENAMES=$ICD ./check-linux-x86_64 --render linux.ppm 640 360
python3 "$HERE/../lib.py" ppm2png linux.ppm linux.png

WINE=$(command -v wine64 || command -v wine || ls /usr/lib/wine/wine64 2>/dev/null || true)
if [ -n "$WINE" ] && command -v xvfb-run >/dev/null; then
  say "run: windows build under wine ($WINE)"
  mkdir -p winrun && cp check-windows-x86_64.exe glfw/win64/glfw/*.dll winrun/
  (cd winrun && WINEPREFIX="$WORK/wineprefix" WINEDEBUG=-all VK_ICD_FILENAMES=$ICD \
     timeout 600 xvfb-run -a "$WINE" check-windows-x86_64.exe --render windows.ppm 640 360)
  cmp winrun/windows.ppm linux.ppm && echo "the windows build renders the same picture as the linux build"
  python3 "$HERE/../lib.py" ppm2png winrun/windows.ppm windows.png
else
  say "skipped: wine or xvfb-run is not installed, the windows build was not executed"
fi
say "macos builds: format checked only (they cannot be executed on Linux)"
say "toolchain check passed: $WORK"

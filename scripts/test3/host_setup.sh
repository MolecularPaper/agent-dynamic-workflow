#!/usr/bin/env bash
# ADW 3차 테스트: 테스트 호스트(Ubuntu 22.04/24.04, x86_64 또는 arm64)를 한 번에 준비한다. 멱등이다.
#
#   export GAME_REPO_URL=git@github.com:<owner>/<game-repo>.git      # 호스트에 등록한 배포 키(쓰기 권한)로 접근
#   bash scripts/test3/host_setup.sh
#
# 하는 일
#   1. 시스템 패키지: 빌드 도구(cmake, ninja, g++), Vulkan 소프트웨어 드라이버(lavapipe)와 헤더, 셰이더 컴파일러,
#      가상 디스플레이(xvfb), Windows 빌드 실행 확인용 Wine(선택, WITH_WINE=0 으로 생략)
#   2. ADW: 이 저장소에서 uv sync (gemini·claude-code extra 포함)
#   3. 게임 도구용 venv($T3_HOME/venv): ziglang(교차 컴파일러), cmake, pyyaml, playwright(대시보드 캡처, 선택)
#   4. 툴체인 자체 점검(toolchain_check/check.sh): Linux·Windows·macOS 대상 빌드와 실행 확인
#   5. 게임 저장소 clone, 3차 테스트 기준 브랜치가 없으면 시드 생성(seed_repo.py)
#   6. systemd 사용자 유닛: adw-serve.service(상시 구동, 실패 시 재시작), adw-watchdog.timer(30분마다 tick)
#      systemd 를 쓸 수 없는 환경이면 crontab 한 줄을 출력한다.
#
# 이 스크립트가 하지 않는 일(사람이 한 번 해야 하는 것)
#   - Claude Code 로그인: `claude setup-token` 으로 만든 토큰을 $T3_HOME/env 에 CLAUDE_CODE_OAUTH_TOKEN=... 로 적는다.
#   - 다른 프로바이더 키(GEMINI_API_KEY 등)도 같은 파일에 적는다. 파일 권한은 600 이어야 한다.
#   - 게임 저장소 쓰기 권한: 호스트의 SSH 공개 키를 저장소의 배포 키(쓰기 허용)로 등록한다.
set -euo pipefail
ADW_REPO=$(cd "$(dirname "$0")/../.." && pwd)
T3_HOME=${T3_HOME:-$HOME/adw-test3}
WITH_WINE=${WITH_WINE:-1}
WITH_BROWSER=${WITH_BROWSER:-1}
mkdir -p "$T3_HOME"
say() { printf '\n== %s\n' "$*"; }

say "1/6 system packages"
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"
PKGS="git curl ca-certificates build-essential cmake ninja-build python3 python3-venv python3-pip pkg-config \
libvulkan-dev mesa-vulkan-drivers vulkan-tools glslang-tools libglfw3-dev xvfb xauth unzip zip \
libx11-dev libxrandr-dev libxinerama-dev libxcursor-dev libxi-dev libxkbcommon-dev libwayland-dev wayland-protocols"
[ "$WITH_WINE" = "1" ] && [ "$(uname -m)" = "x86_64" ] && PKGS="$PKGS wine64"
$SUDO apt-get update -qq
DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y -qq --no-install-recommends $PKGS
command -v uv >/dev/null || { curl -LsSf https://astral.sh/uv/install.sh | sh; export PATH="$HOME/.local/bin:$PATH"; }
command -v claude >/dev/null || echo "note: the Claude Code CLI is not installed yet (https://code.claude.com/docs/en/setup); install it before starting the runtime"

say "2/6 ADW ($ADW_REPO)"
(cd "$ADW_REPO" && uv sync --frozen --inexact --extra gemini --extra claude-code -q)
"$ADW_REPO/.venv/bin/adw" --help >/dev/null

say "3/6 tool venv ($T3_HOME/venv)"
[ -x "$T3_HOME/venv/bin/python" ] || python3 -m venv "$T3_HOME/venv"
"$T3_HOME/venv/bin/pip" install -q --upgrade pip
"$T3_HOME/venv/bin/pip" install -q "ziglang==0.13.0" pyyaml
if [ "$WITH_BROWSER" = "1" ]; then
  "$T3_HOME/venv/bin/pip" install -q playwright && "$T3_HOME/venv/bin/playwright" install --with-deps chromium >/dev/null 2>&1 \
    || echo "note: no headless browser; progress reports will carry game pictures only"
fi

say "4/6 toolchain self-test"
PATH="$T3_HOME/venv/bin:$PATH" bash "$ADW_REPO/scripts/test3/toolchain_check/check.sh" "$T3_HOME/toolchain-check"

say "5/6 game repository"
: "${GAME_REPO_URL:?set GAME_REPO_URL to the game repository (a URL this host can push to)}"
[ -d "$T3_HOME/game/.git" ] || git clone -q "$GAME_REPO_URL" "$T3_HOME/game"
git -C "$T3_HOME/game" config user.name "adw-runtime"
git -C "$T3_HOME/game" config user.email "adw-runtime@users.noreply.github.com"
BASE=$("$T3_HOME/venv/bin/python" -c "import yaml,sys; print(yaml.safe_load(open(sys.argv[1]))['base_branch'])" "$ADW_REPO/scripts/test3/milestones.yaml")
if git -C "$T3_HOME/game" ls-remote --exit-code --heads origin "$BASE" >/dev/null 2>&1; then
  git -C "$T3_HOME/game" fetch -q origin "$BASE" && git -C "$T3_HOME/game" checkout -q -B "$BASE" "origin/$BASE"
else
  "$T3_HOME/venv/bin/python" "$ADW_REPO/scripts/test3/seed_repo.py" --game "$T3_HOME/game" --branch "$BASE" --push
fi
[ -f "$T3_HOME/env" ] || { umask 077; printf '# KEY=value per line; this file never leaves the host\n# CLAUDE_CODE_OAUTH_TOKEN=\n# GEMINI_API_KEY=\n' >"$T3_HOME/env"; }
chmod 600 "$T3_HOME/env"

say "6/6 services"
UNITS=$HOME/.config/systemd/user
if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  mkdir -p "$UNITS"
  cat >"$UNITS/adw-serve.service" <<UNIT
[Unit]
Description=ADW runtime (third test run)
After=network-online.target

[Service]
Type=forking
PIDFile=$T3_HOME/serve.pid
Environment=T3_HOME=$T3_HOME ADW_REPO=$ADW_REPO
ExecStart=$ADW_REPO/scripts/test3/serve.sh start
ExecStop=$ADW_REPO/scripts/test3/serve.sh stop
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
UNIT
  cat >"$UNITS/adw-watchdog.service" <<UNIT
[Unit]
Description=ADW watchdog tick (third test run)

[Service]
Type=oneshot
Environment=T3_HOME=$T3_HOME ADW_REPO=$ADW_REPO PATH=$T3_HOME/venv/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$T3_HOME/venv/bin/python $ADW_REPO/scripts/test3/watchdog.py
UNIT
  cat >"$UNITS/adw-watchdog.timer" <<UNIT
[Unit]
Description=ADW watchdog every 30 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=30min
Persistent=true

[Install]
WantedBy=timers.target
UNIT
  systemctl --user daemon-reload
  loginctl enable-linger "$(id -un)" >/dev/null 2>&1 || echo "note: run 'sudo loginctl enable-linger $(id -un)' so the units keep running after logout"
  echo "units installed. After the login token is in $T3_HOME/env:"
  echo "  systemctl --user enable --now adw-serve.service adw-watchdog.timer"
else
  echo "systemd user units are not available here. Add this line with 'crontab -e':"
  echo "  */30 * * * * T3_HOME=$T3_HOME PATH=$T3_HOME/venv/bin:\$PATH $T3_HOME/venv/bin/python $ADW_REPO/scripts/test3/watchdog.py >>$T3_HOME/watchdog/cron.log 2>&1"
fi
say "host is ready: $T3_HOME"

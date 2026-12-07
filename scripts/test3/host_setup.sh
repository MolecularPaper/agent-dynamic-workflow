#!/usr/bin/env bash
# ADW 3차 테스트: 테스트 호스트(Ubuntu 22.04/24.04, x86_64 또는 arm64)를 한 번에 준비한다. 멱등이다.
#
#   export GAME_REPO_URL=https://github.com/<owner>/<game-repo>.git   # 이 호스트가 push 할 수 있는 URL
#   bash scripts/test3/host_setup.sh
#
# 하는 일
#   1. 전제 확인과 시스템 패키지: git 2.38 이상(없으면 여기서 멈춘다), 빌드 도구, X11 개발 헤더, Vulkan 소프트웨어
#      드라이버(lavapipe)와 셰이더 컴파일러, 가상 디스플레이(xvfb), Windows 빌드 실행 확인용 Wine(선택, WITH_WINE=0 으로 생략)
#   2. ADW: 이 저장소에서 uv sync (gemini·claude-code extra 포함). 호스트에서 구동되는 것은 ADW 런타임이다.
#   3. 게임 도구용 환경($T3_HOME/venv): ziglang(교차 컴파일러), cmake, ninja, pyyaml, playwright(대시보드 캡처)
#      2와 3의 환경은 uv 가 관리하는 Python 3.12 에 연결한다. 첫 시작에서는 두 환경이 /usr/bin/python3 에 연결되어 있다가
#      시스템 기본 Python 이 3.12 에서 3.10 으로 바뀌자 한꺼번에 깨졌다.
#   4. 게임 저장소 clone, 3차 테스트 기준 브랜치가 없으면 시드 생성(seed_repo.py). 게임 저장소는 ADW 가 작업하는
#      대상 프로젝트로 받아 두는 것이다(ADW 가 여기서 worktree 와 브랜치를 만들고 결과를 push 한다).
#   5. systemd 사용자 유닛: adw-serve.service(상시 구동, 실패 시 재시작), adw-watchdog.timer(30분마다 tick)
#      systemd 를 쓸 수 없는 환경이면 crontab 한 줄을 출력한다. 유닛을 켜지는 않는다.
#   6. 사전 점검(preflight.py --rehearsal): 빌드 계약 전체를 이 호스트에서 한 번 수행한다. 통과하지 못하면 이 스크립트는
#      실패로 끝나고, watchdog 도 run 을 시작하지 않는다(milestones.yaml 의 require_preflight).
#
# 이 스크립트가 하지 않는 일(사람이 한 번 해야 하는 것)
#   - sudo 가 필요한 설치: 비밀번호 없이 sudo 를 쓸 수 없으면 필요한 명령을 출력하고 멈춘다.
#   - Claude 로그인: ADW 의 에이전트는 이 호스트의 ADW 프로세스가 내는 모델 호출이므로 호스트에 로그인이 있어야 한다.
#     Claude Code 를 따로 설치할 필요는 없다. 런타임은 claude-agent-sdk(2단계에서 설치)에 들어 있는 CLI 를 쓴다.
#     이 호스트에서 `claude` 로 이미 로그인했다면 그 로그인을 그대로 쓴다. 아니면 `claude setup-token` 으로 만든 값을
#     $T3_HOME/env 에 CLAUDE_CODE_OAUTH_TOKEN=... 로 적는다. 다른 프로바이더 키(GEMINI_API_KEY 등)도 같은 파일에
#     적는다. 파일 권한은 600 이어야 한다.
#   - 게임 저장소 쓰기 권한: `gh auth login --web` 뒤 `gh auth setup-git`, 또는 호스트의 SSH 공개 키를 게임 저장소의
#     deploy key(쓰기 허용)로 등록한다. deploy key 는 저장소 하나에만 쓰이는 SSH 키를 가리키는 GitHub 용어이며,
#     게임을 서버에 배포한다는 뜻이 아니다.
set -euo pipefail
ADW_REPO=$(cd "$(dirname "$0")/../.." && pwd)
T3_HOME=${T3_HOME:-$HOME/adw-test3}
WITH_WINE=${WITH_WINE:-1}
WITH_BROWSER=${WITH_BROWSER:-1}
PYTHON_VERSION=${PYTHON_VERSION:-3.12}
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}   # systemctl --user from a shell without a login session
export PATH="$HOME/.local/bin:$PATH"
mkdir -p "$T3_HOME"
say() { printf '\n== %s\n' "$*"; }

say "1/6 prerequisites and system packages"
PKGS="git curl ca-certificates build-essential python3 pkg-config libvulkan1 libvulkan-dev mesa-vulkan-drivers \
vulkan-tools glslang-tools xvfb xauth unzip zip libx11-dev libxrandr-dev libxinerama-dev libxcursor-dev libxi-dev \
libxext-dev libxkbcommon-dev"
[ "$WITH_WINE" = "1" ] && [ "$(uname -m)" = "x86_64" ] && PKGS="$PKGS wine64"
MISSING=""
for pkg in $PKGS; do dpkg -s "$pkg" >/dev/null 2>&1 || MISSING="$MISSING $pkg"; done
if [ -n "$MISSING" ]; then
  if [ "$(id -u)" -eq 0 ]; then SUDO=""; elif sudo -n true 2>/dev/null; then SUDO="sudo"; else
    echo "these packages are missing and this account cannot use sudo without a password. Run, then start again:"
    echo "  sudo apt-get update && sudo apt-get install -y --no-install-recommends$MISSING"
    exit 1
  fi
  $SUDO apt-get update -qq
  DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y -qq --no-install-recommends $MISSING
fi
# ADW merges with `git merge-tree --write-tree` (git 2.38). Ubuntu 22.04 ships 2.34: the first start on the test
# host ran for an hour before the first merge failed.
GIT_VERSION=$(git --version | sed -E 's/[^0-9]*([0-9]+)\.([0-9]+).*/\1 \2/')
set -- $GIT_VERSION
if [ "$1" -lt 2 ] || { [ "$1" -eq 2 ] && [ "$2" -lt 38 ]; }; then
  echo "$(git --version) is too old: ADW needs git 2.38 or newer. Run, then start again:"
  echo "  sudo add-apt-repository -y ppa:git-core/ppa && sudo apt-get update && sudo apt-get install -y git"
  exit 1
fi
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
# A Python of its own for both environments: /usr/bin/python3 means whatever the system says today.
export UV_PYTHON_PREFERENCE=only-managed
uv python install -q "$PYTHON_VERSION"
PY=$(uv python find "$PYTHON_VERSION")

say "2/6 ADW ($ADW_REPO)"
(cd "$ADW_REPO" && uv sync --frozen --inexact --python "$PY" --extra gemini --extra claude-code -q)
"$ADW_REPO/.venv/bin/adw" --help >/dev/null
# The runtime calls Claude through the CLI that ships inside claude-agent-sdk: no separate Claude Code install.
CLAUDE_CLI=$(ls "$ADW_REPO"/.venv/lib/python*/site-packages/claude_agent_sdk/_bundled/claude 2>/dev/null | head -1 || true)
[ -n "$CLAUDE_CLI" ] || command -v claude >/dev/null \
  || echo "note: this claude-agent-sdk build carries no CLI; install Claude Code (https://code.claude.com/docs/en/setup)"

say "3/6 tool environment ($T3_HOME/venv)"
"$T3_HOME/venv/bin/python" -c "import sys" 2>/dev/null || { rm -rf "$T3_HOME/venv"; uv venv -q --python "$PY" "$T3_HOME/venv"; }
VIRTUAL_ENV="$T3_HOME/venv" uv pip install -q "ziglang==0.13.0" pyyaml cmake ninja
if [ "$WITH_BROWSER" = "1" ]; then
  VIRTUAL_ENV="$T3_HOME/venv" uv pip install -q playwright
  "$T3_HOME/venv/bin/playwright" install chromium-headless-shell >/dev/null 2>&1 || echo "note: the headless browser was not downloaded"
  # its system libraries need sudo: the preflight says so when they are missing
fi

say "4/6 game repository"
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

say "5/6 services"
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
Environment=T3_HOME=$T3_HOME ADW_REPO=$ADW_REPO ADW_SERVE_UNIT=1 PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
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
Environment=T3_HOME=$T3_HOME ADW_REPO=$ADW_REPO PATH=$T3_HOME/venv/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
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
  [ -z "$CLAUDE_CLI" ] || echo "login token (if you have none yet): $CLAUDE_CLI setup-token"
  START="systemctl --user enable --now adw-serve.service adw-watchdog.timer"
else
  START="crontab -e   # add: */30 * * * * T3_HOME=$T3_HOME PATH=$T3_HOME/venv/bin:\$PATH $T3_HOME/venv/bin/python $ADW_REPO/scripts/test3/watchdog.py >>$T3_HOME/watchdog/cron.log 2>&1"
  echo "systemd user units are not available here: the watchdog runs from crontab"
fi

say "6/6 preflight (the build contract is carried out once on this host)"
if T3_HOME="$T3_HOME" PATH="$T3_HOME/venv/bin:$PATH" "$T3_HOME/venv/bin/python" "$ADW_REPO/scripts/test3/preflight.py" --rehearsal; then
  say "host is ready: $T3_HOME"
  echo "start the test:  $START"
else
  say "this host is NOT ready: do what the failed checks ask for, then run this script again"
  echo "nothing was started, and the watchdog starts no run until the preflight passes"
  exit 1
fi

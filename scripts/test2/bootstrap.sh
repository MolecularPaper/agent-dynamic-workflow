#!/usr/bin/env bash
# ADW 2차 테스트: 게임 저장소를 준비하고 ADW 서빙 프로세스(adw serve --dashboard)를 띄운다.
# 멱등: 이미 떠 있으면 아무것도 하지 않는다. watchdog.py가 프로세스가 죽었을 때 다시 호출한다.
#
# 환경 변수:
#   ADW_REPO      ADW 저장소 경로(기본: 이 스크립트의 저장소)   GAME_REPO_URL  게임 저장소 URL(필수, 첫 실행)
#   TEST2_HOME    작업 디렉터리(기본 ~/adw-test2)                 ADW_HOME       ADW 홈(기본 ~/.adw)
set -euo pipefail
ADW_REPO=${ADW_REPO:-$(cd "$(dirname "$0")/../.." && pwd)}
TEST2_HOME=${TEST2_HOME:-$HOME/adw-test2}
export ADW_HOME=${ADW_HOME:-$HOME/.adw}
GAME_DIR=$TEST2_HOME/adw-autofactory
VENV=$TEST2_HOME/venv
LOGS=$ADW_HOME/logs
PIDFILE=$TEST2_HOME/serve.pid
mkdir -p "$TEST2_HOME" "$LOGS"

if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "adw serve already running (pid $(cat "$PIDFILE"))"; exit 0
fi

# 1. 게임 저장소: 없으면 clone(원장 미러 복원은 adw serve 시작 시 자동)
if [ ! -d "$GAME_DIR/.git" ]; then
  : "${GAME_REPO_URL:?GAME_REPO_URL is required for the first run}"
  git clone -q "$GAME_REPO_URL" "$GAME_DIR"
fi
git -C "$GAME_DIR" config user.name "adw-runtime" >/dev/null
git -C "$GAME_DIR" config user.email "adw-runtime@users.noreply.github.com" >/dev/null

# 2. 게임용 venv: Worker 명령(python, pytest, ruff, pyinstaller)이 PATH에서 먼저 찾는 인터프리터
if [ ! -x "$VENV/bin/python" ]; then
  python3.11 -m venv "$VENV" 2>/dev/null || python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip
  "$VENV/bin/pip" install -q pygame numpy pillow pytest ruff pyinstaller pyyaml
fi

# 3. ADW: uv sync(gemini·claude-code extra 포함)를 한 번 보장하고, ADW venv의 adw를 게임 venv PATH 앞에서 실행
(cd "$ADW_REPO" && uv sync --frozen --extra gemini --extra claude-code -q)
ADW_BIN=$ADW_REPO/.venv/bin/adw
[ -x "$ADW_BIN" ] || { echo "adw not found at $ADW_BIN"; exit 1; }
[ -f "$GAME_DIR/.adw/config.yaml" ] || "$ADW_BIN" init -C "$GAME_DIR"

# 4. 서빙 프로세스: 저장소 밖의 cwd에서, 로그는 파일로
cd "$TEST2_HOME"
PATH="$VENV/bin:$PATH" nohup "$ADW_BIN" serve --dashboard -C "$GAME_DIR" >>"$LOGS/serve.out" 2>&1 &
echo $! >"$PIDFILE"
sleep 3
kill -0 "$(cat "$PIDFILE")" && echo "adw serve started (pid $(cat "$PIDFILE")), dashboard http://127.0.0.1:8765/"

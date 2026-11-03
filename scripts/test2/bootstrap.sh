#!/usr/bin/env bash
# ADW 2차 테스트: 게임 저장소를 준비하고 ADW 서빙 프로세스(adw serve --dashboard)를 띄운다.
# 멱등: 이미 떠 있으면 아무것도 하지 않는다. watchdog.py가 프로세스가 죽었을 때 다시 호출한다.
#
# 환경 변수:
#   ADW_REPO      ADW 저장소 경로(기본: 이 스크립트의 저장소)   GAME_REPO_URL  게임 저장소 URL(필수, 첫 실행)
#   TEST2_HOME    작업 디렉터리(기본 ~/adw-test2)                 ADW_HOME       ADW 홈(기본 ~/.adw)
#   FORCE_RESTART=1  살아 있는 서빙 프로세스를 멈추고 다시 띄운다(watchdog이 API 오류가 이어질 때 쓴다)
set -euo pipefail
ADW_REPO=${ADW_REPO:-$(cd "$(dirname "$0")/../.." && pwd)}
TEST2_HOME=${TEST2_HOME:-$HOME/adw-test2}
export ADW_HOME=${ADW_HOME:-$HOME/.adw}
GAME_DIR=$TEST2_HOME/adw-autofactory
VENV=$TEST2_HOME/venv
LOGS=$ADW_HOME/logs
PIDFILE=$TEST2_HOME/serve.pid
mkdir -p "$TEST2_HOME" "$LOGS"

pid_is_adw() {  # a pid from the file that now belongs to another program (pid reuse) is not our process.
  # Match the serve command line itself: every path of this test ($TEST2_HOME, $ADW_HOME, the game repository)
  # contains "adw", so a bare substring would also accept the Workers' pytest, git and collect.py.
  [ -r "/proc/$1/cmdline" ] && tr '\0' ' ' <"/proc/$1/cmdline" | grep -q 'bin/adw serve'
}
if [ -f "$PIDFILE" ]; then
  PID=$(cat "$PIDFILE")
  if kill -0 "$PID" 2>/dev/null && pid_is_adw "$PID"; then
    if [ "${FORCE_RESTART:-0}" = "1" ]; then
      echo "stopping adw serve (pid $PID) for a forced restart"
      kill "$PID" 2>/dev/null || true
      for _ in $(seq 1 30); do kill -0 "$PID" 2>/dev/null || break; sleep 1; done
      kill -0 "$PID" 2>/dev/null && kill -9 "$PID" 2>/dev/null
      rm -f "$PIDFILE"
    else
      echo "adw serve already running (pid $PID)"; exit 0
    fi
  else
    rm -f "$PIDFILE"  # stale: the process is gone or the pid was reused
  fi
fi

# 1. 게임 저장소: 없으면 clone(원장 미러 복원은 adw serve 시작 시 자동)
if [ ! -d "$GAME_DIR/.git" ]; then
  : "${GAME_REPO_URL:?GAME_REPO_URL is required for the first run}"
  git clone -q "$GAME_REPO_URL" "$GAME_DIR"
fi
git -C "$GAME_DIR" config user.name "adw-runtime" >/dev/null
git -C "$GAME_DIR" config user.email "adw-runtime@users.noreply.github.com" >/dev/null
# The runtime reads .adw/config.yaml and .adw/models.yaml from this checkout when it starts (not from
# origin/main, which is only the base of the work branches), so a checkout left at the clone-time commit runs
# with stale settings and catalog. Fast-forward main before every start. No clean-tree precondition: the runtime
# itself rewrites .adw/config.yaml here when settings are saved from the dashboard, and `adw models sync` rewrites
# .adw/models.yaml, so a tree-wide check would switch the pull off for good after one save; `pull --ff-only`
# already refuses to overwrite a locally modified file it would update. Every skipped or failed pull is said out
# loud, because the watchdog log keeps only the last lines of this output.
if [ "$(git -C "$GAME_DIR" symbolic-ref --short -q HEAD)" = "main" ]; then
  GIT_TERMINAL_PROMPT=0 git -C "$GAME_DIR" pull --ff-only --quiet origin main \
    || echo "warning: could not fast-forward $GAME_DIR to origin/main; starting on $(git -C "$GAME_DIR" rev-parse --short HEAD)"
else
  echo "warning: $GAME_DIR is not on main; starting on $(git -C "$GAME_DIR" rev-parse --short HEAD) with the config it has"
fi

# 2. 게임용 venv: Worker 명령(python, pytest, ruff, pyinstaller)이 PATH에서 먼저 찾는 인터프리터.
#    조건은 설치 완료 표식이다: `bin/python`은 venv 생성 직후 생기므로, pip 단계가 실패하거나(set -e)
#    watchdog의 BOOTSTRAP_TIMEOUT에 bash가 죽어 중단되면 인터프리터 존재만으로는 다음 실행이 설치를 건너뛴다.
if [ ! -f "$VENV/.provisioned" ]; then
  # An existing interpreter is reused only when pip came with it: `python -m venv` writes bin/python before
  # ensurepip, so a creation interrupted in between would otherwise make every later bootstrap die on a missing
  # bin/pip (set -e) before it reaches `adw serve`. Re-running venv on the directory repairs that.
  { [ -x "$VENV/bin/python" ] && [ -x "$VENV/bin/pip" ]; } || python3.11 -m venv "$VENV" 2>/dev/null || python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip
  "$VENV/bin/pip" install -q pygame numpy pillow pytest ruff pyinstaller pyyaml
  touch "$VENV/.provisioned"
fi

# 3. ADW: uv sync(gemini·claude-code extra 포함)를 한 번 보장하고, ADW venv의 adw를 게임 venv PATH 앞에서 실행.
#    --inexact: 같은 venv로 테스트도 돌리는 개발 환경에서 dev·browser extra를 지우지 않는다(지우면 `uv run pytest`가
#    venv 밖의 pytest로 떨어져 adw 모듈을 찾지 못한다). 운영 전용 venv에서는 차이가 없다.
(cd "$ADW_REPO" && uv sync --frozen --inexact --extra gemini --extra claude-code -q)
ADW_BIN=$ADW_REPO/.venv/bin/adw
[ -x "$ADW_BIN" ] || { echo "adw not found at $ADW_BIN"; exit 1; }
[ -f "$GAME_DIR/.adw/config.yaml" ] || "$ADW_BIN" init -C "$GAME_DIR"

# 4. 서빙 프로세스: 저장소 밖의 cwd에서, 로그는 파일로
cd "$TEST2_HOME"
PATH="$VENV/bin:$PATH" nohup "$ADW_BIN" serve --dashboard -C "$GAME_DIR" >>"$LOGS/serve.out" 2>&1 &
echo $! >"$PIDFILE"
sleep 3
kill -0 "$(cat "$PIDFILE")" && echo "adw serve started (pid $(cat "$PIDFILE")), dashboard http://127.0.0.1:8765/"

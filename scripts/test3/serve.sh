#!/usr/bin/env bash
# ADW 3차 테스트: 서빙 프로세스(adw serve --dashboard)를 시작·중지·확인한다. 멱등이다.
#   serve.sh start | stop | restart | status
# systemd 유닛(host_setup.sh 가 설치)과 watchdog.py 가 같은 스크립트를 쓴다.
#
# 환경 변수: T3_HOME(기본 ~/adw-test3), ADW_REPO(기본 이 스크립트의 저장소), ADW_HOME(기본 $T3_HOME/adw-home)
# 비밀 값은 $T3_HOME/env 파일(권한 600, KEY=value 줄)에서 읽는다. 저장소나 로그에 쓰지 않는다.
set -euo pipefail
ADW_REPO=${ADW_REPO:-$(cd "$(dirname "$0")/../.." && pwd)}
T3_HOME=${T3_HOME:-$HOME/adw-test3}
export ADW_HOME=${ADW_HOME:-$T3_HOME/adw-home}
GAME_DIR=$T3_HOME/game
VENV=$T3_HOME/venv
PIDFILE=$T3_HOME/serve.pid
LOGS=$ADW_HOME/logs
ADW_BIN=$ADW_REPO/.venv/bin/adw
UNIT=adw-serve.service
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
mkdir -p "$LOGS"

# Where host_setup.sh installed the systemd unit, the runtime belongs to that unit: started from anywhere else
# (the watchdog's own service, a shell) it would live in the caller's control group and be killed with it.
# The unit runs this script with ADW_SERVE_UNIT set, which is the one caller that starts the process itself.
through_unit() {
  [ -z "${ADW_SERVE_UNIT:-}" ] && command -v systemctl >/dev/null 2>&1 && systemctl --user cat "$UNIT" >/dev/null 2>&1
}

running_pid() {  # the pid in the file, only while it is still this serve (a reused pid is not ours)
  [ -f "$PIDFILE" ] || return 1
  local pid; pid=$(cat "$PIDFILE")
  kill -0 "$pid" 2>/dev/null && tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -q 'bin/adw serve' && echo "$pid"
}

start() {
  if pid=$(running_pid); then echo "adw serve already running (pid $pid)"; return 0; fi
  if through_unit; then
    systemctl --user reset-failed "$UNIT" 2>/dev/null || true
    systemctl --user start "$UNIT" && echo "adw serve started through $UNIT"
    return
  fi
  rm -f "$PIDFILE"
  [ -x "$ADW_BIN" ] || { echo "adw not found at $ADW_BIN (run host_setup.sh)"; exit 1; }
  [ -d "$GAME_DIR/.git" ] || { echo "no game clone at $GAME_DIR (run host_setup.sh)"; exit 1; }
  if [ -f "$T3_HOME/env" ]; then set -a; . "$T3_HOME/env"; set +a; fi
  # The runtime reads .adw/config.yaml and the model catalog from this checkout: keep it on the base branch head.
  BASE=$(git -C "$GAME_DIR" symbolic-ref --short -q HEAD || true)
  if [ -n "$BASE" ]; then
    GIT_TERMINAL_PROMPT=0 git -C "$GAME_DIR" pull --ff-only --quiet origin "$BASE" \
      || echo "warning: could not fast-forward $GAME_DIR to origin/$BASE; starting on $(git -C "$GAME_DIR" rev-parse --short HEAD)"
  fi
  cd "$T3_HOME"
  # Software Vulkan for the Workers' and the checks' off-screen pictures on a host without a GPU.
  ICD=$(ls /usr/share/vulkan/icd.d/lvp_icd*.json 2>/dev/null | head -1 || true)
  PATH="$VENV/bin:$PATH" VK_ICD_FILENAMES=${VK_ICD_FILENAMES:-$ICD} \
    nohup "$ADW_BIN" serve --dashboard -C "$GAME_DIR" >>"$LOGS/serve.out" 2>&1 &
  echo $! >"$PIDFILE"
  sleep 3
  kill -0 "$(cat "$PIDFILE")" && echo "adw serve started (pid $(cat "$PIDFILE")), dashboard http://127.0.0.1:8765/"
}

stop() {
  if through_unit; then
    systemctl --user stop "$UNIT" && echo "adw serve stopped through $UNIT"
    return
  fi
  if pid=$(running_pid); then
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
    echo "adw serve stopped (pid $pid)"
  else
    echo "adw serve is not running"
  fi
  rm -f "$PIDFILE"
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) if pid=$(running_pid); then echo "running (pid $pid)"; else echo "not running"; exit 3; fi ;;
  *) echo "usage: serve.sh start|stop|restart|status"; exit 2 ;;
esac

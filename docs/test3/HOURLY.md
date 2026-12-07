# 3차 테스트: 매시간 점검

사용자 지시(2026-11-18): "1시간마다 문제 있나 파악. 있을 경우 일시정지, 수정 및 재개. (내가 승인 안 해도 자동으로)"

운영자 세션이 한 시간마다 이 문서의 순서로 점검한다. 문제가 있으면 사용자의 승인을 기다리지 않고 멈추고, 고치고,
다시 움직인다. 한 일은 `docs/test3/OPSLOG.md` 에 적고 사용자에게 보고한다.

## 1. 점검

```sh
cd ~/agent-dynamic-workflow
T3_HOME=~/adw-test3 ~/adw-test3/venv/bin/python scripts/test3/health.py
```

마지막 줄이 판정이다.

| 판정 | 할 일 |
|---|---|
| `VERDICT: OK` | 2절(결과물 확인)을 하고, 이상이 없으면 사용자에게 두세 줄로 상태만 알린다 |
| `VERDICT: PROBLEM <코드>` | 3절부터 한다 |
| `VERDICT: FINISHED` | 테스트가 끝났다. 예약을 지우고(CronDelete) 최종 정리를 한다 |

## 2. 결과물 확인

스크립트는 run 이 움직이는지만 본다. 조직이 만든 것이 맞는지는 운영자가 본다.

- 지난 점검 뒤에 새 진행 보고가 생겼으면 `~/adw-test3/watchdog/reports/img/` 의 게임 화면(`NNNN-start.png` 등)을
  직접 열어 본다. 화면이 마일스톤의 설명과 다르면 문제다.
- 보고의 5절(병합 게이트 결과)과 "확인이 필요한 사항"을 읽는다.
- 병합 게이트의 마지막 단계("화면 확인", `scripts/test3/look.py`)는 모델이 그림을 보고 `milestones.yaml` 의 화면 기준과
  대조한다. 불합격이면 보완 run 이 모델이 본 것을 지시로 받는다. 운영자가 할 일은 없다. 판정이 틀렸다고 보이면
  (올바른 화면을 불합격시키거나 깨진 화면을 통과시키면) 그것이 문제다. `gate-tree/build/look.json` 에 판정 근거가 있다.
- 종료 코드 75("판정 보류")는 모델을 호출하지 못한 것이다. watchdog 이 다음 tick 에 다시 검사한다. 여러 tick 동안
  계속되면 로그인과 사용량 한도를 확인한다.

## 3. 원인 파악

| 코드 | 먼저 볼 곳 |
|---|---|
| `blocked`, `dead-letters` | `curl -s 127.0.0.1:8765/api/runs/<run>` 의 `dead_letter_rows`. 그 에이전트의 기록 `~/adw-test3/adw-home/traces/adw-autofactory/<run>/<에이전트>.jsonl` |
| `runtime-down` | `systemctl --user status adw-serve.service`, `~/adw-test3/adw-home/logs/serve.out` |
| `watchdog-down` | `journalctl --user -u adw-watchdog.service -n 50`, `~/adw-test3/watchdog/watchdog.log` |
| `env` | `scripts/test3/preflight.py --no-model-call` |
| `silent` | 처리 중인 에이전트의 기록 마지막 줄. 한 턴이 한 시간짜리 빌드를 돌릴 수 있다. 빌드 프로세스가 살아 있으면 문제가 아니다 |
| `errors-rising` | run 의 메시지 가운데 최근 `ERROR` |
| `budget-wait` | watchdog 로그의 `budget question`. 유료 API 지출 상한에 걸렸는지 본다 |
| `question` | 대시보드의 열린 질문. 운영자가 답할 수 있으면 `/api/runs/<run>/answer` 로 답한다 |
| `mirror`, `report-push` | 게임 저장소에 대한 쓰기 권한과 네트워크 |
| `paused` | 지난 점검에서 시작한 수정이 끝나지 않았다. `OPSLOG.md` 의 마지막 개입을 읽고 이어서 끝낸 뒤 재개한다 |
| (판정은 OK) `사용량 한도 대기` | Claude 구독의 한도다. 프로바이더가 알려 준 시각에 스스로 재개한다. 사용자가 한도를 다시 설정했다고 하면 아래 명령으로 정지를 푼다. 한도가 남아 있으면 다음 턴에서 다시 정지한다 |
| `alert` | 최신 진행 보고의 "확인이 필요한 사항" |

systemd 명령은 `export XDG_RUNTIME_DIR=/run/user/$(id -u)` 뒤에 실행한다.

사용량 한도 정지를 프로바이더가 알려 준 시각보다 먼저 푸는 명령(사용자가 한도를 다시 설정했을 때만):

```sh
curl -s -X POST -H 'Content-Type: application/json' -d '{"lift_usage_limit": true}' \
  http://127.0.0.1:8765/api/runs/<run>/resume
```

운영자 세션도 같은 구독의 한도를 쓴다. 한도에 닿으면 매시간 점검도 멈춘다. 그 사이에는 watchdog 만 돈다.

## 4. 일시정지, 수정, 재개

```sh
W="~/adw-test3/venv/bin/python scripts/test3/watchdog.py"
T3_HOME=~/adw-test3 PATH=~/adw-test3/venv/bin:$PATH $W --pause "사유"                  # 런타임을 내린다. 조직도 멈춘다
T3_HOME=~/adw-test3 PATH=~/adw-test3/venv/bin:$PATH $W --pause "사유" --keep-running   # 조직은 계속 일한다
T3_HOME=~/adw-test3 PATH=~/adw-test3/venv/bin:$PATH $W --resume                        # 런타임을 올리고 이어 간다
```

- 일시정지 중에는 watchdog 이 run 을 시작하지 않고, 병합 게이트를 돌리지 않고, 병합하지 않는다. 런타임을 다시
  올리지도 않는다. 진행 보고에 일시정지와 사유가 실린다.
- 런타임 코드를 고치는 수정은 `--pause` 로 한다. 게이트나 수락 기준만 고치는 수정은 `--keep-running` 으로 한다.
- 재개한 뒤 `health.py` 를 다시 실행해 run 이 움직이는지 확인한다.

## 5. 고칠 때 지키는 것

- 고치는 대상은 ADW 다(런타임, 운영 도구, 시드, 빌드 계약, 병합 게이트). 조직이 만든 게임 코드는 운영자가 직접
  고치지 않는다. 결함은 드러나야 하고, 조직이 스스로 고칠 수 있게 ADW 쪽을 고친다.
- ADW 코드를 고치면 그 문제를 재현하는 테스트를 붙이고, 호스트에서 전체 테스트를 통과시킨 뒤 반영한다
  (`.venv/bin/python -m pytest -q --ignore=tests/browser -p no:cacheprovider`, 약 5분).
- `dev` 에만 push 한다. PR 을 열지 않는다(Actions 비용).
- 시드 갱신(`seed_repo.py --refresh --push`)은 `t3/main` 에 마일스톤이 병합되기 전까지만 한다.
- 개입은 `OPSLOG.md` 에 "개입 #N" 으로 적는다. 시각, 원인, 고친 것, 남은 문제.

사용자에게 먼저 묻는 것(자동으로 하지 않는다):

- 테스트를 처음부터 다시 시작하는 것(`--restart`, 타이머 초기화)과 테스트 번호를 바꾸는 것.
- 게임 저장소의 `main`, 2차 테스트 브랜치(`adw/*`, `ops/*`)를 바꾸는 것.
- sudo 가 필요한 호스트 변경, 서버의 다른 사용자 서비스에 영향을 주는 일, 비밀 값이 필요한 일.

## 6. 예약

- 예약은 운영자 세션 안에만 있다(CronCreate). 세션이 끝나면 예약도 사라진다. 세션을 다시 시작하면 다시 만든다.
- 반복 예약은 7일 뒤에 만료된다. 만든 날에서 6일이 지난 점검에서 같은 내용으로 새로 만들고 이전 것을 지운다.
- 운영자 세션과 조직은 같은 Max 한도를 쓴다. 점검 한 번은 명령 한두 개와 짧은 보고다.

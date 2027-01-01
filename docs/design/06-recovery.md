# 06. 상태 도출·멱등성·재개·실패 처리

## 1. 상태 도출(`src/domain/work.py`의 `RunView`)

워크플로 상태는 저장하지 않고, 메신저 이력에서 매번 계산한다.

| 질의 | 정의 |
|---|---|
| `latest_state(wi)` | wi의 마지막 상태 이벤트다. `WORK_ORDER`, `TASK`, `SUBMISSION`, 그리고 `scope=work`인 `REVIEW`가 해당한다. |
| `is_approved(wi)` | 마지막 상태 이벤트가 `REVIEW` `APPROVE`인 경우다. |
| `open_for_submission(wi)` | 마지막 상태 이벤트가 `WORK_ORDER`, `TASK`, `REVIEW` `FEEDBACK`/`REJECT` 중 하나인 경우다. 중복 제출을 방지한다. |
| `children(wi)` | wi 하위로 발행된 작업 ID 목록이다. |
| `latest_approved(PLAN, wi)` | 승인된 최신 계획이다. |
| `total_usage()` | 모든 봉투의 `usage` 합계(비용)다. |

- 그 밖의 run 수준 정보는 다음과 같이 도출한다.
  - Director의 작업지시 목록: `DISPATCH_PLAN` 합집합
  - Division 계획: 최신 `DIVISION_PLAN`
  - Team 과제: 최신 `TEAM_PLAN`

## 2. 멱등성

- 처리 완료 표시는 메신저 ack(Discord ✅ 반응)로 한다.
  ack된 메시지는 다시 처리하지 않는다.
- 부작용은 가능한 한 멱등으로 만들었다.
  - `create_branch`: 이미 있으면 유지한다.
  - `ensure_worktree`: 이미 있으면 재사용한다.
  - `merge`: 이미 포함되어 있으면 건너뛴다.
  - `commit_file`: 트리가 같으면 커밋하지 않는다.
- 스케줄러는 발행 여부(`is_issued`)를 확인한 뒤에만 작업지시를 발행한다.

## 3. 재개(`/adw resume`, `Runtime.resume`, 시작 시 자동 재개)

- 자동 재개(`workflow.auto_resume`, 기본 true): 에이전트 실행 방식(`serve`)으로 시작한 데스크톱 프로그램의 `Runtime.start()`가 메신저가 아는 최근 50개 run 중 `DIRECTIVE`가 있고 끝나지 않은(`FINAL_REPORT` 없음) run의 ack되지 않은 메시지를 다시 전달한다(`_auto_resume`).
  이력이 로컬인 메신저(`file`, `memory`; `Messenger.local_history`)에서만 동작한다.
  Discord는 run 하나의 이력 적재가 프로젝트 카테고리의 모든 채널 스캔이므로 자동 재개하지 않고 `/adw resume`을 사용한다.
  그 전에 이력의 `STATUS(kind=usage_limit|retry)` 레코드 중 `resumes_at`이 아직 지나지 않은 것으로 프로바이더 정지를 복원하므로(`_restore_pauses`), 재시작 직후 한도에 걸린 프로바이더를 다시 호출하지 않는다.
  `retry` 레코드는 그 `message_id`의 메시지가 이미 ack되어 있으면(쿨다운이 끝났거나 운영자가 해제해 턴이 성공함) 소진된 것으로 보고 복원하지 않는다.
  같은 메시지가 자동 재개·정지 해제·`/adw resume`에 겹쳐 투입되어도 한 번만 처리한다(`_queued`·`_inflight`).
  프로세스가 중단되어도 run이 멈추지 않는 것은 이 자동 재개와 메시지 이력 파일(02 문서 7절)의 조합이다.
- 프로바이더 쿨다운: 일시 오류 재시도 소진(`ProviderUnavailable`) 시 메시지를 남겨 두고 그 프로바이더를 `retry_backoff_minutes[n-1]`분 정지한 뒤(회차 n은 성공할 때까지 증가) 자동으로 다시 추가한다.
  `Runtime.resume`은 그 run의 retry 쿨다운을 해제하지만, 플랜의 사용량 한도(`usage_limit`)는 프로바이더 기준의 제한 시간이므로 해제하지 않는다.
  정지 해제 시 어떤 run의 재투입이 실패하면(이력 읽기 오류 등) 그 프로바이더를 60초 뒤 다시 시도하도록 타이머와 함께 재설정하고, 해제 시각이 지났는데 타이머가 없는 정지는 메시지 처리 시 만료로 보고 제거한다(영구 보류 없음).
- 수동 진입점: 에이전트 실행 방식의 런타임이 실행 중일 때 `/adw resume run:<id>` 또는 대시보드 실행 화면의 '재전달'(`POST /api/runs/{run}/resume`)을 사용한다(같은 프로세스가 처리).
  런타임이 실행 중이 아니면 데스크톱 프로그램에서 에이전트 실행 방식으로 런타임을 시작한 뒤 재개한다.
- 프로그램 업데이트의 재개: 프로그램 업데이트(09 문서 8절)는 이전 프로세스를 새 프로세스로 교체한다.
  새 프로세스의 `Runtime.start(resume=...)`가 이전 프로세스가 처리하던 run의 ack되지 않은 메시지를 다시 전달한다.
  이전 프로세스는 런타임을 중지하기 전에 `Runtime.unfinished_runs`로 재개할 run의 목록을 수집한다.
  대상은 이 프로세스가 이력을 적재했거나 보류한 메시지가 있는 run 가운데 `DIRECTIVE`가 있고 끝나지 않은 run이다.
  `resume`으로 지정한 run은 메신저의 종류와 `workflow.auto_resume`의 값에 관계없이 재개한다.
  그래서 Discord에서도 운영자가 `/adw resume`을 입력하지 않는다.
  자동 재개가 이미 다시 전달한 run은 `resume`에 있어도 다시 처리하지 않는다.
  업데이트가 턴이 끝나기를 기다리는 동안 런타임은 새 핸들러를 시작하지 않는다(`Runtime.hold`).
  그동안 도착한 메시지와 메일박스에서 기다리던 메시지는 ack되지 않은 채 남는다.
  업데이트가 취소되거나 실패하면 `Runtime.release`가 남은 메시지를 다시 메일박스에 추가한다.
  업데이트가 완료되면 새 프로세스의 재개가 그 메시지를 처리한다.
  진행 중인 핸들러의 수는 `Runtime.busy`가 반환한다.
  검증: `tests/unit/test_runtime_hold.py`가 보류, 해제, 이력이 원격에 있는 메신저에서의 `resume`, 로컬 이력에서 한 번만 재개되는 것을 확인한다.
- 이 프로세스에 이력이 없는 run(`DIRECTIVE`가 없음)의 메시지를 받으면 `Runtime._ensure_loaded`가 처리 전에 이력을 한 번 적재한다.
  run별 락으로 직렬화하여 동시 적재로 메시지 순서가 섞이지 않게 한다.
1. `DiscordMessenger.load_run()`이 프로젝트 카테고리의 채널에서 run에 속한 모든 스레드(활성·보관)의 메시지를 읽어 시간순(snowflake)으로 정렬한다.
   ack 여부는 ✅ 반응으로 복원한다.
   `FileMessenger`는 `<ledger_dir>/<run>.jsonl`을 읽어 같은 결과를 만든다.
2. `RunContext`는 `DIRECTIVE`(기준 브랜치)와 작업용 브랜치의 레지스트리 파일에서 다시 만든다.
3. ack되지 않은 수신 대상 메시지를 원래 순서대로 메일박스에 다시 추가한다.

- 검증: `tests/integration/test_e2e_run.py::test_resume_from_messenger_history`
  - 첫 `TASK` 게시 직후 전달을 중단해 프로세스 중단을 모사한다.
  - 새 `Runtime` 인스턴스가 메신저 이력과 git만으로 run을 완료하는 것을 확인한다.
  - `tests/integration/test_unattended.py`: 같은 이력 디렉터리 위의 새 프로세스가 수동 재개 없이 run을 끝내는 것, 한 프로바이더의 한도 정지 중 다른 프로바이더의 에이전트가 계속 일하는 것, 429가 반복되는 프로바이더가 쿨다운 뒤 스스로 회복하는 것.
    `tests/unit/test_runtime_pauses.py`: 정지 범위·복원·해제.

## 4. 알려진 한계

- 핸들러가 메시지를 게시한 뒤 ack 전에 중단되면 재처리 시 같은 메시지가 중복 게시될 수 있다.
  - 스케줄러와 병합 경로는 `is_issued`/`is_ancestor`로 중복을 흡수한다.
  - LLM 판정 메시지(`REVIEW` 등)는 중복될 수 있다.
  - 이를 완전히 없애려면 게시 전 메시지 ID를 결정적으로 생성하고 중복을 검사해야 한다.
    향후 과제로 둔다.
- Discord의 메시지 보관 정책과 권한 설정에 따라 이력 조회 범위가 제한될 수 있다.
  봇에는 "Read Message History" 권한이 필요하다.
- `memory` 메신저의 메시지 이력은 프로세스의 메모리에만 있다.
  프로그램 업데이트로 프로세스가 교체되면 이력이 사라지므로 run이 재개되지 않는다.
- 업데이트에서 '지금 전환'을 선택하면 진행 중인 턴이 중단된다.
  그 턴이 메시지를 게시한 뒤 ack 전에 중단되었으면 이 목록의 첫 항목(재처리 시 같은 메시지가 중복 게시될 수 있다)과 같은 중복이 발생할 수 있다.

## 5. 컨테이너 교체 후 복구(이력 미러, `src/orchestration/mirror.py`)

디스크가 사라질 수 있는 기기(클라우드 컨테이너)에서 run을 잃지 않기 위한 장치다.
메시지 이력 파일과 로컬 `adw/<run>/...` 브랜치가 run의 상태 전부이므로 둘을 프로젝트의 원격 저장소에 복사한다.

- 설정: `messenger.type: file`과 `messenger.file.mirror.enabled: true`(`branch`, 기본 `adw/ledger`; `interval_seconds`, 기본 300; `push_branches`, 기본 true).
  미러는 `agents/factory.py::build_runtime`이 조립하고 `Runtime.start/stop`이 구동한다.
- 복원(`restore`, 메신저 시작 전): 이력 디렉터리에 run 파일이 하나도 없으면 원격의 미러 브랜치와 `refs/heads/adw/*`를 fetch하고, 미러 브랜치 트리의 `*.jsonl`을 이력 디렉터리에 기록한다.
  run 파일이 있는 디렉터리는 덮어쓰지 않는다.
  원격에 미러가 없으면 아무것도 하지 않는다(오류 아님).
- 동기화(`sync`, 주기적 + `stop()`의 최종 동기화 30초 상한): 임시 인덱스(`GIT_INDEX_FILE`)와 `GIT_WORK_TREE=<ledger_dir>`로 이력 디렉터리를 미러 브랜치에 커밋한다(프로젝트의 작업 트리·인덱스는 건드리지 않음, `.lock` 제외, 내용이 같으면 커밋 없음).
  그다음 `git push --force <remote> refs/heads/adw/*:refs/heads/adw/*`로 미러 브랜치와 run 브랜치를 함께 올린다.
  `REJECT`로 되감긴 run 브랜치가 있어 force가 필요하며, `--prune`은 사용하지 않는다(원격에만 있는 run 브랜치를 지우지 않음).
- 안전장치: `start()`가 remote URL을 기록하고 동기화마다 현재 URL과 비교해 다르면 push하지 않는다(07 문서 1절의 remote 변경 탐지와 같은 이유).
  실패는 예외로 올리지 않고 로그·`Runtime.errors`·`health()["ledger_mirror"]`(대시보드 "이력 미러" 행)에 남긴다.
  같은 오류는 한 번만 보고한다.
- 절차(기기 교체): 새 기기에서 저장소를 clone하고 같은 설정으로 데스크톱 프로그램을 에이전트 실행 방식으로 실행한다(09 문서 9절).
  시작 시 복원 → 자동 재개(3절)가 이어진다.
  운영자가 할 일은 없다.
- 한계: 마지막 동기화 이후 `interval_seconds` 이내의 게시는 잃을 수 있다(그 메시지의 핸들러가 재실행된다, 4절).
  Worker worktree는 미러하지 않으므로 커밋되지 않은 작업은 사라지고, 해당 `TASK`가 마지막 커밋 상태에서 다시 실행된다.
  이력 파일은 압축·정리하지 않는다(run당 파일 하나, 메시지 수에 비례).
- run 삭제: 대시보드에서 삭제한 run(09 문서 7절)의 이력 파일은 다음 동기화의 커밋부터 미러 브랜치에 포함되지 않으며, 이전 커밋에는 남는다.
  삭제한 브랜치의 push 기록은 `LedgerMirror.forget_branches`가 삭제한다.
  원격 저장소의 run 브랜치는 삭제하지 않으므로, 새 기기에서 복원하면 삭제한 run의 브랜치는 다시 받아 오지만 이력 파일이 없어 run 목록에는 나타나지 않는다.
- 검증: `tests/unit/test_ledger_mirror.py`, `tests/integration/test_unattended.py::test_the_mirror_restores_a_run_on_a_fresh_clone`.

## 6. 핸들러 실패 처리와 진단(`src/orchestration/failures.py`, `src/diagnosis.py`)

핸들러가 실패한 메시지는 실패했다는 이유만으로 ack하지 않는다.
보낸 에이전트가 답을 기다리고 있으므로, 실패한 메시지를 ack하면 처리할 메시지가 없는 상태로 run이 멈추기 때문이다.
`FailurePolicy.on_failure`는 실패의 원인을 아래 표의 순서로 판정하여 처리하고, 결과를 `ERROR` 메시지로 사용자에게 게시한다.

| 순서 | 실패의 원인 | 처리 |
|---|---|---|
| 1 | 계정이 프로바이더나 모델을 사용할 수 없다(`ProviderExhausted`) | 그 프로바이더나 모델을 라우팅에서 제외하고 에이전트를 다른 모델로 옮긴 뒤 메시지를 바로 다시 처리한다. 옮길 모델이 없는 에이전트(Management 에이전트, 조건에 맞는 다른 모델이 없는 에이전트)의 메시지는 2번으로 처리한다 |
| 2 | 운영자가 조치해야 해결된다(`Diagnosis.needs_operator`) | 첫 실패에서 자동 재시도를 중단하고 메시지를 배달 실패로 남긴다. `ERROR`의 `payload.diagnosis`에 문제 코드와 값(설치된 버전, 필요한 버전, 모델, 프로바이더)을 기록한다 |
| 3 | 프로바이더의 일시 오류가 재시도 횟수를 넘겼다(`ProviderUnavailable`, `TransientLLMError`) | 프로바이더가 `workflow.failover_after_minutes` 이상의 대기를 요구하면 그 모델(모델을 알 수 없으면 프로바이더)을 그 시각까지 라우팅에서 제외하고 에이전트를 다른 모델로 옮긴다. 대기가 그보다 짧거나 옮길 모델이 없으면 프로바이더를 쿨다운한 뒤 메시지를 자동으로 다시 처리한다(3절) |
| 4 | 그 밖의 원인(턴 한도, 도구 호출 반복, 거부 응답, git 명령 실패, 버그)이다 | `workflow.handler_retry_seconds` 뒤에 다시 시도하며, 시도 횟수는 처음을 포함해 `workflow.max_handler_attempts`회다. 모두 실패하면 Worker는 완료하지 못한 작업을 Leader에게 제출하고(`submit_partial`), 그 밖의 메시지는 배달 실패로 남긴다 |

- 배달 실패(dead letter)는 ack되지 않은 채 남아 있지만 런타임이 스스로 다시 시도하지 않는 메시지다(`RunView.dead_letters`).
  대기 중인 메시지가 배달 실패뿐인 run의 상태는 `blocked`다.
  운영자는 대시보드의 조치 버튼(09 문서 7절의 '문제 진단과 조치'), run 상세의 '재전달', Discord의 `/adw resume`으로 다시 시도한다.
- 2번을 첫 실패에서 중단하는 이유는 운영자가 조치하기 전에는 같은 호출이 같은 오류로 끝나기 때문이다.
  Claude Code 버전이 낮아 모든 호출이 `API Error: 400`으로 끝나는 run이 그 예이며, 이 경우 `max_handler_attempts`회까지 시도해도 결과는 달라지지 않는다.
- 진단된 실패의 `ERROR` 요약은 운영자가 읽는 화면 언어의 문장이다(문제의 제목, 원인, 런타임이 메시지를 처리한 방법).
  요약은 기록할 때의 화면 언어로 작성되며, 그 뒤에 화면 언어를 변경해도 기록된 요약은 변경되지 않는다.
  Discord와 run의 타임라인에 이 요약이 표시된다.
  진단되지 않은 실패의 요약은 오류 원문을 그대로 포함하며, 원문은 두 경우 모두 `payload.error`에 있다.

### 진단

`diagnose`는 예외와 그 원인(`__cause__`, 8단계까지)을 읽어 문제 코드(`src/problems.py`)를 정한다.
명령을 실행하거나 파일을 읽거나 외부 서비스를 호출하지 않는다.

- `SetupError`는 예외를 발생시킨 코드가 지정한 코드(`SetupError.problem`)를 그대로 사용한다.
- 모델 호출의 오류는 프로바이더가 보고한 오류(`LLMError`)의 문구만 Claude Code 오류 참조의 문구와 대조한다(출처: [Claude Code 오류 참조](https://code.claude.com/docs/en/errors), 2026-12-22 확인).
  에이전트가 작업하면서 출력한 문자열은 대조하지 않으므로, 저장소의 파일이나 명령의 출력에 같은 문구가 있어도 문제로 판정하지 않는다.
  턴 한도와 거부 응답(`TurnLimitError`, `RefusalError`)의 문구도 대조하지 않는다.
  두 오류는 모델 호출의 실패가 아니라 에이전트의 턴이 끝난 방식이며, Claude Code 프로바이더는 턴 한도로 끝난 세션의 오류 문구를 세션의 결과에서 만들기 때문에(`claude_code_provider.py`의 `_result_error`) 에이전트가 작성한 문장이 포함될 수 있다.
- 어느 규칙에도 해당하지 않는 실패는 진단하지 않고 표의 4번으로 처리한다.

| 문제 코드 | 판별 근거 | 발생 시점 | 화면의 조치(09 문서 7절) |
|---|---|---|---|
| `claude_code_outdated` | `Claude Code <버전> does not support this model; version <버전> or newer is required`, `claude_code_version_too_old` | 모델 호출 | Claude Code 업데이트, 모델 변경 |
| `claude_code_below_policy` | `Claude Code <버전> or later is required for your organization`, 조직 정책의 최소 버전 미달 문구 | 모델 호출 | Claude Code 업데이트 |
| `claude_code_missing` | `claude-agent-sdk`의 `CLINotFoundError`, 시작할 때 Management 에이전트가 사용할 `claude` 프로그램이 없다 | 모델 호출, 런타임 시작 | 설치 안내 열기, 모델 설정 열기 |
| `claude_code_login` | `Not logged in`, `Login expired`, `OAuth token revoked`처럼 로그인을 요구하는 문구, 런타임이 시작한 뒤의 로그인 점검(09 문서 7절) | 모델 호출, 런타임이 시작한 뒤의 점검 | 없음(원인 문장이 `claude auth login` 실행을 안내한다) |
| `model_unavailable` | `There's an issue with the selected model`, `model_not_found`, 모델 범위의 `ProviderExhausted` | 모델 호출 | 모델 변경 |
| `provider_rejected` | `Credit balance is too low`, `Invalid API key`, 프로바이더 범위의 `ProviderExhausted` | 모델 호출 | API 키·토큰 설정 열기 |
| `provider_busy` | `ProviderUnavailable`, `TransientLLMError` | 모델 호출 | 없음(운영자 조치가 필요하지 않으며 표의 3번으로 자동 재시도한다) |
| `discord_token_missing` | 저장된 봇 토큰이 없다 | 런타임 시작 | API 키·토큰 설정 열기 |
| `discord_token_rejected` | `discord.LoginFailure` | 런타임 시작 | API 키·토큰 설정 열기, Discord 개발자 포털 열기 |
| `discord_intent_disabled` | `discord.PrivilegedIntentsRequired` | 런타임 시작 | 권한 켜기, Discord 개발자 포털 열기 |
| `discord_guild_unreachable` | 서버 ID가 없다, `discord.NotFound`, `discord.Forbidden` | 런타임 시작 | 메신저 설정 열기 |
| `management_model_invalid` | Management 모델이 카탈로그에 없거나, Claude 모델이 아니거나, 성능 점수가 없다 | 런타임 시작 | 모델 설정 열기 |
| `claude_unavailable` | Management 에이전트가 사용할 Claude 프로바이더가 없다(API 키가 없고 Claude Code 로그인 방식도 아니다) | 런타임 시작 | API 키·토큰 설정 열기, 모델 설정 열기 |
| `cli_path_invalid` | 사용하는 프로바이더의 `cli_path`에서 실행할 수 있는 프로그램을 찾지 못했다(그 경로에 파일이 없다, 그 경로가 폴더다, 파일에 실행 권한이 없다) | 런타임 시작 | 모델 설정 열기 |
| `docker_missing` | `tools.sandbox.kind: docker`인데 `docker` 프로그램이 없다 | 런타임 시작 | 도구 설정 열기 |
| `git_missing` | `git`이 없거나 필요한 버전보다 낮다 | 런타임 시작 | Git 설치 페이지 열기 |
| `repo_without_commit` | 저장소에 커밋이 없다 | run 시작 | 첫 커밋 만들기 |

- 문제마다 조치 목록의 마지막에는 표시 위치에 맞는 버튼이 하나 더 있다.
  run의 배달 실패에는 '다시 시도', 런타임 시작 실패에는 '다시 시작', 시작한 뒤의 점검에는 '다시 확인'이다(`Diagnosis.describe`의 `stage`).
- 문제의 조치 목록과 원인 문장의 이름은 `src/diagnosis.py`의 `_RULES`에 있다.
  문제의 제목과 원인 문장은 문구 파일의 `diagnosis.rules.<문제 코드>`(예: `diagnosis.rules.claude_code_outdated`의 `title`, `cause`, `cause_plain`)에 있다.
  조치 버튼의 문구(레이블, 툴팁, 확인 문구, 실행 중 레이블)는 문구 파일의 `diagnosis.actions.<조치 이름>`에 있다.
  이력에는 문제 코드와 값만 기록한다(`Diagnosis.record`).
  화면은 이력의 기록에서 문장을 다시 생성한다(`describe_record`).
  이때 현재 화면 언어의 문구를 사용한다.
  그래서 화면 언어를 변경하면 이전에 기록된 진단도 새 언어로 표시된다.
  이 버전이 모르는 코드의 기록은 진단되지 않은 실패로 표시한다.
- 검증: `tests/unit/test_diagnosis.py`, `tests/unit/test_failure_policy.py`.

# 06. 상태 도출·멱등성·재개

## 1. 상태 도출(`src/domain/work.py`의 `RunView`)
워크플로우 상태는 저장하지 않고, 메신저 이력에서 매번 계산한다.

| 질의 | 정의 |
|---|---|
| `latest_state(wi)` | wi에 대한 마지막 상태 이벤트. WORK_ORDER, TASK, SUBMISSION, 그리고 `scope=work`인 REVIEW가 해당한다. |
| `is_approved(wi)` | 마지막 상태 이벤트가 REVIEW APPROVE인 경우 |
| `open_for_submission(wi)` | 마지막 상태 이벤트가 WORK_ORDER, TASK, REVIEW FEEDBACK/REJECT 중 하나인 경우. 중복 제출을 방지한다. |
| `children(wi)` | wi 하위로 발행된 작업 id 목록 |
| `latest_approved(PLAN, wi)` | 승인된 최신 계획 |
| `total_usage()` | 모든 봉투의 `usage` 합계(비용) |

- 그 밖의 run 수준 정보는 다음과 같이 도출한다.
  - Director의 작업지시 목록: DISPATCH_PLAN 합집합
  - Division 계획: 최신 DIVISION_PLAN
  - Team 과제: 최신 TEAM_PLAN

## 2. 멱등성
- 처리 완료 표시는 메신저 ack(Discord ✅ 반응)로 한다. ack된 메시지는 다시 처리하지 않는다.
- 부작용은 가능한 한 멱등으로 만들었다.
  - `create_branch`: 이미 있으면 유지한다.
  - `ensure_worktree`: 이미 있으면 재사용한다.
  - `merge`: 이미 포함되어 있으면 건너뛴다.
  - `commit_file`: 트리가 같으면 커밋하지 않는다.
- 스케줄러는 발행 여부(`is_issued`)를 확인한 뒤에만 작업지시를 발행한다.

## 3. 재개(`/adw resume`, `Runtime.resume`, 시작 시 자동 재개)
- 자동 재개(`workflow.auto_resume`, 기본 true): 에이전트 실행 방식(`serve`)으로 시작한 데스크톱 프로그램의 `Runtime.start()`가 메신저가 아는 최근 50개 run 중 DIRECTIVE가 있고 끝나지 않은(FINAL_REPORT 없음) run의 ack되지 않은 메시지를 다시 전달한다(`_auto_resume`). 이력이 로컬인 메신저(`file`, `memory`; `Messenger.local_history`)에서만 동작한다. Discord는 run 하나의 이력 적재가 프로젝트 카테고리의 모든 채널 스캔이므로 자동 재개하지 않고 `/adw resume`을 쓴다. 그 전에 이력의 `STATUS(kind=usage_limit|retry)` 레코드 중 `resumes_at`이 아직 앞인 것으로 프로바이더 정지를 복원하므로(`_restore_pauses`), 재시작이 한도에 걸린 프로바이더를 곧바로 다시 때리지 않는다. `retry` 레코드는 그 `message_id`의 메시지가 이미 ack되어 있으면(쿨다운이 끝났거나 운영자가 풀어 턴이 성공함) 소진된 것으로 보고 복원하지 않는다. 같은 메시지가 자동 재개·정지 해제·`/adw resume`에 겹쳐 투입되어도 한 번만 처리한다(`_queued`·`_inflight`). 프로세스가 죽어도 run이 멈추지 않는 것은 이 자동 재개와 메시지 이력 파일(02 문서 7절)의 조합이다.
- 프로바이더 쿨다운: 일시 오류 재시도 소진(`ProviderUnavailable`) 시 메시지를 남겨 두고 그 프로바이더를 `retry_backoff_minutes[n-1]`분 정지한 뒤(회차 n은 성공할 때까지 증가) 자동으로 다시 넣는다. `Runtime.resume`은 그 run의 retry 쿨다운을 해제하지만, 플랜의 사용량 한도(`usage_limit`)는 프로바이더의 시계이므로 해제하지 않는다. 정지 해제 시 어떤 run의 재투입이 실패하면(이력 읽기 오류 등) 그 프로바이더를 60초 뒤 다시 시도하도록 타이머와 함께 재무장하고, 해제 시각이 지났는데 타이머가 없는 정지는 메시지 처리 시 만료로 보고 제거한다(영구 보류 없음).
- 수동 진입점: 에이전트 실행 방식의 런타임이 실행 중일 때 `/adw resume run:<id>` 또는 대시보드 실행 화면의 '재전달'(`POST /api/runs/{run}/resume`)을 사용한다(같은 프로세스가 처리).
  런타임이 실행 중이 아니면 데스크톱 프로그램에서 에이전트 실행 방식으로 런타임을 시작한 뒤 재개한다.
- 이 프로세스가 이력을 갖고 있지 않은 run(DIRECTIVE가 없음)의 메시지를 받으면 `Runtime._ensure_loaded`가 처리 전에 이력을 한 번 적재한다. run별 락으로 직렬화하여 동시 적재로 메시지 순서가 섞이지 않게 한다.
1. `DiscordMessenger.load_run()`이 프로젝트 카테고리의 채널에서 run에 속한 모든 스레드(활성·보관)의 메시지를 읽어 시간순(snowflake)으로 정렬한다. ack 여부는 ✅ 반응으로 복원한다. `FileMessenger`는 `<ledger_dir>/<run>.jsonl`을 읽어 같은 결과를 만든다.
2. `RunContext`는 DIRECTIVE(기준 브랜치)와 작업용 브랜치의 레지스트리 파일에서 다시 만든다.
3. ack되지 않은 수신 대상 메시지를 원래 순서대로 mailbox에 다시 넣는다.

- 검증: `tests/integration/test_e2e_run.py::test_resume_from_messenger_history`
  - 첫 TASK 게시 직후 전달을 중단해 프로세스 중단을 모사한다.
  - **새 Runtime 인스턴스**가 메신저 이력과 git만으로 run을 완료하는 것을 확인한다.
  - `tests/integration/test_unattended.py`: 같은 이력 디렉터리 위의 새 프로세스가 수동 재개 없이 run을 끝내는 것, 한 프로바이더의 한도 정지 중 다른 프로바이더의 에이전트가 계속 일하는 것, 429가 반복되는 프로바이더가 쿨다운 뒤 스스로 회복하는 것. `tests/unit/test_runtime_pauses.py`: 정지 범위·복원·해제.

## 4. 알려진 한계
- 핸들러가 메시지를 게시한 뒤 ack 전에 중단되면 재처리 시 같은 메시지가 중복 게시될 수 있다.
  - 스케줄러와 병합 경로는 `is_issued`/`is_ancestor`로 중복을 흡수한다.
  - LLM 판정 메시지(REVIEW 등)는 중복될 수 있다.
  - 이를 완전히 없애려면 게시 전 메시지 id를 결정적으로 생성하고 중복을 검사해야 한다. 향후 과제로 둔다.
- Discord의 메시지 보관 정책과 권한 설정에 따라 이력 조회 범위가 제한될 수 있다. 봇에는 "Read Message History" 권한이 필요하다.

## 5. 컨테이너 교체 후 복구(이력 미러, `src/orchestration/mirror.py`)
디스크가 사라질 수 있는 기기(클라우드 컨테이너)에서 run을 잃지 않기 위한 장치다. 메시지 이력 파일과 로컬 `adw/<run>/...` 브랜치가 run의 상태 전부이므로 둘을 프로젝트의 원격 저장소에 복사한다.

- 설정: `messenger.type: file`과 `messenger.file.mirror.enabled: true`(`branch`, 기본 `adw/ledger`; `interval_seconds`, 기본 300; `push_branches`, 기본 true). 미러는 `agents/factory.py::build_runtime`이 조립하고 `Runtime.start/stop`이 구동한다.
- 복원(`restore`, 메신저 시작 전): 이력 디렉터리에 run 파일이 하나도 없으면 원격의 미러 브랜치와 `refs/heads/adw/*`를 fetch하고, 미러 브랜치 트리의 `*.jsonl`을 이력 디렉터리에 기록한다. run 파일이 있는 디렉터리는 덮어쓰지 않는다. 원격에 미러가 없으면 아무것도 하지 않는다(오류 아님).
- 동기화(`sync`, 주기적 + `stop()`의 최종 동기화 30초 상한): 임시 인덱스(`GIT_INDEX_FILE`)와 `GIT_WORK_TREE=<ledger_dir>`로 이력 디렉터리를 미러 브랜치에 커밋한다(프로젝트의 작업 트리·인덱스는 건드리지 않음, `.lock` 제외, 내용이 같으면 커밋 없음). 그다음 `git push --force <remote> refs/heads/adw/*:refs/heads/adw/*`로 미러 브랜치와 run 브랜치를 함께 올린다. REJECT로 되감긴 run 브랜치가 있어 force가 필요하며, `--prune`은 쓰지 않는다(원격에만 있는 run 브랜치를 지우지 않음).
- 안전장치: `start()`가 remote URL을 기록하고 동기화마다 현재 URL과 비교해 다르면 push하지 않는다(07 문서 1절의 remote 변경 탐지와 같은 이유). 실패는 예외로 올리지 않고 로그·`Runtime.errors`·`health()["ledger_mirror"]`(대시보드 "이력 미러" 행)에 남긴다. 같은 오류는 한 번만 보고한다.
- 절차(기기 교체): 새 기기에서 저장소를 clone하고 같은 설정으로 데스크톱 프로그램을 에이전트 실행 방식으로 실행한다(09 문서 9절). 시작 시 복원 → 자동 재개(3절)가 이어진다. 운영자가 할 일은 없다.
- 한계: 마지막 동기화 이후 `interval_seconds` 이내의 게시는 잃을 수 있다(그 메시지의 핸들러가 재실행된다, 4절). Worker worktree는 미러하지 않으므로 커밋되지 않은 작업은 사라지고, 해당 TASK가 마지막 커밋 상태에서 다시 실행된다. 이력 파일은 압축·정리하지 않는다(run당 파일 하나, 메시지 수에 비례).
- 검증: `tests/unit/test_ledger_mirror.py`, `tests/integration/test_unattended.py::test_the_mirror_restores_a_run_on_a_fresh_clone`.

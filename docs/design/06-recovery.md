# 06. 상태 도출·멱등성·재개

## 1. 상태 도출(`src/adw/domain/work.py`의 `RunView`)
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

## 3. 재개(`adw resume <run>`, `Runtime.resume`)
- 진입점: `adw serve`가 실행 중이면 `/adw resume run:<id>`(같은 프로세스가 처리), 실행 중이 아니면 CLI `adw resume <run>`.
- 이 프로세스가 이력을 갖고 있지 않은 run(DIRECTIVE가 없음)의 메시지를 받으면 `Runtime._ensure_loaded`가 처리 전에 이력을 한 번 적재한다. run별 락으로 직렬화하여 동시 적재로 메시지 순서가 섞이지 않게 한다.
1. `DiscordMessenger.load_run()`이 run에 속한 모든 스레드(활성·보관)의 메시지를 읽어 시간순(snowflake)으로 정렬한다. ack 여부는 ✅ 반응으로 복원한다.
2. `RunContext`는 DIRECTIVE(기준 브랜치)와 작업용 브랜치의 레지스트리 파일에서 다시 만든다.
3. ack되지 않은 수신 대상 메시지를 원래 순서대로 mailbox에 다시 넣는다.

- 검증: `tests/integration/test_e2e_run.py::test_resume_from_messenger_history`
  - 첫 TASK 게시 직후 전달을 중단해 프로세스 중단을 모사한다.
  - **새 Runtime 인스턴스**가 메신저 이력과 git만으로 run을 완료하는 것을 확인한다.

## 4. 알려진 한계
- 핸들러가 메시지를 게시한 뒤 ack 전에 중단되면 재처리 시 같은 메시지가 중복 게시될 수 있다.
  - 스케줄러와 병합 경로는 `is_issued`/`is_ancestor`로 중복을 흡수한다.
  - LLM 판정 메시지(REVIEW 등)는 중복될 수 있다.
  - 이를 완전히 없애려면 게시 전 메시지 id를 결정적으로 생성하고 중복을 검사해야 한다. 향후 과제로 둔다.
- Discord의 메시지 보관 정책과 권한 설정에 따라 이력 조회 범위가 제한될 수 있다. 봇에는 "Read Message History" 권한이 필요하다.

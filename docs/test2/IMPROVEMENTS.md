# ADW 2차 테스트 개선안 — 결함·관찰의 우선순위와 수정 방향

작성: 2026-11-11. `docs/test2/REPORT.md`의 관찰 #1~#21과 5·6절 수치에 근거한다(관찰 번호는 그 문서 6절). 각 항목은 문제 → 제안 → 수락 기준 → 규모 순이며, 코드 위치는 2026-11-11 main(6a12e28) 기준이다. 우선순위는 P0(메시지 유실·산출물 품질에 직접 영향), P1(비용·수렴성), P2(측정·운영 도구)다. 개선은 항목별 PR로 진행한다(`docs/test2/PLAN.md` 3단계 4항).

## P0

### P0-1. 비일시 오류에서 메시지를 ack하지 않는다(유실 방지)
- 문제: `src/adw/orchestration/runtime.py` 282~300행의 핸들러 예외 처리는 `AgentError`의 원인이 `TransientLLMError`일 때만 메시지를 미ack로 남기고, 그 밖의 모든 예외는 사용자에게 ERROR(`retryable: false`)를 보낸 뒤 **메시지를 ack**한다. 이 경로로 유실된 메시지가 403(관찰 #4), 턴 한도 초과(관찰 #7, 8회), CLI SIGTERM·인증 오류·`Control request timeout: initialize`(관찰 #9, 5회)에서 발생했고, M2 run에서는 4건을 운영자가 원장에 사본을 덧붙여 복구했다(개입 #13~#16). 수신자(팀장·부문·Director)는 통지를 받지 못해 영구 대기한다.
- 제안:
  1. 분류 확장: `src/adw/llm/claude_code_provider.py`에서 `Control request timeout`, 하위 프로세스 종료 코드 143/−15, 인증 재시도 가능 오류를 `TransientLLMError`로 올린다(콜드 부팅 직후의 CLI 초기화 지연은 재시도로 해결되는 것이 11-05 06:13·11-06 02:13의 1단계 재기동에서 확인됨).
  2. 턴 한도 초과(`src/adw/agents/executor.py:166`의 `AgentError`)는 유실이 아니라 **판정**으로 바꾼다: 런타임이 발신자(팀장)에게 `SUBMISSION`(verdict 없음, `payload.outcome: "turn_limit"`, 마지막 작업 상태·변경 파일 목록 포함)을 보내 팀장이 FEEDBACK(범위 축소 재지시)이나 REJECT를 내리게 한다. 현재 팀장은 TASK가 ack만 되면 영원히 기다린다.
  3. 일반 규칙: 실행 가능 메시지(TASK·REVIEW·SUBMISSION·WORK_ORDER)는 **후속 메시지를 같은 수신 사슬에 보내기 전에는 ack하지 않는다**. 분류 불가 예외는 미ack + 대시보드 "dead letter" 목록(`/api/runs/<run>/dead_letters`)에 올리고 `POST /api/runs/<run>/redeliver/<id>`로 재전달한다(개입 #13~#16의 수동 절차를 API로 대체).
- 수락 기준: `tests/unit`에 (a) initialize 시간 초과가 미ack+쿨다운으로 끝나는 테스트 (b) 턴 한도 초과가 팀장에게 SUBMISSION으로 도착하는 테스트 (c) 분류 불가 예외가 dead letter에 남고 redeliver로 처리되는 테스트. 2차 테스트 원장에서 유실 4건의 재현 시나리오를 픽스처로 만든다.
- 규모: 중(runtime·executor·claude_code_provider·dashboard·테스트).

### P0-2. 검토 한도 자동 수락을 없애고 명시적 결정으로 바꾼다
- 문제: `src/adw/orchestration/base.py` 91~96행은 `max_feedback_rounds`(기본 3, `config.py:72`)를 넘기면 verdict를 APPROVE로 바꾸고 "Review limit reached … Accepted with open issues"를 붙인다. 2차 테스트에서 277회 발생했고, 하위가 "Not approved"·"Do not merge"라고 쓴 판정문이 승인으로 상위에 올라가 상위 반려 → 같은 지시서 재발행 → 다시 한도 수락의 순환을 만들었다(관찰 #15·#18, develop 3라운드·QA 4라운드). Director 층에서도 M1 W1·W2·W4, M2 W1이 이 경로로 승인되었다.
- 제안:
  1. 한도 도달 시 자동 APPROVE 대신 **상위 결정 요청**: 리뷰어는 `ESCALATION(kind: review_limit, recommend: approve|reject, open_issues: [...])`을 자기 상위에 보내고, 상위가 APPROVE/REJECT를 내린다. Director 층은 운영자 QUESTION(`kind: review_limit`)으로 올린다. watchdog 자동 승인 규칙(`PLAN.md` 4절)에 "열린 이슈가 수락 기준 항목을 포함하지 않으면 승인"을 추가할 수 있다.
  2. 리뷰어가 판정문에 쓴 권고를 구조화한다: REVIEW payload에 `recommend` 필드를 두고, 한도 경로는 `recommend: reject`인 결과를 결코 APPROVE로 바꾸지 않는다.
  3. 라운드 계수를 지시서 재발행을 넘어 유지한다(관리자가 같은 지시서를 재발행하면 카운터가 0으로 돌아가는 현상이 비수렴의 한 축).
- 수락 기준: 한도 도달 리뷰가 APPROVE로 기록되는 경로가 없음을 단위 테스트로 보장. 2차 테스트 M2 원장의 W1 develop 3라운드 시나리오를 재생해 3라운드째에 ESCALATION이 생기는지 확인.
- 규모: 중(base.py·director.py·division.py·dashboard 질문 종류·watchdog 규칙).

### P0-3. 병렬 워커의 파일 소유권과 병합 큐
- 문제: 팀장이 같은 파일을 여러 워커에 병렬로 맡기고, 팀→부서→run의 직렬 병합마다 다음 워커의 기준 커밋이 무효화되어 "승인되었으나 충돌" 재작업이 반복된다. TASK의 27%(M1)·18%(M2)가 충돌 동기화였고 ESCALATION 50건이 병합 충돌이다(관찰 #12·#17). 설계가 다른 두 구현이 병합되어 "전력 시스템 2개 공존"처럼 구조적 결함이 생긴 사례도 있다.
- 제안:
  1. TASK에 `owned_paths`를 필수로 둔다. 팀장 프롬프트(`src/adw/orchestration/team.py`)가 작업 분할 시 파일 소유를 서로 겹치지 않게 선언하고, 런타임은 두 활성 TASK의 `owned_paths`가 겹치면 두 번째 TASK 발행을 거부(팀장에게 FEEDBACK)한다.
  2. 병합 큐: 팀 브랜치 병합을 직렬화하고, 다음 대기 중인 task 브랜치를 병합 결과 위에 **런타임이 먼저 rebase**해 본다. 깨끗하면 바로 병합하고, 실제로 충돌하는 파일이 있을 때만 충돌 TASK를 발행하며, 그 TASK에는 상대편 변경의 diff 요약을 넣는다(현재는 "Synchronize with …; conflicts: [...]"만 전달).
  3. 부서→run 병합도 같은 큐를 쓰고, 부서 결과는 `_base`의 최신 커밋 위에서 rebase 검사가 통과한 뒤에만 Director에 제출한다.
- 수락 기준: 2차 테스트 M2 원장 재생에서 충돌 동기화 TASK 비율이 10% 미만. 겹치는 `owned_paths`의 TASK 발행이 거부되는 단위 테스트.
- 규모: 대(team.py·department.py·gitops·runtime).

### P0-4. 구독 한도 정지 중의 대체 경로와 감시 분리
- 문제: 창 336시간 중 usage_limit 105.5시간, 마지막 정지는 4.5일(관찰 #21). 정지 중 다른 프로바이더 턴은 0이었고(단일 프로바이더), 운영자 세션이 같은 한도를 공유해 감시 tick도 멈췄다. 재개 동작 자체는 정상(관찰 #10).
- 제안:
  1. 프로바이더 failover 정책(`.adw/config.yaml` `models.failover`): 구독 프로바이더가 `usage_limit`로 N시간(예 2) 이상 정지되면 역할별 대체 모델(예 anthropic API 키 경로, 또는 다른 프로바이더)로 라우팅하고 비용 가드(`failover_budget_usd`)를 둔다. `src/adw/llm/router.py`에 정지 중 프로바이더를 제외하는 선택 로직을 추가한다.
  2. 대시보드 `/api/overview`에 프로바이더별 `paused_until`을 노출해 운영 도구가 재개 시각을 읽는다(현재는 원장 STATUS를 해석해야 한다).
  3. 운영 감시는 런타임과 **한도를 공유하지 않는 실행 주체**로 옮긴다: `watchdog.py`를 GitHub Actions `schedule` 워크플로(ops/watchdog 브랜치의 상태를 읽고 쓰며 대시보드 대신 원장 미러를 읽는 읽기 전용 모드)로 돌리거나, 별도 호스트의 cron으로 돌린다. 세션 VM 안의 운영은 재기동만 맡긴다.
- 수락 기준: 정지 중 대체 모델로 턴이 수행되는 통합 테스트(FakeProvider로 usage_limit 주입). 운영 감시가 정지 구간에도 매시 기록을 남기는지 1일 시험.
- 규모: 중(router·runtime·dashboard·운영 스크립트).

## P1

### P1-1. 프로바이더 오류 분류와 재시도 정책
- 문제: 429 insufficient_quota·403 permission-denied·무료 등급 한도 0을 일시 오류로 다루거나(관찰 #1·#4·#5) 영구 실패로 ack했고, 서버의 `retryDelay`를 무시했으며(관찰 #5), 취소된 run의 정지를 새 run이 상속했다(관찰 #6). 기본 프로바이더는 설정만으로 끌 수 없다(관찰 #3).
- 제안: (a) `TransientLLMError`와 별도로 `ProviderExhaustedError`(잔액·크레딧·권한)를 두고, 이 오류는 프로바이더를 run 범위에서 `unavailable`로 표시한 뒤 **router가 같은 역할의 다음 모델로 재배정**한다(sticky 배정 해제). (b) 429 응답의 `retryDelay`/`Retry-After`를 쿨다운에 반영한다. (c) 프로바이더 정지는 run 단위로 기록하고 run 취소 시 해제한다. (d) `providers.<name>.enabled: false`를 지원해 `default_providers` 병합에서 제외한다. (e) executor에 동일 도구+인자 반복 감지(N회, 기본 5)를 넣어 루프 시 턴을 끊고 팀장에게 알린다(관찰 #8).
- 수락 기준: 각 오류 유형별 단위 테스트, `enabled: false` 설정 테스트, 루프 감지 테스트.
- 규모: 중.

### P1-2. Director 지시서 중복 발행 방지
- 문제: 한 번의 디스패치가 같은 결함을 고치는 지시서 2건(W6·W7)을 발행하고 진행 중인 W4와도 겹쳤다(관찰 #19). 같은 파일을 고치는 지시서 3개가 병행되어 충돌과 비용을 늘렸다.
- 제안: 디스패치 계획에 지시서별 `targets`(결함 id·파일·수락 기준 항목)를 구조화하고, 런타임이 **활성 지시서와 targets가 겹치는 신규 지시서**를 Director에게 되돌려 확인(병합·취소·유지)을 받는다. Director 프롬프트(`src/adw/orchestration/director.py`)에 "진행 중 지시서 목록"을 매 디스패치마다 넣는다.
- 수락 기준: M2 원장의 06:39Z 디스패치를 재생해 W7이 W6과 겹침으로 반려되는 테스트.
- 규모: 소~중.

### P1-3. 예산 질문 경합
- 문제: `runtime.py:621` `_check_budget`의 중복 방지(`open_questions(kind="budget")`)가 동시 핸들러 사이에서 경합해 QUESTION 2건이 생겼다(관찰 #13, 2회). 자동 승인기가 질문 단위로 답하면 증액이 이중 적용될 수 있어 운영자가 1건은 텍스트로 닫았다.
- 제안: run별 비동기 락 안에서 검사·발행하고, ANSWER는 질문 id가 아니라 **run의 예산 상태**에 적용되게 하여 같은 시각의 중복 질문을 한 번의 증액으로 닫는다. watchdog은 열린 예산 질문이 여러 건이면 1건만 증액하고 나머지는 "중복"으로 답한다.
- 수락 기준: 동시 핸들러 2개가 예산 초과를 보고할 때 QUESTION 1건만 생기는 테스트.
- 규모: 소.

### P1-4. 범위 밖 변경 차단
- 문제: 하위 조직이 "정정" 지시에 기존 QA 문서 4건을 삭제했고 리뷰 4~7회를 거치면서도 FINAL_REPORT까지 차단되지 않았다(관찰 #15 ①). 복원에 run 1개(141.8 USD)를 썼다.
- 제안: TASK·WORK_ORDER에 `allowed_paths`·`forbidden_ops`(예 삭제 금지)를 싣고, SUBMISSION 처리 시 런타임이 **diff를 범위와 대조**해 벗어난 변경은 자동 FEEDBACK으로 되돌린다(리뷰어 판단에 맡기지 않는다). 삭제는 지시서가 명시적으로 허용한 경로에서만 통과시킨다.
- 수락 기준: 범위 밖 파일을 삭제한 SUBMISSION이 자동 FEEDBACK으로 끝나는 테스트.
- 규모: 중(P0-3의 `owned_paths`와 같은 메커니즘을 공유).

### P1-5. 원장 미러의 강제 push 범위
- 문제: `mirror.py:164~166`의 `push --force refs/heads/adw/*`가 운영자가 GitHub에서 병합한 PR 브랜치 커밋을 46초 뒤 되돌렸다(관찰 #16).
- 제안: `--force-with-lease`로 바꾸고, run이 finished이거나 PR이 열린 `_base` 브랜치는 미러 대상에서 제외한다(PR 브랜치는 GitHub 측 변경이 정본). 미러는 `adw/ledger`와 진행 중 run의 작업 브랜치만 다룬다.
- 수락 기준: 원격에서 앞서 간 `_base`가 되돌려지지 않는 테스트(가짜 원격으로).
- 규모: 소.

### P1-6. 마일스톤 수락 기준의 기계 검사와 FINAL_REPORT 게이트
- 문제: M1 FINAL_REPORT는 pytest 실패를 보고하면서 PR을 열었다(5.6절 조기 종료). M2에서는 테스트 완화 사례가 Director 리뷰에서 지적되었다.
- 제안: 지시문의 수락 기준 중 명령으로 검사 가능한 항목(`ruff check`, `pytest`, `headless --ticks N` 산출 조건)을 `milestones.yaml`에 `acceptance_commands`로 적고, 런타임이 FINAL_REPORT 직전에 run 브랜치에서 실행해 실패 시 Director에게 FEEDBACK으로 돌려보낸다. 테스트 파일의 assertion 완화는 QA 부서 리뷰 체크리스트 항목으로 둔다.
- 수락 기준: 실패하는 acceptance_command가 있으면 PR이 생성되지 않는 테스트.
- 규모: 소~중(runtime·director·milestones 스키마).

## P2

### P2-1. `collect.py` 환각 지표 보정
- 문제: `claimed_not_written`이 `(created)`·`deleted:`·`DELETED:` 같은 주석과 `delete_file` 도구를 처리하지 않아 32건 중 상당수가 과대 계산(수동 대조 10건 중 7건 설명 가능).
- 제안: 파일명 정규화(주석·접두 제거), `delete_file`·`run_command`(`git rm`, `sed -i` 등)의 대상 파일 포함, 가능하면 제출 커밋의 `git diff --name-status`와 직접 대조.
- 규모: 소.

### P2-2. 비용 측정의 명목/실제 분리
- 문제: `cost_usd`가 구독 사용량 추정치를 포함해 API 과금 상한과 다른 축을 측정한다(관찰 #11).
- 제안: 트레이스 `turn_end`에 `billing: subscription|api`를 기록하고, 대시보드·collect가 `usd_nominal`·`usd_billed`를 분리해 보고한다. 예산 질문의 기준값도 설정으로 선택한다.
- 규모: 소.

### P2-3. QA 산출물 범람 억제
- 문제: M2 브랜치 `docs/qa` 34개 파일 6,165행. 라운드마다 새 보고서를 만들고 상위가 "중복 문서 18개"를 반려 사유로 적었다.
- 제안: QA 부서 지시 템플릿에 "지시서당 보고서 1개(`docs/qa/<W>.md`)와 결함 등록부 1개(`docs/qa/defects.md`)에 갱신" 규칙을 넣고, P1-4의 범위 검사에 "`docs/qa` 신규 파일 수 상한"을 둔다.
- 규모: 소(프롬프트·규칙).

### P2-4. watchdog 창 종료 처리
- 문제: 창 종료 로그가 "직전 마일스톤이 병합된 미시작 마일스톤"에서만 나오고, 진행 중 run을 멈추는 로직이 없다(관찰 #20).
- 제안: `window_over`를 state.json에 기록하고 매 tick 로그에 남긴다. 설정 `on_window_end: pause|cancel|continue`(기본 `pause`: 대시보드 `POST /api/runs/<run>/pause`가 필요)로 진행 중 run을 처리하고, 예산 자동 승인을 멈춘다.
- 규모: 소.

### P2-5. 운영 환경 권고(코드 변경 없음)
- 운영자 세션과 런타임은 다른 계정·플랜의 한도를 쓰거나, 감시를 GitHub Actions `schedule`로 옮긴다(P0-4 ③).
- GitHub Actions 결제 상태를 테스트 시작 전 점검 항목에 넣는다(2차 테스트에서 CI 게이트 11일 무효).
- 세션 VM의 유휴 정지는 폴링으로 막을 수 없는 구간(usage_limit)이 있으므로, 런타임 호스트를 상시 가동 환경으로 분리한다.

## 적용 순서 제안

1. P0-1(유실 방지)과 P1-3(예산 경합), P1-5(미러 force)은 서로 독립적이고 범위가 작아 먼저 PR로 낸다.
2. P0-2(검토 한도)와 P1-6(수락 기준 게이트)은 리뷰 의미론을 바꾸므로 함께 설계한다.
3. P0-3(파일 소유권·병합 큐)과 P1-4(범위 차단)는 같은 메커니즘(`owned_paths`/`allowed_paths`)을 쓰므로 하나의 설계로 묶는다.
4. P0-4(failover·감시 분리)와 P1-1(오류 분류)는 프로바이더 계층 작업으로 묶는다.
5. P2는 3차 테스트 측정 도구 정비 단계에서 처리한다.

3차 테스트는 위 P0 4건이 병합된 뒤, 운영 감시를 한도 공유 없는 실행 주체로 옮긴 상태에서 M2부터 다시 시작하는 것을 권고한다.

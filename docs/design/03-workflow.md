# 03. 워크플로

## 1. 흐름 요약(기획서 흐름도 대응)

- 지시 전파: 사용자 → Director → (HR 확인) → Division → Department(Manager → Planner) → Team(Leader → Worker)
- 결과 병합: Worker → Team → Department → (Division 승인 시 작업용 브랜치) → Director → 사용자(PR)

## 2. 단계별 처리

| 단계 | 처리기(파일) | 입력 | 동작 | 출력 |
|---|---|---|---|---|
| 1 | Director (`director.py`) | `DIRECTIVE` | 작업용 브랜치 생성, 레지스트리 로드·모델 배정, 지시 분석 | 모호하면 `QUESTION`, 아니면 `ORG_ASSESS_REQUEST` |
| 2 | HR (`hr.py`) | `ORG_ASSESS_REQUEST` | 조직 충분성 판단 | `ORG_ASSESSMENT` 또는 `ORG_PROPOSAL` |
| 3 | Director | `ORG_PROPOSAL` | 검토(`APPROVE`/`FEEDBACK`), 승인 시 조직 반영 | `REVIEW`(scope=org) |
| 4 | HR | `REVIEW`(org) | `FEEDBACK`이면 재제안, `APPROVE`이면 완료 통지 | `ORG_PROPOSAL` / `ORG_ASSESSMENT` |
| 5 | Director | `ORG_ASSESSMENT` | Division 작업지시 DAG 작성·검증. 최종 검증 명령(`check_commands`)을 함께 결정(7절). 조직 변경이 있었으면 HR 조직도 작업을 마지막에 추가 | `DISPATCH_PLAN`, `WORK_ORDER` |
| 6 | Division (`division.py`) | `WORK_ORDER`(W) | Department별 작업지시와 의존성 결정(단일 Department면 LLM 없이 1:1) | `DIVISION_PLAN`, `WORK_ORDER`(W/d) |
| 7 | Manager (`department.py`) | `WORK_ORDER`(W/d) | Department 브랜치 생성, 계획 요청 | `PLAN_REQUEST` |
| 8 | Planner | `PLAN_REQUEST`, `REVIEW`(plan) | 계획 작성(Team 배정, 신규 Team 제안 포함) | `PLAN` |
| 9 | Manager | `PLAN` | 검토. 승인 시 신규 Team은 HR에 제출하고, 모두 준비되면 Team 작업지시 | `REVIEW`(plan), `TEAM_PROPOSAL`, `WORK_ORDER`(W/d/t) |
| 10 | Leader (`team.py`) | `WORK_ORDER`(W/d/t) | 과제 분할, 신규 Worker 제안 | `TEAM_PLAN`, `WORKER_PROPOSAL`, `TASK` |
| 11 | Worker | `TASK`, `REVIEW`(`FEEDBACK`) | 자기 worktree에서 파일 작성. Runtime이 커밋 | `SUBMISSION`(commit) |
| 12 | Leader | `SUBMISSION` | 검토. 승인 시 Worker → Team 병합(충돌 시 conflict 과제). 모두 승인되면 제출 | `REVIEW`, `TASK`(conflict), `SUBMISSION`(W/d/t) |
| 13 | Manager | `SUBMISSION`(W/d/t) | 충돌 사전 확인, 검토. 승인 시 Team → Department 병합. 모두 승인되면 제출 | `REVIEW`, `SUBMISSION`(W/d) |
| 14 | Division | `SUBMISSION`(W/d) | 충돌 사전 확인, 검토. 승인 시 Department → 작업용 브랜치 병합. 모든 Department가 승인되면 Director에 제출 | `REVIEW`, `MERGE_NOTICE`, `SUBMISSION`(W) |
| 15 | Director | `SUBMISSION`(W) | 병합 커밋 검토(`APPROVE`/`FEEDBACK`), 필요하면 후속 작업지시 추가 | `REVIEW`, `DISPATCH_PLAN`, 다음 `WORK_ORDER` |
| 16 | Director | 모든 W 승인 | 최종 검증 실행(7절). 실패하면 수정 작업지시 발행, 통과하거나 수정 횟수를 소진하면 최종 보고서 작성, push, PR 생성 | `DISPATCH_PLAN`(kind=check_fix), `FINAL_REPORT` |

## 3. 판정 의미론

| 판정 | 의미 | 브랜치 처리 | 허용 역할 |
|---|---|---|---|
| `APPROVE` | 승인. 상향 병합을 진행한다. | 하위 → 상위 병합 | 모든 검토자 |
| `FEEDBACK` | 같은 작업을 수정하도록 요청한다. | 유지. 추가 커밋으로 수정 | 모든 검토자 |
| `REJECT` | 작업을 폐기하고 처음부터 다시 수행하게 한다. | 하위 브랜치를 상위 HEAD로 리셋 | Division, HR, Manager, Leader(Director 제외, 기획서 Director 절 5) |

- Director가 `REJECT`를 반환하면 스키마 수준에서 거부된다(`DirectorReview.verdict`는 `APPROVE`/`FEEDBACK`만 허용).
- 제안서(Team/Worker)에 대한 `REJECT`는 해당 제안을 종결한다.
  - Team이 거부되면 Planner가 기존 Team으로 다시 계획한다.
  - Worker가 거부되면 Leader가 기존 Worker로 다시 분할한다.

## 4. 상위 피드백의 하향 전파

- Director `FEEDBACK`(W) → Division이 대상 Department를 선택(`FeedbackRouting`) → Manager가 대상 Team을 선택 → Leader가 피드백을 새 과제(K*)로 분할 → Worker 수정 → 상향 재제출
- 교차 Division 결함(예: QA가 Develop 결함을 발견)
  - Director는 보고한 Division을 승인하고, 책임 Division에 보내는 후속 작업지시(`follow_up_work_orders`)를 DAG에 추가한다.
  - 이로써 워크플로가 실행 중에 동적으로 확장된다.

## 5. 루프 한도와 에스컬레이션

- 설정: `workflow.max_feedback_rounds`(기본 3), `workflow.max_rejects`(기본 2)
- 한도를 0으로 지정하면 그 한도는 적용하지 않는다(사용자 결정, 2026-12-10).
  `max_feedback_rounds: 0`이면 `FEEDBACK` 횟수와 충돌 라운드 수(05 문서 3절)에 상한이 없고, `max_rejects: 0`이면 `REJECT` 횟수에 상한이 없다.
  이때 검토자의 판정이 그대로 전달되며 아래의 한도 처리(상위자의 결정, 남은 문제를 기록한 승인, `ESCALATION`)는 일어나지 않는다.
  판정은 `WorkflowConfig.feedback_rounds_spent`와 `rejects_spent`가 하며(`src/config.py`), 검토 루프를 멈추는 장치는 run 예산(`workflow.budget_usd`)만 남는다.
  운영자는 검토자가 승인할 때까지 수정을 반복하게 하려는 경우에 0을 지정하고, 비용 상한이 필요하면 `budget_usd`를 함께 조정한다.
  run 예산은 Claude Code 로그인(구독)으로 실행한 턴의 비용을 집계하지 않으므로(07 문서 2절), 구독 로그인만 사용하는 구성에서 한도를 0으로 지정하면 검토 루프를 멈추는 장치가 없다.
- 한도에 도달한 상태에서 검토자가 다시 `FEEDBACK`이나 `REJECT`를 내리면 `workflow.review_limit_action`에 따라 처리한다(`AgentHandler.enforce_limits`, 08 문서 2절).
  - `arbitrate`(기본값): 작업 검토는 상위자가 한 턴에 수락, 수정 지시, 재작업 중 하나로 결정한다.
    상위자가 없거나 선택지가 남지 않으면 남은 문제를 기록하고 승인한다.
  - `accept`: 판정을 `APPROVE`로 확정하고 남은 문제를 기록한다.
  - 어느 경우든 `ESCALATION` 메시지로 상위(Director 단계에서는 사용자)에게 알린다.
- 이유: 무한 루프를 막고, 미해결 사항을 최종 보고서와 현황 문서에 남기기 위함이다.

## 6. 의존성과 순서

- Division 작업지시(Director DAG)와 Department 작업지시(Division DAG)는 모두 `depends_on`으로 순서를 정한다.
- DAG는 `orchestration/dag.py`의 `validate_dag`로 검증한다(순환, 미지 노드, 자기 참조).
- Department 브랜치는 작업 시작 시점의 작업용 브랜치에서 분기한다.
  따라서 선행 Department가 병합된 뒤 시작하는 Department(예: QA)는 선행 결과물을 포함한 상태에서 작업한다.

## 7. 최종 검증

모든 Division 작업지시가 승인되면 Director가 작업용 브랜치에서 검증 명령을 실행한 뒤 최종 보고서를 작성한다.
검증 명령은 운영자가 설정하지 않고 Director가 정한다(사용자 결정, 2026-12-10).

- 명령 결정: Director는 작업 분배 턴(`director_dispatch`)에서 저장소의 CI 설정, 빌드 파일, README를 읽기 도구로 확인하여 테스트와 린트 명령을 `DispatchPlan.check_commands`에 적는다(`src/agents/schemas.py`, 프롬프트는 `director.py::check_rules`).
  저장소에 검증 명령이 없으면 목록을 비우며, 이 경우 검증 없이 최종 보고로 진행한다.
- 명령 제한: 각 명령은 Worker의 `run_command`와 같은 규칙을 통과해야 한다(`src/tools/shell.py::allowed_argv`).
  셸 연산자(`;`, `|`, `&`, `$`, `>` 등)가 없는 단일 명령이고 `tools.allowed_commands`의 접두어로 시작해야 한다.
  통과하지 못한 명령이 있으면 계획 검증(`director.py::check_commands_problem`)이 사유를 반환하고 Director는 같은 턴에서 계획을 다시 제출한다.
- 기록: 명령 목록은 `DISPATCH_PLAN`의 payload(`check_commands`)에 기록한다.
  `finalize`는 메신저 이력의 첫 작업 분배 계획에서 목록을 다시 읽으므로(`director.py::planned_checks`) 런타임을 재시작해도 같은 명령을 실행한다.
- 실행: `Delivery.run_checks`가 작업용 브랜치의 임시 worktree에서 명령을 순서대로 실행한다(`src/orchestration/delivery.py`).
  실행 위치와 제한 시간은 Worker 명령과 같다(`tools.sandbox`, `tools.command_timeout`).
  실행 시점에도 허용 목록을 다시 검사하며, 허용되지 않거나 실행 파일이 없어 시작할 수 없는 명령은 실행하지 않고 `exit_code: null`과 사유로 보고한다.
- 실패 처리: 종료 코드가 0이 아닌 명령이 있으면 최종 보고 대신 수정 작업지시를 발행한다(`director.py::_order_check_fix`, `DISPATCH_PLAN`의 `kind: check_fix`).
  작업지시의 목표는 실패한 명령, 종료 코드, 출력의 끝부분이며 `develop` Department가 속한 Division에 보낸다.
  수정 작업지시는 run마다 최대 2회 발행한다(`_MAX_CHECK_FIX_ROUNDS`).
  실행하지 못한 명령은 코드 수정으로 통과시킬 수 없으므로 수정 작업지시의 대상에서 제외한다.
- 보고: 수정 횟수를 소진한 뒤에도 실패하거나 실행하지 못한 명령이 있으면 `FINAL_REPORT`의 `checks_passed`가 false이고, 명령별 결과는 `checks`에 기록된다.
  대시보드의 실행 화면은 이 경우 '검증 실패'를 표시한다.
- 운영자가 조정하는 값은 `tools.allowed_commands`다.
  Director가 선택할 수 있는 명령의 범위를 이 목록이 정하므로, 저장소의 테스트 명령이 목록에 없으면(예: `make test`) 목록에 추가해야 검증에 사용된다.

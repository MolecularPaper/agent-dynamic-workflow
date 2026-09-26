# 03. 워크플로우

## 1. 흐름 요약(기획서 흐름도 대응)
- 지시 전파: 사용자 → Director → (HR 확인) → Division → Department(Manager → Planner) → Team(Leader → Worker)
- 결과 병합: Worker → Team → Department → (Division 승인 시 작업용 브랜치) → Director → 사용자(PR)

## 2. 단계별 처리
| 단계 | 처리기(파일) | 입력 | 동작 | 출력 |
|---|---|---|---|---|
| 1 | Director (`director.py`) | DIRECTIVE | 작업용 브랜치 생성, 레지스트리 로드·모델 배정, 지시 분석 | 모호하면 QUESTION, 아니면 ORG_ASSESS_REQUEST |
| 2 | HR (`hr.py`) | ORG_ASSESS_REQUEST | 조직 충분성 판단 | ORG_ASSESSMENT 또는 ORG_PROPOSAL |
| 3 | Director | ORG_PROPOSAL | 검토(APPROVE/FEEDBACK), 승인 시 조직 반영 | REVIEW(scope=org) |
| 4 | HR | REVIEW(org) | FEEDBACK이면 재제안, APPROVE이면 완료 통지 | ORG_PROPOSAL / ORG_ASSESSMENT |
| 5 | Director | ORG_ASSESSMENT | Division 작업지시 DAG 작성·검증. 조직 변경이 있었으면 HR 조직도 작업을 마지막에 추가 | DISPATCH_PLAN, WORK_ORDER |
| 6 | Division (`division.py`) | WORK_ORDER(W) | Department별 작업지시와 의존성 결정(단일 Department면 LLM 없이 1:1) | DIVISION_PLAN, WORK_ORDER(W/d) |
| 7 | Manager (`department.py`) | WORK_ORDER(W/d) | Department 브랜치 생성, 계획 요청 | PLAN_REQUEST |
| 8 | Planner | PLAN_REQUEST, REVIEW(plan) | 계획 작성(Team 배정, 신규 Team 제안 포함) | PLAN |
| 9 | Manager | PLAN | 검토. 승인 시 신규 Team은 HR에 제출하고, 모두 준비되면 Team 작업지시 | REVIEW(plan), TEAM_PROPOSAL, WORK_ORDER(W/d/t) |
| 10 | Leader (`team.py`) | WORK_ORDER(W/d/t) | 과제 분할, 신규 Worker 제안 | TEAM_PLAN, WORKER_PROPOSAL, TASK |
| 11 | Worker | TASK, REVIEW(FEEDBACK) | 자기 worktree에서 파일 작성. Runtime이 커밋 | SUBMISSION(commit) |
| 12 | Leader | SUBMISSION | 검토. 승인 시 Worker → Team 병합(충돌 시 conflict 과제). 모두 승인되면 제출 | REVIEW, TASK(conflict), SUBMISSION(W/d/t) |
| 13 | Manager | SUBMISSION(W/d/t) | 충돌 사전 확인, 검토. 승인 시 Team → Department 병합. 모두 승인되면 제출 | REVIEW, SUBMISSION(W/d) |
| 14 | Division | SUBMISSION(W/d) | 충돌 사전 확인, 검토. **승인 시 Department → 작업용 브랜치 병합**. 모든 Department가 승인되면 Director에 제출 | REVIEW, MERGE_NOTICE, SUBMISSION(W) |
| 15 | Director | SUBMISSION(W) | 병합 커밋 검토(APPROVE/FEEDBACK), 필요하면 후속 작업지시 추가 | REVIEW, DISPATCH_PLAN, 다음 WORK_ORDER |
| 16 | Director | 모든 W 승인 | checks 실행, 최종 보고서 작성, push, PR 생성 | FINAL_REPORT |

## 3. 판정 의미론
| 판정 | 의미 | 브랜치 처리 | 허용 역할 |
|---|---|---|---|
| APPROVE | 승인. 상향 병합을 진행한다. | 하위 → 상위 병합 | 모든 검토자 |
| FEEDBACK | 같은 작업을 수정하도록 요청한다. | 유지. 추가 커밋으로 수정 | 모든 검토자 |
| REJECT | 작업을 폐기하고 처음부터 다시 수행하게 한다. | 하위 브랜치를 상위 HEAD로 리셋 | Division, HR, Manager, Leader(Director 제외, 기획서 Director 절 5) |

- Director가 REJECT를 반환하면 스키마 수준에서 거부된다(`DirectorReview.verdict`는 APPROVE/FEEDBACK만 허용).
- 제안서(Team/Worker)에 대한 REJECT는 해당 제안을 종결한다.
  - Team이 거부되면 Planner가 기존 Team으로 다시 계획한다.
  - Worker가 거부되면 Leader가 기존 Worker로 다시 분할한다.

## 4. 상위 피드백의 하향 전파
- Director FEEDBACK(W) → Division이 대상 Department를 선택(`FeedbackRouting`) → Manager가 대상 Team을 선택 → Leader가 피드백을 새 과제(K*)로 분할 → Worker 수정 → 상향 재제출
- 교차 Division 결함(예: QA가 Develop 결함을 발견)
  - Director는 보고한 Division을 승인하고, 책임 Division에 대한 **후속 작업지시**(`follow_up_work_orders`)를 DAG에 추가한다.
  - 이로써 워크플로우가 실행 중에 동적으로 확장된다.

## 5. 루프 한도와 에스컬레이션
- 설정: `workflow.max_feedback_rounds`(기본 3), `workflow.max_rejects`(기본 2)
- 한도에 도달한 상태에서 검토자가 다시 FEEDBACK이나 REJECT를 내리면 다음과 같이 처리한다(`AgentHandler.enforce_limits`).
  - 판정을 **APPROVE로 확정**하고 남은 문제를 기록한다.
  - `ESCALATION` 메시지로 상위(Director 단계에서는 사용자)에게 알린다.
- 이유: 무한 루프를 막고, 미해결 사항을 최종 보고서와 현황 문서에 남기기 위함이다.

## 6. 의존성과 순서
- Division 작업지시(Director DAG)와 Department 작업지시(Division DAG)는 모두 `depends_on`으로 순서를 정한다.
- DAG는 `orchestration/dag.py`의 `validate_dag`로 검증한다(순환, 미지 노드, 자기 참조).
- Department 브랜치는 **작업 시작 시점의 작업용 브랜치**에서 분기한다. 따라서 선행 Department가 병합된 뒤 시작하는 Department(예: QA)는 선행 결과물을 포함한 상태에서 작업한다.

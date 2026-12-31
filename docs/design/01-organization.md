# 01. 조직 모델

## 1. 소속과 역할

| 소속 | 역할 | 메신저 주소 | 모델 | 도구 |
|---|---|---|---|---|
| Management | Director | `director` | Claude(`management_model`) | git 읽기 |
| Management | HR | `hr` | Claude | git 읽기 |
| Management | Division | `div:<division>` | Claude | git 읽기 |
| Department | Manager | `mgr:<dept>` | 자동 선택. Division을 겸임하면 Claude | git 읽기 |
| Department | Planner | `pln:<dept>` | 자동 선택 | git 읽기 |
| Team | Leader | `ldr:<dept>/<team>` | 자동 선택 | git 읽기 |
| Team | Worker | `wkr:<dept>/<team>/<worker>` | 자동 선택 | 파일 읽기/쓰기, 허용 명령 실행 |

구현: `src/domain/org.py`의 `Role`, `Tier`, `ROLE_TIER`, `OrgRegistry.division_head()`

## 2. Division 책임자 결정 규칙(`OrgRegistry.division_head`)

1. HR Division의 책임자는 `hr`이다.
   기획서의 "HR은 인사 Department 부서들에 대한 Division 역할을 담당한다"를 따른다.
2. Department가 1개인 Division의 책임자는 그 Department의 Manager(`mgr:<dept>`)이다.
   기획서의 "Division에 소속된 Department가 단 1개일경우, 해당 Department의 Manager가 Division을 담당한다"를 따른다.
3. 그 외 Division의 책임자는 Division 에이전트(`div:<id>`)이다.

`OrgRegistry.normalize()`는 조직이 바뀔 때마다 위 규칙에 맞춰 Division 에이전트를 생성하거나 제거한다.

## 3. 기본 조직(`src/domain/seed.py`)

기획서는 HR, Develop, QA, Document, Rule Department가 반드시 있어야 한다고 정한다.

| Division | Department | 책임자 |
|---|---|---|
| hr | hr | `hr` |
| engineering | develop, qa | `div:engineering` |
| governance | document, rule | `div:governance` |

필수 Department가 사라지는 변경(예: 통폐합)은 `Runtime.apply_org()`가 거부한다(`REQUIRED_DEPARTMENTS`).

## 4. 조직 레지스트리

- 저장 위치: 대상 프로젝트의 `.adw/org/registry.yaml`
- 기록 주체: Runtime의 시스템 커밋(author `adw-runtime`)이 작업용 브랜치(`adw/<run>/_base`)에 기록한다.
  따라서 조직 변경 내역이 PR에 포함되어 검토 대상이 된다.
- "파일 쓰기는 Worker만" 원칙은 LLM 에이전트에 적용된다.
  결정론적 코드인 Runtime은 예외이다.
- 사람이 읽는 조직도 `.adw/org/ORG_CHART.md`는 HR Division에 배정된 작업지시에 따라 HR Department의 Worker가 작성한다.
  기획서 HR 절의 "조직도를 문서로 작성하고 업데이트한다"를 따른다.
- run 시작 시 사용자 지정 브랜치의 레지스트리를 읽는다.
  파일이 없으면 기본 조직으로 시작한다.

## 5. 동적 조직 변경 절차

| 변경 | 제안자 | 1차 검토 | 최종 승인 | 적용 |
|---|---|---|---|---|
| Department 생성·통폐합, Division 생성 | HR (`ORG_PROPOSAL`) | — | Director (`APPROVE`/`FEEDBACK`) | Director 승인 시 `apply_changes` 실행 |
| Team 생성 | Manager (`TEAM_PROPOSAL`) | — | HR (`APPROVE`/`FEEDBACK`/`REJECT`) | HR 승인 시 `add_team` 실행 |
| Worker 생성 | Leader (`WORKER_PROPOSAL`) | Manager | HR | HR 승인 시 `add_worker` 실행 |

- 모든 제안에는 근거(`rationale`)가 필수 필드이다(`agents/schemas.py`).
- 변경은 레지스트리 사본에 적용한 뒤 다음 항목을 검증하고, 통과한 경우에만 교체·커밋한다.
  - 필수 Department가 존재하는가.
  - 모델 서열 규칙을 지키는가(`ModelRouter.validate_hierarchy`).
- HR의 피드백은 Manager를 거쳐 Leader에게 전달된다(`ManagerAgent.forward_worker_review`).
  기획서 Manager 절 4.3을 따른다.

## 6. 성능 서열 규칙(`src/llm/router.py`)

- `performance_score`는 카탈로그에 기록하는 모델의 종합 점수다.
  서열 규칙은 종합 점수만 비교한다.
  분야 점수(`scores`)는 서열 규칙에 사용하지 않고, 서열 규칙을 통과한 후보의 순위를 정할 때 사용한다(04 문서 3절).
  패키지 카탈로그의 값을 정한 방법은 04 문서 3절에 있으며, 운영자는 운영자 카탈로그(`.adw/models.yaml`)에서 값을 변경할 수 있다.
- 적용 규칙
  - Management 모델은 kind가 `anthropic` 또는 `claude_code`인 프로바이더의 모델이어야 한다.
    프로바이더 이름이 아니라 `models.providers.<name>.kind`로 판정하므로, 이름이 `anthropic`이어도 `kind: openai_compat`이면 `ModelRouter` 생성 단계에서 `SetupError`로 거부한다.
  - Department 에이전트의 점수는 Management 모델 점수보다 낮아야 한다.
  - Team 에이전트의 점수는 소속 Department Manager의 점수보다 낮아야 한다.
    Manager가 Division을 겸임하면 Management 점수보다 낮아야 한다.
- 예시(Anthropic 키만 있는 경우. 삭제한 CLI 명령 `adw models check`의 당시 출력이며, 현재는 대시보드 모델 화면의 '모델 배정 점검'으로 확인한다)
  - Director, Division: `claude-opus-5-5`(96)
  - Manager: `claude-sonnet-5`(85)
  - Planner: `claude-haiku-4-5`(70)
  - Leader, Worker: 85 미만 모델(`claude-sonnet-4-6` 80 또는 `claude-haiku-4-5` 70)

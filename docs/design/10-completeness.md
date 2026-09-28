# 10. 기능 완성도 점검표

기획서(`docs/Agent_Workflow.md`)와 승인된 설계 계획(`plan.md`)의 요구 항목을 구현 위치와 검증 테스트에 대응시킨 표이다. 점검 기준일은 2026-09-26이며, 대상은 `main`에 병합된 PR #1~#4와 이 문서를 추가한 PR이다.

## 1. 기획서 항목

| 항목 | 요구 | 구현 | 검증 |
|---|---|---|---|
| Director 1~3 | 지시 파악, HR 전파, HR 완료 대기 | `orchestration/director.py` `on_directive`·`_analyze`(모호하면 QUESTION) → `ORG_ASSESS_REQUEST`; `on_org_assessment`에서 이어감 | `tests/integration/test_e2e_run.py::test_full_workflow` |
| Director 4 | Division별 작업 지시 | `on_org_assessment`: `DispatchPlan`(DAG 검증, id 형식 검증) → `schedule()`가 `ready()` 순서로 `WORK_ORDER` 발행 | 같은 테스트(W2가 W1 이후에 시작) |
| Director 5 | Division 결과 검토, 승인/피드백 | `on_submission`: `DirectorReview`(APPROVE/FEEDBACK만), 후속 작업지시 `normalize_follow_ups` | `test_full_workflow`(W1 FEEDBACK → APPROVE), `tests/unit/test_org_and_router.py`의 follow-up 테스트 |
| Director 6 | 모든 Division 승인 시 병합 | Division 승인 시점에 Department 브랜치가 작업용 브랜치에 병합되고(`division.py`), Director는 병합 커밋의 first-parent diff를 검토 | `test_full_workflow`의 MERGE_NOTICE 순서 검증 |
| Director 7 | 사용자에게 상세 보고 | `finalize`: 최종 checks 실행 → `FinalReport` → push·PR 생성 → `FINAL_REPORT` | `test_full_workflow`(pr_url), `tests/unit/test_gitlab.py` |
| Director 8 | 워크플로우 현황 문서 작성·갱신 | `STATUS` 메시지(`log` 수신)와 `orchestration/status.py::render_status`; `adw status --export`, `/adw status`, 대시보드 "상태 문서" | `tests/unit/test_cli.py::test_status_and_cancel_do_not_need_llm_keys` |
| Division 1~5 | Department 지시, 검토(승인/거부/피드백), 병합, Director 제출, 피드백 하향 전파 | `orchestration/division.py` `DivisionLogic`: `DIVISION_PLAN`(내부 의존성), `on_submission`(REJECT 시 `reset_branch`), `MERGE_NOTICE`, `on_director_review`(`division_route_feedback`) | `test_full_workflow`, `test_department_merge_race_sends_the_leader_down_the_sync_path` |
| Division 겸임 | Department가 1개인 Division은 Manager가 담당 | `domain/org.py::division_head`; 겸임 Manager는 Management 계층으로 Claude 실행(`runtime.spec_for`) | `tests/unit/test_org_and_router.py` |
| HR 생성·통폐합·Division | Department 생성, 통폐합, Division 생성 계획 제출과 재제출 | `orchestration/hr.py::assess`, `agents/schemas.py::OrgChange`(create_department·merge_departments·create_division), `orchestration/orgchanges.py::apply_changes`, `domain/org.py::merge_departments` | `test_full_workflow`(security 생성, FEEDBACK 후 APPROVE), `test_org_and_router.py`(통폐합 시 team id 중복 방지) |
| HR Team/Worker 검토 | Manager·Leader의 생성 계획 검토 | `hr.py::on_team_proposal`, `on_worker_proposal` | `test_full_workflow`(develop-core 팀, alice·bob 생성) |
| HR 1~3 | 조직 충분성 확인, 조직도 문서화 | `assess`(sufficient), Director가 조직 변경 시 HR Division에 `ORG_CHART.md` 작업지시 추가 | `test_full_workflow`(`.adw/org/ORG_CHART.md` 존재) |
| HR의 Division 역할 | 인사 Department들의 Division 담당 | `hr.py`가 `DivisionLogic`을 위임해 `hr` Division의 WORK_ORDER·SUBMISSION 처리 | 같은 테스트 |
| Manager 1~7 | 계획 지시·검토, Team 판단·제안, Leader 지시, Worker 제안 중계, 결과 검토, 병합, 상위 제출 | `orchestration/department.py` `ManagerAgent`/`PlannerAgent`: `PLAN_REQUEST`, `manager_review_plan`, `TEAM_PROPOSAL`, `WORK_ORDER(W/d/t)`, `WORKER_PROPOSAL` 중계, `manager_review_team`, Team→Department 병합, Division 또는 Director 제출 | `test_full_workflow`(계획 FEEDBACK), `test_department_merge_race_...` |
| Planner 1~3 | 계획 작성·제출·수정 | `PlannerAgent`(`planner_plan`) | 같은 테스트 |
| Leader 1~5 | 과제 분할, Worker 제안, 결과 검토, 병합, 제출, 피드백 반영 | `orchestration/team.py` `LeaderAgent`: `TEAM_PLAN`, `WORKER_PROPOSAL`, `leader_review`, Worker→Team 병합(충돌 시 conflict 과제), 제출 | `test_full_workflow`(K1 FEEDBACK, K2 REJECT, 충돌 해결) |
| Worker 1~3 | 작업 수행·제출·수정, 유일한 파일 쓰기 | `WorkerAgent`(자기 worktree, Runtime이 커밋), `tools/permissions.py`(Worker만 쓰기 도구) | `test_full_workflow`(audit: `wkr:`만 파일 쓰기), `tests/unit/test_tools_and_git.py` |
| 역할별 성능 | Management > Department > Team | `llm/router.py::validate_hierarchy`, `Runtime.apply_org`에서 조직 변경마다 재검증 | `test_org_and_router.py`, `adw models check` |
| 흐름도 | 하향 전파와 상향 병합 순서 | 위 처리기 | `test_full_workflow`(MERGE_NOTICE: Worker→Team→Department→작업용) |
| Git 브랜치 | 작업용 → Department → Team → Worker 생성, 역순 병합, PR | `gitops/naming.py`, `gitops/service.py`(merge-tree·commit-tree·CAS), `gitops/pr.py`(GitHub·GitLab) | `test_full_workflow`, `tests/unit/test_tools_and_git.py`, `test_gitlab.py` |
| 메신저 | 사용자 지시 수신, 에이전트 간 대화 | Discord(`messaging/discord_transport.py`, slash command, 스레드, webhook 화자). Slack 대신 Discord는 사용자 결정 | `tests/unit/test_messaging.py`, E2E(InMemory) |
| 기본 Department | HR, Develop, QA, Document, Rule | `domain/seed.py::default_registry`, `Runtime.apply_org`가 필수 Department 삭제를 거부 | `test_dashboard.py::test_org_and_models_endpoints`, `test_org_and_router.py` |

## 2. 설계 계획 추가 항목

| 항목 | 구현 | 검증 |
|---|---|---|
| 내부 이벤트 저장소 없음, 메신저 이력만으로 재개 | `domain/work.py::RunView`, `Runtime.resume`, `_ensure_loaded` | `test_resume_from_messenger_history`, `test_messages_of_a_run_started_before_this_process_load_its_history_once` |
| 루프 한도·에스컬레이션 | `orchestration/base.py::enforce_limits` | `test_org_and_router.py`, E2E |
| 예산 정지·사용자 승인 | `Runtime._check_budget`, `BudgetPaused`, `/adw answer budget_usd` | `test_budget_pause_and_resume` |
| Claude 구독(Claude Code) 실행, 사용량 한도 정지·재개 | `llm/claude_code_provider.py`, `Runtime._pause_for_usage_limit` | `tests/unit/test_claude_code_provider.py` |
| 모델 카탈로그·자동 선택 | `llm/catalog.py`, `llm/router.py`, `adw models sync` | `test_org_and_router.py`, `test_cli.py` |
| 허용목록 명령, 프로세스 그룹 종료, Docker 격리 | `tools/shell.py` | `tests/unit/test_sandbox.py` |
| 설정 오류 한 줄 보고 | `config.SetupError` | `test_cli.py`, `test_factory.py` |
| CLI | `adw init/serve/dashboard/run/status/resume/cancel/org show/models list·sync·check` | `test_cli.py` |
| CI·코드 리뷰 | `.github/workflows/ci.yml`, `claude-code-review.yml`(리뷰어가 ruff·pytest 직접 실행), `claude-review-retry.yml` | PR #1~#4 |
| 관리자 대시보드 | `dashboard/` + `resources/dashboard.html`, `adw dashboard`, `adw serve --dashboard` | `tests/unit/test_dashboard.py`, `test_the_dashboard_reports_a_finished_run`; 페이지 JavaScript는 `tests/browser/test_run_page.py`(headless Chromium) |
| 대시보드에서 설정·비밀값 관리(2026-09-27 사용자 요청 2) | `dashboard/settings.py`(스키마 기반 폼, 검증 후 `.adw/config.yaml` 기록), `secrets.py`(`$ADW_HOME/secrets.yaml`, 0600, 환경 변수 내보내기), `GET/POST /api/settings`, `GET/POST /api/secrets` | `tests/unit/test_secrets.py`, `tests/unit/test_desktop.py::test_settings_*`, `test_secrets_endpoint_*`, `tests/browser/test_desktop_page.py` |
| 데스크톱 프로그램·단일 실행 파일(2026-09-27 사용자 요청 1) | `desktop/controller.py`(프로젝트 선택·초기화, 런타임 시작/중지), `desktop/app.py`(pywebview 창 또는 브라우저), `adw desktop`, `scripts/build_desktop.py`(PyInstaller onefile) | `tests/unit/test_desktop.py`(런타임 시작·중지·실패 보고), `tests/browser/test_desktop_page.py`(페이지 흐름), Linux 빌드 `dist/adw-desktop` 실행 검증(09 문서 8절) |

## 3. 이 환경에서 검증하지 못한 항목
- 실제 LLM 호출(API 키 없음)과 Discord 게이트웨이 연동(discord.com 차단): 프로바이더와 전송 계층은 모의 객체로만 검증했다. 실연동 절차는 `09-operations.md` 2~3절에 있다.
- Docker 데몬 실행: `tests/unit/test_sandbox.py`는 가짜 docker 스크립트로 CLI 호출 인자와 정리 경로만 검증한다.

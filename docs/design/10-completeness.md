# 10. 기능 완성도 점검표

기획서(`docs/Agent_Workflow.md`)와 승인된 설계 계획(`plan.md`)의 요구 항목을 구현 위치와 검증 테스트에 대응시킨 표이다. §1~§3의 점검 기준일은 2026-09-26(대상: `main`에 병합된 PR #1~#4와 이 문서를 추가한 PR)이고, §4(적대적 검증 후속 과제)는 2026-09-30~10-01 기준이다.

## 1. 기획서 항목

| 항목 | 요구 | 구현 | 검증 |
|---|---|---|---|
| Director 1~3 | 지시 파악, HR 전파, HR 완료 대기 | `orchestration/director.py` `on_directive`·`_analyze`(모호하면 QUESTION) → `ORG_ASSESS_REQUEST`; `on_org_assessment`에서 이어감 | `tests/integration/test_e2e_run.py::test_full_workflow` |
| Director 4 | Division별 작업 지시 | `on_org_assessment`: `DispatchPlan`(DAG 검증, id 형식 검증) → `schedule()`가 `ready()` 순서로 `WORK_ORDER` 발행 | 같은 테스트(W2가 W1 이후에 시작) |
| Director 5 | Division 결과 검토, 승인/피드백 | `on_submission`: `DirectorReview`(APPROVE/FEEDBACK만), 후속 작업지시 `normalize_follow_ups` | `test_full_workflow`(W1 FEEDBACK → APPROVE), `tests/unit/test_org_and_router.py`의 follow-up 테스트 |
| Director 6 | 모든 Division 승인 시 병합 | Division 승인 시점에 Department 브랜치가 작업용 브랜치에 병합되고(`division.py`), Director는 `view_diff(base='<commit>^1', head='<commit>')` 도구로 병합 커밋의 first-parent diff를 검토하도록 지시받는다(`director.py`의 'How to inspect') | `test_full_workflow`의 MERGE_NOTICE 순서 검증 |
| Director 7 | 사용자에게 상세 보고 | `finalize`: 최종 검증 실행(03 문서 7절) → `FinalReport` → push·PR 생성 → `FINAL_REPORT` | `test_full_workflow`(pr_url), `tests/unit/test_gitlab.py` |
| Director 8 | 워크플로우 현황 문서 작성·갱신 | `STATUS` 메시지(`log` 수신)와 `orchestration/status.py::render_status`; `/adw status`, 대시보드 "상태 문서"(`GET /api/runs/{run}`의 `status_markdown`) | `tests/unit/test_dashboard.py::test_actions_post_to_the_messenger_and_resume_needs_the_live_process`, `tests/unit/test_perf_regressions.py` |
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
| 역할별 성능 | Management > Department > Team | `llm/router.py::validate_hierarchy`, `Runtime.apply_org`에서 조직 변경마다 재검증, 대시보드 모델 화면의 '모델 배정 점검'(`dashboard/data.py::model_check`) | `test_org_and_router.py`, `tests/unit/test_dashboard.py::test_a_model_check_with_a_hierarchy_violation_is_not_ok` |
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
| Claude 구독(Claude Code) 실행, 사용량 한도 정지·재개 | `llm/claude_code_provider.py`, `orchestration/pauses.py::ProviderPauses.pause_for_usage_limit` | `tests/unit/test_claude_code_provider.py` |
| 모델 카탈로그·자동 선택 | `llm/catalog.py`, `llm/router.py`, 대시보드 모델 화면의 '프로바이더 모델 동기화'(`dashboard/routes_models.py`, `llm/catalog.py::add_unscored_models`) | `test_org_and_router.py`, `tests/unit/test_config_edge_cases.py::test_discovered_models_are_added_unscored_to_the_operator_catalog`, `tests/unit/test_dashboard.py::test_model_sync_adds_what_the_providers_list_to_the_operator_catalog` |
| 허용목록 명령, 프로세스 그룹 종료, Docker 격리 | `tools/shell.py` | `tests/unit/test_sandbox.py` |
| 설정 오류 한 줄 보고 | `errors.SetupError` | `tests/unit/test_config_edge_cases.py::test_a_configuration_file_that_cannot_be_used_is_one_setup_error_naming_the_file`, `test_factory.py` |
| 실행 진입점 | 데스크톱 프로그램 `adw-desktop`(`desktop/app.py::main`, 옵션은 `adw-desktop --help`). CLI(`adw` 명령, `src/cli.py`)는 2026-12-09에 삭제했고 명령별 대체 방법은 09 문서 4절에 있다 | `tests/unit/test_desktop.py` |
| CI·코드 리뷰 | `.github/workflows/desktop-build.yml`(Windows·macOS·Linux 단일 실행 파일, 수동·태그), `claude-code-review.yml`(리뷰어가 ruff·pytest 직접 실행), `claude-review-retry.yml`. 린트·테스트 워크플로(`ci.yml`)는 삭제했다(사용자 결정, 2026-12-12, `open-questions.md` 2절 14번) | PR #1~#4 |
| 관리자 대시보드 | `dashboard/` + `resources/dashboard.html`. 데스크톱 프로그램이 루프백 주소에서 제공한다(에이전트 실행 방식과 관찰 전용 방식) | `tests/unit/test_dashboard.py`, `test_the_dashboard_reports_a_finished_run`; 페이지 JavaScript는 `tests/browser/test_run_page.py`와 `tests/browser/test_desktop_page.py`(headless Chromium) |
| 대시보드에서 설정·비밀값 관리(2026-09-27 사용자 요청 2) | `dashboard/settings.py`(스키마 기반 폼, 검증 후 `.adw/config.yaml` 기록), `secrets.py`(`$ADW_HOME/secrets.yaml`, 0600, 환경 변수 내보내기), `GET/POST /api/settings`, `GET/POST /api/secrets` | `tests/unit/test_secrets.py`, `tests/unit/test_desktop.py::test_settings_*`, `test_secrets_endpoint_*`, `tests/browser/test_desktop_page.py` |
| 데스크톱 프로그램·단일 실행 파일(2026-09-27 사용자 요청 1) | `desktop/controller.py`(프로젝트 선택·초기화, 런타임 시작/중지), `desktop/app.py`(pywebview 창 또는 브라우저, 명령 `adw-desktop`), `desktop/build.py`(PyInstaller onefile) | `tests/unit/test_desktop.py`(런타임 시작·중지·실패 보고), `tests/browser/test_desktop_page.py`(페이지 흐름), Linux 빌드 `dist/adw-desktop` 실행 검증(09 문서 8절) |

## 3. 이 환경에서 검증하지 못한 항목
- Discord 게이트웨이 연동(discord.com 차단): 전송 계층은 모의 객체로만 검증했다. 실연동 절차는 `09-operations.md` 2~3절에 있다. 실제 LLM 호출은 2026-10-10~11에 `claude_code` 프로바이더(Claude Code 로그인, API 키 없음)로 데모 저장소 run 2건을 끝까지 수행해 검증했다(09 문서 8절의 run 표). `anthropic`·`openai_compat`·`gemini` 프로바이더의 실제 호출은 여전히 미검증이다.
- Docker 데몬 실행: `tests/unit/test_sandbox.py`는 가짜 docker 스크립트로 CLI 호출 인자와 정리 경로만 검증한다.

## 4. 적대적 검증(2026-09-30) 후속 과제
6단계 회귀 검증(보안·버그·성능·아키텍처·코드 품질·문서)에서 확인되었으나 이번 범위에서 수정하지 않은 항목이다. 각 항목의 근거 위치와 미수정 사유를 함께 둔다. 우선순위는 검증 에이전트 두 개의 교차 검토에서 합의된 값이다.

| 우선순위 | 항목 | 현재 상태와 근거 | 제안 |
|---|---|---|---|
| P3 | 판정 핸들러의 `reply_to` 멱등성 | 재처리 시 같은 SUBMISSION에 두 번 판정하지 않는 가드는 Director(`director.py::on_submission`)에만 있다. 다른 판정 핸들러는 메시지가 ack 전에 두 번 처리되면 LLM 판정을 다시 실행할 수 있다(비용 낭비, 판정 자체는 일관됨). | 핸들러 공통 기반(`orchestration/base.py`)에 "내 REVIEW가 이미 `reply_to`로 존재하면 건너뜀"을 두고, 같은 SUBMISSION 2회 처리 테스트를 역할별로 추가한다. REJECT 경로는 브랜치 리셋을 동반하므로 복구 의미를 먼저 정한다. |
| P3 | 한 Discord 길드에 두 프로젝트 | 봉투에 프로젝트 식별자가 없어 두 런타임이 같은 길드를 쓰면 서로의 run을 처리한다(`discord_transport.py::_ingest`는 채널을 구분하지 않음). 운영 지침은 프로젝트당 길드 하나(09 문서 2절 6항). | `Envelope.project` 필드(하위 호환: 없으면 현재 프로젝트로 간주)와 전송 계층 필터. 메시지 이력 형식 변경이므로 Discord 실연동 검증이 필요하다. |
| P3 | 프로바이더 kind 레지스트리 | 새 LLM 프로바이더 kind는 `config.py`, `agents/factory.py`, `secrets.py`, `dashboard/settings.py`, `dashboard.html`의 분기를 함께 수정해야 한다. kind의 값은 `llm/base.py`의 `KIND_*` 상수로 선언했고 Python 모듈의 분기는 이 상수를 참조한다(4.4절). | kind → (프로바이더 클래스, 필요한 비밀값 이름, 표시 이름) 표 하나를 `llm/`에 두고 나머지가 그 표를 읽게 한다. |
| P3 | 메신저 경계의 오류 유형·재시도 | `ack` 실패 한 번이 메시지를 unacked로 남겨 재개 시 LLM 턴 전체를 다시 실행한다(`runtime.py::_mailbox`). | 전송 계층 예외를 `MessengerError`로 통일하고 `ack`·`post`에 한정된 재시도를 둔다. |
| P3 | 대시보드 단일 페이지 구조 | `dashboard.html`은 라우트 하나가 라우트 표·로드·렌더·바인딩 4곳에 흩어지고, 전체 재렌더가 입력 보존 우회 장치를 요구한다. | 페이지를 라우트별 모듈(`resources/dashboard/*.js`)로 나누고 부분 갱신으로 바꾼다. 브라우저 테스트(`tests/browser`)가 회귀를 잡는다. |
| P3 | 대시보드가 `Runtime` 전체를 요구 | 관찰 전용 모드도 `build_runtime(require_providers=False)`로 실행기·라우터·핸들러를 만든다(`desktop/controller.py::_start`). | 대시보드가 필요로 하는 읽기 인터페이스(`view`, `list_runs`, 설정)를 프로토콜로 분리하고 관찰 모드는 메신저와 git만으로 채운다. |
| P3 | `Runtime`의 명령 응답 문장 | `answer`·`cancel`·`status`가 슬래시 명령과 대시보드에 그대로 보이는 문장을 만든다(프레젠테이션이 런타임에 있음). | 결과를 구조화된 값으로 돌려주고 문장은 전송 계층·대시보드가 만든다. |
| P3 | 조립 코드 중복 | 해소: `cli.py`를 삭제하여(2026-12-09) 메신저 생성, 설정 로드, 런타임 조립을 순서대로 호출하는 코드는 `desktop/controller.py` 한 곳에만 있다. 비밀값 export와 설정 로드의 순서는 `secrets.py::load_config`로, 런타임 생성과 메신저의 명령 연결은 `agents/factory.py::build_app`으로 통일했다(4.4절). 메신저 생성은 `messaging/factory.py`에 있다. | 조립 전체를 함수 하나로 통합하려면 컨트롤러의 transport 재사용, 로그 파일 교체, 시작 실패 시 메신저 종료를 호출자가 전달하는 형태로 변경해야 한다. |
| P3 | `Runtime`의 LLM 호출과 위임 메서드 | `runtime.py`와 `server.py`를 책임별 모듈로 분리했다(4.4절). `Runtime`에는 라우팅·수명주기·재개와 함께 LLM 호출(`llm`, `rules_text`, `worker_limits`, `_check_budget`)이 남아 있고, 분리한 객체의 메서드를 같은 이름으로 위임하는 메서드가 있다. | LLM 호출을 별도 객체로 분리하고, 핸들러와 테스트가 위임 메서드 대신 분리한 객체를 호출하게 한다. 테스트가 `rt._process`·`rt.handlers`에 의존하므로 공개 이름을 먼저 정한다. |
| P3 | 설정 항목 추가 비용 | 설정 항목 하나를 추가하면 `config.py`, `dashboard/settings.py`(라벨), `data.py::config_summary`, 페이지, 문서 08을 함께 고쳐야 한다. | pydantic 필드의 `description`을 라벨·요약의 단일 출처로 쓰고 `config_summary`는 모델을 순회한다. |
| P3 | 패키징이 파일 배치에 묶임 | `agents/prompts/`에 `__init__.py`가 없어 frozen 환경의 `importlib.resources` 동작이 검증되지 않았다. PyInstaller 엔트리는 패키지 밖의 사본(`scripts/adw_desktop_entry.py`)에서 패키지의 `src/desktop/__main__.py`로 변경했다(2026-12-08). | 프롬프트 디렉터리를 정규 패키지로 만든다(Windows·macOS 빌드 PR에서 확인). |
| P3 | 테스트가 비공개 멤버에 의존 | 테스트가 `Runtime._process`·`_ensure_loaded`·`_build_context`, `DiscordMessenger._ingest`를 직접 호출하고 `RunList._runs`·`_runs_at`에 값을 대입하며, 운영 모듈에 테스트 훅(`pause_after`, `detach`)이 있다. | `process_one(stored)`·`ensure_loaded(run)`을 공개 API로 승격하고 픽스처를 `tests/conftest.py`로 모은다. |
| P3 | `RunView` 재생성 | 핸들러 하나가 한 턴에 `RunView`를 3~6회 만들고, 생성마다 전체 이력을 색인한다. 측정값은 작다(5,000건 run에서 밀리초 단위). | 메시지 수·마지막 id를 키로 한 캐시(대시보드 개요와 같은 방식)를 `Runtime.view`에 둔다. |
| P3 | Windows 명령 파싱·프로세스 종료 | `shlex.split`(POSIX 규칙)과 `os.killpg`(POSIX 전용 가드)가 `orchestration/delivery.py`·`tools/shell.py`에 있다. Windows 빌드는 이 환경에서 검증하지 못했다. | `tools/shell.py`에 플랫폼별 `split_command`·`terminate_tree` 헬퍼를 두고 Windows에서 테스트를 실행하여 검증한다. |
| P3 | Discord 전송률 버킷과 ack | 웹훅 버킷 키가 채널 단위이고 ack(리액션)도 메일박스 안에서 0.5건/초를 기다린다. 최악 경우(연속 게시 52건) 94초 지연이나 실제 run에서는 게시가 LLM 턴 간격으로 분산된다. | 스레드별 버킷과 ack 배치(별도 태스크)로 바꾼다. |
| P3 | run 상세 폴링 전송량 | `/api/runs/<run>`이 5초마다 전체 응답(5,000건 run에서 약 392 KB)을 보낸다. git 호출은 3회로 사소하다. | `since=<message_id>` 증분 응답 또는 ETag를 둔다. |

### 4.1 5단계(코드 품질) 검증에서 미룬 항목
감사자 I(가독성·유지보수성)와 J(견고성·일관성)의 교차 검토 결과 중 이번 커밋에 넣지 않은 항목이다. 수정한 항목은 커밋 메시지와 `tests/integration/test_quality_regressions.py`에 근거를 두었다.

| 우선순위 | 항목 | 현재 상태와 근거 | 제안 |
|---|---|---|---|
| P3 | 도구 오류 표현의 이원화 | `tools/fs.py`·`tools/gitread.py`는 일부 실패를 `"error: ..."` 문자열(모델에는 `is_error=False`)로, 나머지는 `ToolDenied` 예외(`is_error=True`)로 돌려준다. | `ToolError` 예외로 통일한다. `tests/unit/test_tools_and_git.py`의 문자열 단언 2곳과 모델이 보는 `is_error` 값이 바뀌므로 별도 커밋에서 테스트와 함께 바꾼다. |
| P3 | 메시지 이력 payload의 dict 직접 색인 | `director.py`·`division.py`·`team.py`가 REVIEW·PLAN payload를 `dict`로 직접 읽고, 다른 경로는 pydantic으로 재검증한다. 같은 코드가 쓰고 읽으므로 현재 결함은 없다. | payload 스키마(`agents/schemas.py`)의 `model_validate`를 읽기 경로에도 적용한다(5개 모듈 변경). |
| P3 | 동기 파일 입출력 | `tools/fs.py`의 read/write/edit와 `GitService.files_with_markers`가 이벤트 루프를 막는다. 측정값은 50 MB 파일 기준 0.1초로 3단계에서 고친 `list_files`보다 훨씬 작다. | `asyncio.to_thread`로 감싼다. |
| P3 | 프로바이더별 일시 오류 판정 불일치 | Anthropic, Claude Code, Gemini 어댑터는 `llm/base.py`의 `is_retryable_status`로 재시도할 상태 코드를 판정한다(4.4절). OpenAI 호환 어댑터는 SDK의 예외 클래스로 분류하므로 408과 409 응답을 재시도하지 않는다(`llm/openai_compat_provider.py`의 `complete`). | OpenAI 호환 어댑터도 `APIStatusError`의 상태 코드를 `is_retryable_status`로 판정한다. 재시도 대상이 늘어나는 동작 변경이므로 테스트와 함께 별도 커밋으로 변경한다. |
| P3 | 대시보드 페이지의 전체 재렌더 | 5초마다 `innerHTML` 전체 교체와 리스너 재바인딩. 이번에 `load()` 중복 실행 방지와 `S.refresh` 선언만 반영했다. | 4절 "대시보드 단일 페이지 구조" 항목과 함께 처리한다. verdict 칩·option 목록·dirty 표시 템플릿 헬퍼 추출 포함. |
| P3 | 내부 API의 타입 주석 | pyright strict 기준 매개변수 타입 누락 21건, 제네릭 인자 누락 16건(핸들러 `__init__(rt)`, `apply_org(mutate)`, `server.py`의 `runtime`/`controller`, `asyncio.Task` 등). | 경계 시그니처부터 주석을 채우고 `pyproject.toml`의 pyright 설정을 `standard`에서 단계적으로 올린다. |
| P3 | 시간 기반 테스트 | `tests/unit/test_dashboard.py`의 `sleep` 기반 순서 의존 2곳(그 외 `sleep` 사용은 상한이 있는 폴링으로 확인됨). | `asyncio.Event` 기반 동기화로 바꾼다. |
| P3 | 테스트 품질 | `pytest.raises`에 `match`가 없는 단언, 공개 함수 중 테스트가 없는 경로(`health()`의 live 경로, `org_of`), 비공개 멤버 조작(4절 항목과 동일). | 부정 경로 테스트를 보강하고 `match`를 채운다. |
| P3 | 팀에 Worker가 없는 경우 | `team.py`의 충돌 해결 과제 생성이 `team.workers[0]`을 읽는다. 조직 모델이 Worker 없는 팀을 허용하는지에 따라 `IndexError` 가능성이 있다(두 감사자 모두 범위 밖으로 표시). | `OrgRegistry.add_team`이 최소 1명을 보장하는지 확인하고, 아니면 `WORKER_PROPOSAL` 경로로 돌린다. |

### 4.2 6단계(문서) 검증에서 미룬 항목
| 우선순위 | 항목 | 현재 상태와 근거 | 제안 |
|---|---|---|---|
| P3 | 절 번호 평문 참조 | 문서 간 참조가 "09 문서 7절"처럼 절 번호 평문이다(9곳 이상). 절이 추가되면 참조가 조용히 어긋난다. | 절 제목에서 파일 경로 괄호를 본문으로 내려 앵커를 안정화하고 `[09 §7](09-operations.md#7-관리자-대시보드)` 형태의 링크로 바꾼다. |
| P3 | 후속 과제 표의 번호·선행 조건 | 4절의 행에 식별 번호와 선행 조건 열이 없어 착수 순서를 정하기 어렵다. | `F-1…` 번호와 "영향 범위·선행 조건" 열을 추가한다. |
| P3 | 용어 대응표 범위 | 00 문서의 용어 대응표는 5개 항목이다. 판정·메시지 유형·역할 전체의 한국어·영어 대응은 02·03 문서에 흩어져 있다. | 00 문서의 표를 전체 용어로 확장한다. |

이번 단계에서 수정한 항목(메신저 팩토리, `CommandSink` 이동, `RunContext`·프롬프트 조립 분리, 조직 변경의 커밋 선행, Management 모델의 프로바이더 kind 검사, 실행기 턴 루프의 사용량 한도 변환, `RunView.issued_items`/`open_questions` 통합, `naming.run_prefix`, 대시보드 개요 캐시 초기화, `errors.py`)은 커밋 메시지와 `tests/integration/test_architecture_regressions.py`에 근거를 두었다.

### 4.3 2차 테스트 준비(2026-10-16)에서 처리한 항목과 남긴 과제
1차 테스트(09 문서 8절)에서 드러난 무인 운영 차단 결함 4건을 처리했다: (1) 프로세스 밖에 이력을 남기지 않는 `memory` 메신저 → 메시지 이력 파일 `messenger.type: file`과 git 미러(02 문서 7절, 06 문서 5절), (2) 재시작 후 수동 재개와 일시 오류 재시도 소진 후 수동 재개 → 시작 시 자동 재개와 프로바이더 쿨다운(06 문서 3절), (3) 런타임 전체에 걸리던 사용량 한도 정지 → 프로바이더별 정지(04 문서 2절), (4) 파일로 남지 않던 턴·도구 호출 → 트레이스·로그 파일(04 문서 1절, 07 문서 1절). 검증: `tests/unit/test_file_messenger.py`, `test_ledger_mirror.py`, `test_runtime_pauses.py`, `test_trace.py`, `tests/integration/test_unattended.py`.

| 우선순위 | 항목 | 현재 상태와 근거 | 제안 |
|---|---|---|---|
| P2 | 재처리로 인한 중복 게시 | 4절 첫 항목과 같다. 자동 재개가 늘어 ack 전 중단 → 재처리 경로가 더 자주 실행된다(미러 간격 안의 메시지 유실 포함). | 게시 전 결정적 메시지 id(run·수신자·reply_to·종류 해시)와 메시지 이력의 중복 검사. |
| P3 | Worker worktree 미러 없음 | 기기 교체 시 커밋되지 않은 Worker 작업이 사라지고 TASK가 마지막 커밋에서 다시 실행된다(06 문서 5절). | Worker 턴 종료마다 worktree를 커밋·push하는 선택지(`git.push_worker_turns`). |
| P3 | 이력 파일의 성장 | run당 파일 하나에 모든 봉투와 ack가 누적된다. 압축·정리 없음. | 완료된 run의 파일을 `archive/`로 옮기고 `list_runs`가 최근 N개만 읽게 한다. |
| P3 | Windows 이력 디렉터리 락 | `fcntl`이 없어 두 번째 서빙 프로세스를 거부하지 못한다. | `msvcrt.locking` 또는 lock 파일의 pid 검사. |
| P3 | 정지 중인 run의 상태 표시 | run 하나가 두 프로바이더를 기다리면 개요 행은 첫 정지만 보여 준다(`_paused_providers`). | 행에 정지 목록 전체를 둔다. |
| P3 | 쿨다운 실패의 오류 목록 누적 | 재시도 소진마다 `Runtime.errors`에 항목이 남아(ERROR 메시지와 별도) 장기 운영에서 목록이 자동 회복된 오류로 채워진다. | 자동 회복된 항목은 다음 성공 시 제거하거나 별도 집계로 뺀다. |

### 4.4 코드 규칙 적용 리팩토링(2026-12-04~05)에서 처리한 항목
CLAUDE.md의 코드 규칙(re-export 금지, 코드 일관성, 하드코딩 금지, 모듈 분리, 공개 범위)을 적용하면서 4절과 4.1절의 항목 가운데 다음을 처리했다.
메시지 이력 파일과 Discord에 기록되는 문자열 값은 변경하지 않았다.

| 항목 | 처리 내용 | 근거 |
|---|---|---|
| 에이전트 주소·work item 파싱(4절) | 주소와 팀 unit의 상수·조립·파싱 함수를 `domain/address.py`에, work item id의 조립·파싱 함수를 `domain/work.py`에 두고 나머지 모듈이 호출한다. 제안한 `Address` 클래스 대신 함수로 구현했다. | `tests/unit/test_address.py`, `tests/unit/test_work_items.py` |
| 프로바이더 kind 레지스트리(4절) | kind의 값을 `llm/base.py`의 `KIND_*` 상수로 선언했다. kind별 분기를 표 하나로 통합하는 과제는 4절에 남아 있다. | `tests/unit/test_config_edge_cases.py`의 `test_the_named_kinds_are_the_values_the_configuration_accepts` |
| 프로바이더별 일시 오류 판정 불일치(4.1절) | Anthropic, Claude Code, Gemini 어댑터가 `llm/base.py`의 `is_retryable_status`를 함께 사용한다. OpenAI 호환 어댑터의 차이는 4.1절에 남아 있다. | `tests/unit/test_llm_consistency.py` |
| 잘림 길이 리터럴(4.1절) | 요약 길이는 `domain/envelope.py`의 `SUMMARY_CHARS`로, 그 밖의 길이는 사용하는 모듈의 이름을 붙인 상수로 선언했다. | `grep -rnE "\[:[0-9]{2,}\]" --include='*.py' src`의 결과가 0건이다(2026-12-08). |
| Discord 상수(4.1절) | `messaging/discord_transport.py`의 `_REPLY_LIMIT`, `_READY_TIMEOUT`, `_AUTO_ARCHIVE_MINUTES`로 선언했다. | `tests/unit/test_messaging_consistency.py` |
| 조립 코드 중복(4절) | 비밀값 export 뒤에 설정을 읽는 순서를 `secrets.py::load_config`로, 런타임 생성과 메신저의 명령 연결을 `agents/factory.py::build_app`으로 통일했다. 제안한 함수 하나 대신 두 개로 나누었다. `load_config`를 `agents/factory.py`에 두면 `adw status`와 `adw cancel`(당시의 CLI 명령)이 프로바이더 조립 모듈까지 import하기 때문이다. 진입점별 호출 순서는 2026-12-09에 `cli.py`를 삭제하여 데스크톱 컨트롤러 한 곳에만 있다(4절). | `tests/unit/test_secrets.py`의 `test_a_starting_process_reads_its_configuration_with_the_saved_secrets_in_effect`, `tests/unit/test_factory.py`의 `test_only_a_serving_runtime_receives_the_commands_of_its_messenger` |
| `runtime.py`·`server.py` 분할(4절) | `runtime.py`의 프로바이더 정지, 실패 정책, 조직 변경, 전달, 사용자 명령을 `orchestration/pauses.py`·`failures.py`·`orgops.py`·`delivery.py`·`commands.py`로 분리했다. `server.py`의 요청 검사, 오류 응답, run 목록, 라우트를 `dashboard/guard.py`·`jsonapi.py`·`run_list.py`·`routes_*.py`로 분리했다. `Runtime`의 공개 메서드 이름과 대시보드의 URL은 변경하지 않았다. 분리한 모듈의 로그는 그 모듈의 이름을 logger 이름으로 기록한다(`src.orchestration.pauses`, `src.dashboard.jsonapi` 등). LLM 호출의 분리는 4절에 남아 있다. | `tests/unit/test_runtime_collaborators.py`, `tests/unit/test_dashboard.py` |
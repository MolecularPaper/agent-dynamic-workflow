# 00. 개요 — 동적 에이전트 워크플로(ADW)

## 1. 목적

ADW는 기획서 [`docs/spec/requirements.md`](../spec/requirements.md)를 구현한 시스템이다.
대상 프로젝트(git 저장소)에 적용하며, AI 에이전트 조직이 다음 작업을 수행한다.

- 사용자 지시를 받아 워크플로를 동적으로 구성한다.
- 작업을 계획하고, 수행하고, 검증한다.
- 결과를 사용자가 지정한 브랜치에 Pull Request로 제출한다.

## 2. 핵심 설계 원칙

| 원칙 | 내용 | 근거 |
|---|---|---|
| 메신저 단일 통신 | 에이전트 간 지시, 제출, 검토, 제안, 판정, 질의는 모두 Discord 메시지로만 전달한다. 프로세스 내부의 직접 호출은 없다. | 사용자 결정(2026-09-23): 내부 이벤트 저장소 금지, 메신저 소통 |
| 별도 저장소 없음 | 영속 상태는 ① 메신저 이력과 ② git(산출물·브랜치·조직 레지스트리) 두 곳뿐이다. | 사용자 결정 |
| 절차는 코드, 판단은 LLM | 지시 → 계획 → 검토 → 병합 순서는 결정론적 코드로 고정한다. 조직 구성, 작업 분해, 판정은 LLM이 결정한다. | 재현성과 검증 가능성 확보 |
| Management는 Claude 전용 | Director, Division, HR(그리고 Division을 겸임하는 Manager)은 Claude 모델로만 실행한다. | 사용자 결정 |
| 하위 계층은 자동 모델 선택 | Manager, Planner, Leader, Worker는 요구사항에 따라 모든 가용 프로바이더의 모델 중에서 선택한다. | 사용자 결정 |
| 성능 서열 강제 | 모델 성능은 Management > Department > Team 순서여야 한다. | 기획서 "역할별 성능" |
| 파일 쓰기는 Worker만 | Worker 이외의 에이전트에는 쓰기 도구를 부여하지 않는다. | 기획서 Worker 절 |

## 3. 구성 요소

```text
Discord 서버 ──(gateway 수신 / webhook 게시)── ADW Runtime
                                               ├─ Message Router: 수신 주소별 mailbox(직렬 처리)
                                               ├─ Role Handlers: Director / HR / Division / Manager / Planner / Leader / Worker
                                               ├─ Agent Executor: 프로바이더 중립 tool loop
                                               │    └─ LLM Providers: Anthropic / OpenAI 호환 / Gemini
                                               ├─ Model Router + Catalog: 모델 선택과 성능 서열 검증
                                               ├─ Tool Registry: 역할별 도구, 경로 샌드박스
                                               └─ GitOps: 브랜치·worktree·merge-tree 병합·PR
```

## 4. 문서 목록

| 문서 | 내용 |
|---|---|
| [01-organization](01-organization.md) | 조직 모델, 역할, 동적 조직 변경 |
| [02-messaging-protocol](02-messaging-protocol.md) | 메시지 봉투, 유형, 라우팅, Discord 채널 구조 |
| [03-workflow](03-workflow.md) | 단계별 흐름, 판정 의미론, 루프 한도 |
| [04-agent-runtime](04-agent-runtime.md) | 실행기, 프로바이더, 모델 라우터, 도구 |
| [05-git-strategy](05-git-strategy.md) | 브랜치 명명, 병합, 충돌 해결, PR |
| [06-recovery](06-recovery.md) | 상태 도출, 멱등성, 재개, 핸들러 실패 처리와 문제 진단 |
| [07-security-cost](07-security-cost.md) | 보안 경계, 비용 통제 |
| [08-configuration](08-configuration.md) | 설정 파일과 환경 변수 |
| [09-operations](09-operations.md) | 설치, Discord 설정, 운영 절차, 관리자 대시보드, 검증 한계 |

### 용어 대응

| 한국어 | 식별자·영어 | 설명 |
|---|---|---|
| 작업지시 | `WORK_ORDER`, work order | Division이 Department에 보내는 지시다(02 문서). |
| 작업용 브랜치 | run branch, `adw/<run>/_base` | PR의 head가 되는 run 단위 통합 브랜치다(05 문서). |
| 부서, 부서장 | Department, Manager | 문서는 Department·Manager로 통일한다. |
| 재개 | resume(`/adw resume`, `/api/runs/{run}/resume`) | 미처리(ack되지 않은) 메시지의 재전달이다. |
| 데스크톱 프로그램 | `adw-desktop`, `src/desktop/` | 관리자 대시보드를 창이나 브라우저로 제공하고 런타임을 시작·중지하는 유일한 실행 진입점이다(09 문서 8절). |
| 배달 실패 | dead letter, `RunView.dead_letters` | 처리에 실패하여 ack되지 않은 채 남아 있고 런타임이 스스로 다시 시도하지 않는 메시지다(06 문서 6절). |
| 문제, 조치 | 문제 코드(`src/problems.py`), `Action`(`src/diagnosis.py`) | 문제는 원인이 ADW 밖에 있어 운영자가 해결해야 하는 실패이고, 조치는 대시보드가 그 문제에 제공하는 버튼이다(06 문서 6절, 09 문서 7절). |
| 실행 방식 | `serve`(에이전트 실행), `observe`(관찰 전용) | 데스크톱 프로그램이 런타임을 시작하는 방식이다. `serve`는 이 프로세스가 run을 처리하고, `observe`는 메신저 이력과 git만 읽는다(09 문서 7절). |
| 메시지 이력 파일, 이력 미러 | `messenger.type: file`, `ledger`, `LedgerMirror` | run마다 봉투와 ack를 기록하는 JSONL 파일과, 그 디렉터리를 원격 저장소의 브랜치에 복사하는 장치다(02 문서 7절, 06 문서 5절). 식별자와 경로의 `ledger`는 그대로 사용한다. |
| 최종 검증 | final checks, `check_commands` | 모든 작업지시가 승인된 뒤 작업용 브랜치에서 실행하는 테스트·린트 명령이다. Director가 작업 분배 계획에서 정한다(03 문서 7절). |
| 화면 문구, 문구 파일 | `t`(`src/i18n.py`), `src/locales/<언어>.json` | 화면 문구는 ADW가 운영자에게 표시하는 글이고, 문구 파일은 언어마다 하나씩 두어 화면 문구를 저장하는 JSON 파일이다(09 문서 7절). |
| 빌드, 빌드 번호 | `BuildInfo`(`src/build_info.py`), `number` | 빌드는 Desktop build 워크플로의 실행 하나가 만든 실행 파일이고, 빌드 번호는 그 실행의 번호(`run_number`)다. 프로그램 업데이트는 버전이 아니라 빌드 번호로 새 빌드를 판정한다(09 문서 8절). |
| 프로그램 업데이트, 인계 | `Updater`(`src/desktop/updater.py`), handover(`src/desktop/handover.py`) | 프로그램 업데이트는 실행 중인 데스크톱 프로그램을 종료하지 않고 새 빌드로 교체하는 기능이고, 인계는 새 프로세스가 이전 프로세스의 포트와 run을 넘겨받는 절차다(09 문서 8절). |
| 업데이트 이력 | `src/desktop/history.py`, `/api/app/history` | 버전마다 그 버전에 병합된 PR의 제목을 나열한 목록이다. 빌드할 때 git 이력에서 추출하여 실행 파일에 포함한다(09 문서 8절). |

## 5. 구현 위치

| 영역 | 경로 |
|---|---|
| 공통 예외 | `src/errors.py` (`SetupError`와 그 문제 코드 `problem`; `UpdateError`는 `SetupError`의 하위 클래스이며 프로그램 업데이트를 중지시키는 오류로 메시지는 업데이트 화면에 표시하는 오류 문장이다; 사용하는 모듈이 `src.errors`에서 직접 import한다) |
| 문제 진단 | `src/problems.py`(문제 코드 상수), `src/diagnosis.py`(`diagnose`: 예외에서 문제 코드를 판별, `Diagnosis.describe`: 화면에 표시할 제목·원인·조치 목록, `describe_record`: 이력에 기록한 진단을 화면 표시로 변환), `src/preflight.py`(`start_errors`: 런타임 시작을 막는 문제를 한 번에 수집, `login_warning`: Claude Code 로그인 점검) |
| 오류 문구 | `src/explain.py` (`validation_problems`: pydantic 검증 오류를 화면 언어의 문장으로 변환, `explain_read_failure`: 파일을 읽지 못한 이유를 파일 내용 없이 설명) |
| 화면 문구 | `src/i18n.py`(`t`: 키와 값으로 현재 화면 언어의 문구를 반환, `set_language`·`language`: 화면 언어 변경과 조회, `language_for`: 로케일 이름 목록에서 문구 파일이 있는 첫 언어를 선택하고 없으면 `en`을 반환, `languages`: 언어 코드와 그 언어의 이름 목록, `catalog_text`: 페이지에 제공하는 문구 파일의 원문), `src/locales/`(`ko.json`, `en.json`: 한국어와 영어 문구 파일) |
| 시각 표기 | `src/clock.py` (`utc_now`, `utc_iso`: 메시지 이력, trace, 대시보드에 기록하는 UTC ISO 8601 문자열) |
| 패키지 버전 | `src/version.py`(`package_version`: 설치된 ADW 패키지의 버전. 실행 파일에는 패키지 메타데이터가 없으므로 실행 파일에서는 빌드가 기록한 버전(`src/build_info.py`)을 반환하며 이전에는 `"0"`을 반환했다. Codex app-server와 MCP 클라이언트에 ADW의 버전으로 알리고 대시보드의 업데이트 화면도 이 버전을 표시한다) |
| 빌드 식별 정보 | `src/build_info.py`(`BuildInfo`: 실행 파일에 기록된 버전, 빌드 번호, 브랜치, 커밋, 빌드 타입, 대상, 빌드 시각. `recorded`: 이 실행 파일의 기록을 반환하며 소스에서 실행한 프로그램에서는 `None`을 반환한다. `target`: 운영체제와 CPU 아키텍처의 이름(예: `linux-x64`)을 반환한다) |
| Markdown 렌더링 | `src/markdown.py` (`render_html`: 운영자가 Markdown으로 작성한 지시사항과 답변을 대시보드가 표시할 HTML로 변환, `title_of`: 글자가 있는 첫 줄을 Markdown 기호 없이 추출. `markdown-it-py`를 사용한다) |
| 설정 모델 | `src/config.py` (pydantic 설정 모델, 설정 파일의 경로 상수, `tools.sandbox.kind`와 `messenger.type`의 값 상수) |
| 경로·비밀값 변수 이름 | `src/paths.py`(`adw_home`: `$ADW_HOME`, `bundled_claude_cli`: SDK에 포함된 Claude Code CLI의 경로, `configured_cli`: 설정의 `cli_path`를 읽은 경로(앞뒤 공백 제거, 첫머리의 `~`를 홈 디렉터리로 변환), `program_at`: 경로나 명령 이름으로 실행할 수 있는 프로그램의 경로, `installed_claude_cli`: Claude Code 설치 프로그램이 둔 실행 파일의 경로(`~/.local/bin/claude`), `claude_cli`: 프로바이더가 실행하는 Claude Code CLI의 경로(설정한 경로, SDK에 포함된 사본, PATH, Claude Code 설치 프로그램이 둔 실행 파일 순), 명령 이름 상수 `CLAUDE_COMMAND`, `codex_cli`: 프로바이더가 실행하는 Codex CLI의 경로(설정한 경로, PATH 순), 명령 이름 상수 `CODEX_COMMAND`, `codex_working_dir`: 프로바이더가 Codex CLI를 시작하는 실행 디렉터리(`$ADW_HOME/codex`), `antigravity_cli`: 프로바이더가 실행하는 Antigravity CLI의 경로(설정한 경로, PATH 순), 명령 이름 상수 `ANTIGRAVITY_COMMAND`, `antigravity_working_dir`: 프로바이더가 세션 디렉터리를 생성하고 Antigravity CLI의 명령을 실행하는 디렉터리(`$ADW_HOME/antigravity`)), `src/secret_names.py`(비밀값 저장소가 허용하는 변수 이름의 단어 `SECRET_HINTS`, 명령 실행 환경에서 제거하는 변수의 판정 `is_scrubbed`) |
| 도메인 모델 | `src/domain/` (`address.py`: 주소와 팀 unit의 상수·조립·파싱 함수, `envelope.py`, `org.py`, `work.py`: `RunView`, payload 값의 상수, work item ID의 조립·파싱 함수, `seed.py`) |
| 메신저 | `src/messaging/` (`base.py`: `Messenger` 포트와 운영자 알림 메서드 `notify`(02 문서 5절), `CommandSink`, `factory.py`: `messenger.type`에 따른 생성, `discord_transport.py`, `file_transport.py`: 메시지 이력 파일, `memory_transport.py`, `envelope_codec.py`: 봉투 인코딩, `ratelimit.py`) |
| 오케스트레이션 | `src/orchestration/` (`context.py`: `RunContext`·run ID·재개 판단, `runtime.py`: 라우팅·수명주기·LLM 호출, `pauses.py`: 프로바이더 정지(사용량 한도, 쿨다운), `failures.py`: 핸들러 실패 정책(06 문서 6절), `orgops.py`: run의 context 생성과 조직 변경, `delivery.py`: 최종 검증 명령·push·PR·worktree 정리, `removal.py`: run 삭제(worktree, 브랜치, 트레이스, 메시지 이력), `commands.py`: 사용자 명령, 역할 핸들러 `director.py`·`hr.py`·`division.py`·`department.py`·`team.py`) |
| 에이전트 실행 | `src/agents/` (`executor.py`, `prompting.py`: 프롬프트 조립, `factory.py`: 프로바이더와 런타임 조립(`build_runtime`, `build_app`), 프롬프트: `agents/prompts/*.md`) |
| 오케스트레이션 보조 | `orchestration/base.py`(핸들러 공통: 검토 루프 한도, 충돌 `FEEDBACK` payload, 라우팅 검사), `dag.py`(의존성 검증·준비 순서), `ownership.py`(경로 소유: 계획이 선언한 경로의 검증, Worker가 변경할 수 있는 경로), `orgchanges.py`(HR 제안 적용), `status.py`(상태 문서), `run_state.py`(run 상태 판정), `progress.py`(진행도 계산과 진행도 요약 작성) |
| 에이전트 스키마 | `src/agents/schemas.py`(판정·계획·제안의 pydantic 모델. `submit` 도구의 입력 스키마) |
| LLM | `src/llm/` (`base.py`: 프로바이더 프로토콜과 오류, 프로바이더 kind 상수 `KIND_*`, 이 PC에 로그인된 CLI를 실행하여 API 키 변수를 읽지 않는 kind의 집합(`claude_code`, `codex`, `antigravity`)인 `CLI_LOGIN_KINDS`, 재시도할 API 상태의 판정 `is_retryable_status`, `catalog.py`·`router.py`, CLI를 자식 프로세스로 시작하여 표준 입출력으로 줄마다 JSON 메시지 하나를 교환하고 `codex_app_server.py`와 `antigravity_cli.py`가 사용하는 `cli_process.py`, 어댑터 `anthropic_provider.py`·`claude_code_provider.py`·`codex_provider.py`(`codex_app_server.py`의 `codex app-server` 프로세스와 JSON-RPC 연결 사용)·`antigravity_provider.py`(`antigravity_cli.py`의 `agy` 세션과 명령, `mcp_http.py`의 MCP 서버 사용)·`openai_compat_provider.py`·`gemini_provider.py`·`fake_provider.py`; 카탈로그: `resources/models.yaml`) |
| 도구 | `src/tools/` (`base.py`: `Tool`·`ToolBox`·감사, `permissions.py`: 역할별 도구 세트, `fs.py`, `gitread.py`, `shell.py`: 에이전트의 명령 실행과, 점검·조치가 운영자의 프로그램을 실행하는 `run_program`) |
| Git | `src/gitops/` (`naming.py`, `service.py`, `pr.py`) |
| 프로젝트 초기화·비밀값 | `src/project.py`(`init_project`: 데스크톱 프로그램이 프로젝트를 열 때 설정 파일과 레지스트리를 생성), `src/secrets.py`(`$ADW_HOME/secrets.yaml`, 저장한 값을 환경 변수로 내보낸 뒤 설정을 읽는 `load_config`) |
| 패키지 리소스 | `src/resources/` (`__init__.py`: 패키지에 포함된 파일을 읽는 `packaged_text`, 파일이 없으면 `None`을 반환하는 `optional_text`, 파일 이름 상수, `adw.example.yaml`, `models.yaml`, `dashboard.html`, `history_legacy.json`: 0.5.2 이하 버전의 업데이트 이력을 적은 고정 목록, `build_info.json`·`history.json`: 저장소에 없고 빌드 스크립트(`src/desktop/build.py`)가 실행 파일에만 포함하는 빌드 식별 정보와 업데이트 이력) |
| 관리자 대시보드 | `src/dashboard/` (`data.py`: 읽기 모델, `server.py`: 수명주기와 라우트 표, `context.py`: 요청 검사와 라우트 묶음이 공유하는 상태, `guard.py`: 요청 검사, `jsonapi.py`: JSON 본문 파싱과 오류 응답, `run_list.py`: run 목록 캐시, `hidden_runs.py`: 숨긴 run의 목록, 라우트 묶음 `routes_pages.py`(페이지, 문구 파일 제공, 조회, Markdown 미리보기, '새 run' 팝업의 선택 항목)·`routes_models.py`(모델 카탈로그, 모델 배정 점검, 프로바이더 모델 동기화)·`routes_actions.py`(run 조치와 run 목록 관리(숨기기, 숨기기 해제, 삭제))·`routes_settings.py`(설정과 비밀값)·`routes_app.py`(데스크톱 프로그램의 프로젝트 열기, 런타임 조작, 조치 실행, 화면 언어 변경, 프로그램 업데이트의 요청(`/api/app/update/*`), 업데이트 이력 조회(`/api/app/history`)), `settings.py`: 스키마 기반 설정 폼·검증·저장), 페이지 `src/resources/dashboard.html` |
| 데스크톱 프로그램 | `src/desktop/` (`app.py`: 진입점(`adw-desktop` 명령과 실행 옵션), `controller.py`: 프로젝트·런타임 제어와 문제 목록, `remedies.py`: 운영자가 선택한 조치의 실행, `system_locale.py`: 화면 언어를 선택한 적이 없을 때 사용하는 컴퓨터의 로케일 조회, `console.py`: Windows에서 하위 프로세스의 콘솔 창 숨김, `debugger.py`: `--debug-port`로 지정한 포트에서 디버거 연결 수신, `updater.py`: 새 빌드의 확인과 프로그램 업데이트의 진행, `update_source.py`: GitHub에서의 빌드 조회, 다운로드, 검증, `handover.py`: 실행 파일의 교체, 새 프로세스의 시작, 복구, `history.py`: 업데이트 이력의 추출, `build.py`: 단일 실행 파일 빌드와 빌드 식별 정보·업데이트 이력의 기록, `__main__.py`: 실행 파일의 진입 스크립트) |
| 테스트 | `tests/unit/`, `tests/integration/`, `tests/browser/`(headless Chromium) |

## 6. 확장 지점

| 과업 | 변경할 파일 | 등록 위치 | 추가할 테스트 |
|---|---|---|---|
| LLM 프로바이더 추가 | `llm/<name>_provider.py`(`LLMProvider` 또는 `AgentLoopProvider` 구현, 일시 오류는 `TransientLLMError`, 지출은 `LLMError.usage/usd`, 구독 로그인으로 실행하여 비용이 청구되지 않는 `AgentLoopProvider`는 `subscription`이 `True`) | `config.py::ProviderConfig.kind` Literal, `agents/factory.py::build_providers` 분기, `secrets.py::secret_names`(키 변수), `dashboard/settings.py`·`dashboard.html`(kind 선택지), 카탈로그 `resources/models.yaml`의 `provider` 이름, `llm/base.py::CLI_LOGIN_KINDS`(로그인된 CLI를 실행하여 API 키를 읽지 않는 kind) | `tests/unit/test_executor_and_providers.py`(모의 클라이언트로 요청 형태), 라우터 선택 테스트 |
| 메신저 전송 계층 추가 | `messaging/<name>_transport.py`(`Messenger` 구현: `start`·`post`·`ack`·`history`·`load_run`·`delete_run`·`close`; 운영자가 명령을 입력하는 자리가 있는 전송 계층은 `notify`도 구현하며, 구현하지 않으면 아무것도 게시하지 않는 기본 구현이 사용된다; 사용자 명령을 받으면 `commands: CommandSink` 호출) | `config.py::MessengerConfig.type` Literal과 설정 모델, `messaging/factory.py::build_messenger` 분기 | `tests/unit/test_messaging.py`와 같은 봉투 왕복·라우팅 테스트, `tests/integration/test_architecture_regressions.py`의 팩토리 테스트 |
| 도구 추가 | `tools/<module>.py`에 `Tool`(이름, 설명, 스키마, 핸들러) | `tools/permissions.py::toolbox_for`의 역할별 목록. 쓰기 도구는 Worker에게만 | `tests/unit/test_tools_and_git.py`(샌드박스·거부 경로), `ToolAudit`로 "쓰기는 Worker만" |
| 메시지 유형 추가 | `domain/envelope.py::MsgType`; 상태 이벤트이면 `domain/work.py::is_state_event`와 `RunView` | 처리할 역할 핸들러의 `handle` 분기, `discord_transport.py::resolve_destination`(채널 규칙은 work item 기준이라 보통 변경 없음), 02 문서 표 | 핸들러 단위 테스트와 `tests/integration/test_e2e_run.py` 시나리오 |
| 진단할 문제 추가 | `problems.py`의 코드 상수, `diagnosis.py`의 `_RULES`(원인 문장의 이름, 조치 목록)와 판별 규칙(오류 문구는 `_TEXT_RULES`, 시작 검사는 `SetupError`의 `problem`), 문구 파일의 `diagnosis.rules.<문제 코드>`(제목, 원인 문장)와 `diagnosis.actions.<조치 이름>`(조치 버튼의 문구) | 프로그램이 실행하는 조치이면 `desktop/remedies.py`의 `Remedies._table`, 06 문서 6절의 문제 코드 표 | `tests/unit/test_diagnosis.py`, 조치는 `tests/unit/test_remedies.py`(프로그램 실행과 외부 요청은 모의 객체로 대체) |
| 설정 항목 추가 | `config.py`의 pydantic 필드(제약은 `Field`) | 문구 파일의 `settings.fields.<설정 경로>`(`label`, `help`), `data.py::config_summary`, `resources/adw.example.yaml`, 08 문서 2절 표 | `tests/unit/test_config_edge_cases.py` |
| 화면 문구 추가 | 두 문구 파일(`src/locales/ko.json`, `src/locales/en.json`)에 같은 키로 추가(문구에 들어가는 값은 `{{name}}`으로 작성) | Python 코드의 `t`(`src/i18n.py`)와 대시보드 페이지의 `tr`, `tx`로 키 참조 | `tests/unit/test_i18n.py`, `tests/integration/test_locale_regressions.py`(두 파일의 일치와 키 참조 검사) |

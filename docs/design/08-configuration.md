# 08. 설정

## 1. 파일

| 파일 | 위치 | 용도 |
|---|---|---|
| `.adw/config.yaml` | 대상 프로젝트(커밋) | 프로젝트 설정이다. 예시는 `src/resources/adw.example.yaml`이다(데스크톱 프로그램이 프로젝트를 열 때 파일이 없으면 복사한다). |
| `.adw/org/registry.yaml` | 대상 프로젝트(커밋) | 조직 레지스트리다. |
| `.adw/models.yaml`(`models.catalog_path`로 변경 가능) | 대상 프로젝트(선택) | 추가 모델 카탈로그다(대시보드 모델 화면의 '프로바이더 모델 동기화' 결과 + 운영자 점수, 09 문서 7절). 패키지 카탈로그 위에 병합된다. |
| `AGENTS.md`, `.adw/rules/` | 대상 프로젝트(선택) | 프로젝트 규칙이다. 모든 에이전트 프롬프트에 주입한다(`rules.paths`). |
| `.adw/worktree/`(`git.worktree_root`로 변경 가능) | 대상 프로젝트(커밋하지 않음) | Worker worktree다. 런타임이 이 디렉터리에 `.gitignore`를 생성하여 git 추적에서 제외한다(05 문서 2절). |
| `$ADW_HOME/secrets.yaml`(기본 `~/.adw/secrets.yaml`) | 사용자 홈(저장소 밖, 소유자 전용 권한 0600) | 대시보드의 'API 키·토큰'에서 저장한 값이다. 데스크톱 프로그램이 시작할 때(설정을 읽기 전)와 값을 저장할 때마다 같은 이름의 환경 변수로 내보낸다(`src/secrets.py`, `desktop/app.py`, `desktop/controller.py::export_secrets`). |
| `$ADW_HOME/desktop.json` | 사용자 홈 | 데스크톱 프로그램이 마지막으로 연 프로젝트, 실행 방식, 자동 시작 여부, 운영자가 선택한 화면 언어, 새 빌드 자동 확인 여부(`update_check`)다. `update_check`의 기본값은 `true`이며, 이 키가 없는 이전 버전의 파일을 읽으면 `true`로 처리한다. |
| `$ADW_HOME/updates/` | 사용자 홈 | 프로그램 업데이트가 내려받은 아티팩트와 인계 티켓 파일을 두는 임시 디렉터리다. 프로그램이 시작할 때 내용을 삭제한다(09 문서 8절). |
| `$ADW_HOME/codex/` | 사용자 홈(소유자 전용 권한 0700) | `codex` 프로바이더가 `codex app-server`를 시작하는 실행 디렉터리다. ADW는 이 디렉터리에 파일을 저장하지 않는다. 이유는 04 문서 2절의 'Codex thread의 격리' 항목에 있다. |
| `$ADW_HOME/antigravity/` | 사용자 홈(소유자 전용 권한 0700) | `antigravity` 프로바이더가 세션마다 세션 디렉터리를 생성하고 세션이 끝나면 삭제하는 디렉터리다. 세션 디렉터리에는 에이전트 정의, MCP 서버 설정, 설정 파일이 있다. 이유는 04 문서 2절의 'Antigravity 세션의 격리' 항목에 있다. |

## 2. 설정 항목 전체(`src/config.py`)

`AdwConfig`의 모든 키이다.
허용값이 정해진 항목은 설명에 적었다.
모르는 키는 기동 시 경고로 보고된다(`unknown_keys`, 대시보드 설정 화면에도 표시).

`dashboard` 섹션(`enabled`, `host`, `port`, `allowed_hosts`, `token_env`)은 CLI와 함께 삭제했다(2026-12-09).
기존 파일에 이 섹션이 남아 있으면 모르는 키로 경고한 뒤 무시하며, 설정 화면에서 저장하면 파일에서 삭제된다.
대시보드의 주소는 `127.0.0.1`로 고정이고 포트는 `adw-desktop --port`로 지정한다(09 문서 7절·8절).

`checks` 섹션(`commands`, `gate`, `max_fix_rounds`)은 삭제했다(사용자 결정, 2026-12-10).
최종 검증 명령은 설정 항목이 아니며, Director가 작업 분배 계획에서 `tools.allowed_commands` 범위 안의 명령으로 정한다(03 문서 7절).
기존 파일의 `checks` 섹션도 모르는 키로 경고한 뒤 무시하므로, 그 섹션에 적은 명령은 실행되지 않는다.

| 키 | 기본값 | 설명 |
|---|---|---|
| `project` | `project` | 프로젝트 이름이다. 대시보드 표시, Discord 카테고리의 기본 이름에 쓴다. |
| `messenger.type` | `discord` | 전송 계층이다. `discord`, `file`(run별 JSONL 메시지 이력 파일, 무인 운영·컨테이너용, 02 문서 7절), `memory`(테스트 전용, `messaging/factory.py`)를 사용한다. |
| `messenger.discord.guild_id` | 없음(필수) | Discord 서버 ID다. |
| `messenger.discord.token_env` | `DISCORD_BOT_TOKEN` | 봇 토큰 환경 변수다. |
| `messenger.discord.category` | 없음(프로젝트 이름) | 이 프로젝트의 채널을 묶는 Discord 카테고리의 이름이다(02 문서 5절). 100자까지 입력하며, 카테고리가 없으면 봇이 만든다. 한 서버에서 이름이 같은 프로젝트를 여러 개 실행할 때 서로 다른 이름을 지정한다(09 문서 2절). |
| `messenger.discord.control_channel` / `org_channel` / `runs_forum` / `dept_channel_prefix` | `adw-control` / `adw-org` / `adw-runs` / `adw-dept-` | slash command 채널, HR↔Director 채널, run 포럼, Department 채널 접두어다(02 문서 5절). 없으면 봇이 프로젝트의 카테고리 안에 만든다. |
| `messenger.discord.avatar_base_url` | 없음 | 에이전트 아바타 이미지의 기준 URL이다(webhook `avatar_url`). |
| `messenger.file.dir` | 없음(`$ADW_HOME/ledger/<project>`) | 이력 디렉터리다. 상대 경로는 프로젝트 기준이며 저장소 안이면 경고한다. |
| `messenger.file.fsync` | true | 레코드마다 fsync한다. 끄면 빠르지만 정전 시 마지막 레코드를 잃을 수 있다. |
| `messenger.file.mirror.enabled` | false | 이력 디렉터리를 `git.remote`의 브랜치에 커밋·push하고 `adw/*` 브랜치도 함께 push한다(06 문서 5절). |
| `messenger.file.mirror.branch` | `adw/ledger` | 미러 브랜치다. `adw/<이름>` 형식이어야 하고 run ID 모양은 불가하다. |
| `messenger.file.mirror.interval_seconds` | 300 | 동기화 주기(초, 10 이상)다. 종료 시 최종 동기화를 한 번 더 한다. |
| `messenger.file.mirror.push_branches` | true | false이면 미러 브랜치만 push한다. |
| `models.management_model` | `claude-opus-5-5` | Management 모델이다. `kind`가 `anthropic` 또는 `claude_code`인 프로바이더의 모델만 허용한다(프로바이더 이름이 아니라 `kind`로 판정, 01 문서 6절). |
| `models.management_effort` | `high` | Management effort다. `low`·`medium`·`high`·`xhigh`·`max` 중 하나를 사용한다. |
| `models.strategy` | `balanced` | 하위 계층 선택 전략이다. `cost_efficient`·`balanced`·`quality_first` 중 하나를 사용한다. |
| `models.catalog_path` | 없음(`.adw/models.yaml`) | 패키지 카탈로그 위에 병합할 추가 카탈로그 경로다. |
| `models.providers.<name>` | anthropic, openai, gemini | `kind`(`anthropic`·`claude_code`·`codex`·`antigravity`·`openai_compat`·`gemini`·`fake`(테스트 전용)), `api_key_env`, `base_url`, `max_tokens_param`(`max_tokens`·`max_completion_tokens`), `cli_path`, `enabled`(기본 true. false이면 항목을 삭제하지 않고 그 프로바이더를 배정에서 제외한다. 기본 프로바이더 세 개는 설정을 읽을 때 항상 병합되므로 항목 삭제로는 제외할 수 없다)를 설정한다. |
| `models.providers.anthropic.kind: claude_code` | 사용 안 함 | Claude를 API 키 대신 Claude Code 로그인(구독)으로 실행한다. `claude` CLI가 설치·로그인되어 있어야 한다. |
| `models.providers.<name>.kind: codex` | 사용 안 함 | Codex CLI의 모델을 API 키 대신 Codex 로그인(ChatGPT 요금제)으로 실행한다. `codex` CLI가 설치되어 있고 로그인되어 있어야 한다. 자세한 내용은 6절에 있다. |
| `models.providers.<name>.kind: antigravity` | 사용 안 함 | Antigravity CLI의 모델을 API 키 대신 Antigravity 로그인(Google 계정의 요금제)으로 실행한다. `agy` CLI가 설치되어 있고 로그인되어 있어야 한다. 자세한 내용은 7절에 있다. |
| `workflow.max_feedback_rounds` / `max_rejects` | 3 / 2 | 검토 루프 한도다. 0이면 해당 한도를 적용하지 않는다(03 문서 5절). |
| `workflow.max_agent_turns` | 40 | 에이전트 턴당 도구 루프 상한이다. |
| `workflow.budget_usd` | 20 | run 예산(USD, 0보다 큰 유한값)이다. 청구되는 비용만 집계하며 Claude Code 로그인, Codex 로그인, Antigravity 로그인(구독)으로 실행한 턴의 비용은 제외한다(07 문서 2절). |
| `workflow.max_parallel_llm` | 8 | 프로바이더별 동시 LLM 호출 수다(세마포어, 07 문서 2절). |
| `workflow.auto_resume` | true | 에이전트 실행 방식의 런타임이 시작할 때 끝나지 않은 run의 미처리 메시지를 자동으로 다시 전달한다. 이력이 로컬인 메신저(`file`·`memory`)에서만 동작하고 Discord에는 적용되지 않는다(06 문서 3절). |
| `workflow.retry_backoff_minutes` | `[1, 2, 4, 8, 16, 30]` | 프로바이더의 일시 오류 재시도가 소진된 뒤 n회차에 기다릴 분(양수 유한값, 마지막 값 반복)이다. 빈 목록이면 `/adw resume`까지 기다린다. |
| `workflow.max_handler_attempts` | 3 | 프로바이더 외의 사유(턴 한도, 도구 오류, 버그)로 실패한 메시지를 처리하는 총 시도 횟수(1 이상)다. 모두 소진하면 Worker의 부분 작업은 Leader에게 전달하고, 그 밖의 메시지는 배달 실패 목록에 남겨 운영자의 재전달을 기다린다. 운영자의 조치가 필요하다고 진단된 실패(Claude Code 버전, 로그인, 거부된 API 키)는 이 횟수와 관계없이 첫 실패에서 배달 실패로 남긴다(06 문서 6절). |
| `workflow.handler_retry_seconds` | 30 | 실패한 메시지의 다음 시도까지 기다리는 시간(초, 0 이상)이다. |
| `workflow.review_limit_action` | `arbitrate` | 검토자의 `FEEDBACK` 횟수가 소진되었을 때의 처리다. `arbitrate`: 상위자가 한 턴에 수락·수정 지시·재작업 중 하나로 결정한다. `accept`: 미해결 사항을 남기고 수락하며 `ESCALATION`으로 기록한다(이전 방식). |
| `workflow.tool_repeat_limit` | 3 | 파일 변경 없이 동일한 도구 호출을 이 횟수보다 많이 반복하면 오류로 응답한다. 0이면 사용하지 않는다. |
| `workflow.tool_idle_limit` | 30 | Worker가 파일 변경 없이 이 횟수만큼 도구를 호출하면 결과에 경고를 덧붙인다. 0이면 사용하지 않는다. |
| `workflow.failover_after_minutes` | 15 | 프로바이더가 이 시간(분) 이상의 대기를 요구하면 해당 모델을 그 시각까지 배정에서 제외하고 Department와 Team의 에이전트를 다음 적격 모델로 옮긴다. 0이면 사용하지 않는다. |
| `workflow.failover_on_usage_limit` | false | true이면 플랜 사용량 한도로 프로바이더가 정지되었을 때도 에이전트를 다른 모델로 옮긴다. 한도가 해제되어도 되돌리지 않는다. |
| `workflow.ownership` | `enforce` | `enforce`: 한 계획의 부분(작업지시, Department 지시, Team 배정, Worker 작업)이 변경할 경로를 선언하고, 경로가 겹치는 부분은 의존 관계로 순서를 정하며, Worker는 자기 작업의 경로 밖 변경을 제출할 수 없다. `off`: 경로를 제한하지 않는다. |
| `git.remote` | `origin` | push 대상 remote다. run 시작 시 URL을 메시지 이력에 기록하고 전달 전에 대조한다(07 문서 1절). |
| `git.push` / `git.create_pr` | true / true | 완료 시 push하고 PR(MR)을 생성한다. |
| `git.hosting` / `git.gitlab_url` | `auto` / 없음 | PR을 만들 호스팅(`auto`·`github`·`gitlab`)과 자체 호스팅 GitLab 주소다. |
| `git.keep_branches` | true | false이면 run 종료 시 작업용 브랜치에 병합된 중간 브랜치를 삭제한다(05 문서 2절). |
| `git.worktree_root` | 없음(프로젝트 폴더의 `.adw/worktree`) | Worker worktree를 둘 디렉터리다. 상대 경로는 프로젝트 기준이다. 저장소 안의 경로이면 그 디렉터리를 git 추적에서 제외하고, 제외하지 못하면 경고한다(05 문서 2절). |
| `tools.allowed_commands` | pytest, ruff 등 | Worker 허용 명령 접두어다. Director가 정하는 최종 검증 명령도 이 접두어로 시작해야 한다(03 문서 7절). |
| `tools.command_timeout` | 600 | Worker 명령과 최종 검증 명령의 제한 시간(초)이다. |
| `tools.sandbox.kind` | `none` (도구를 담은 이미지를 준비한 뒤 `docker`로 전환) | `docker`이면 Worker 명령과 최종 검증을 컨테이너에서 실행한다(07 문서 참고). |
| `tools.sandbox.image` / `network` | `python:3.12-slim` / `none` | 컨테이너 이미지와 `docker --network` 값이다. |
| `tools.sandbox.memory` / `cpus` / `pids_limit` | `4g` / 2 / 512 | 컨테이너 자원 제한이다. |
| `tools.sandbox.docker_path` | `docker` | docker CLI 경로다. `kind: docker`인데 찾을 수 없으면 기동을 거부한다. |
| `tools.sandbox.extra_args` | 없음 | `docker run` 추가 인자다(예: `["--tmpfs", "/tmp"]`). |
| `rules.paths` | `AGENTS.md`, `.adw/rules` | 에이전트의 `user` 프롬프트에 데이터로 인용할 규칙 파일·디렉터리다(04 문서 5절). |
| `logging.trace_dir` | 없음 | 설정하면 run·에이전트별 턴 트레이스 JSONL(`<dir>/<run>/<주소>.jsonl`)을 남긴다(04 문서 1절, 07 문서 1절). 상대 경로는 프로젝트 기준이다. |
| `logging.file` / `level` | 없음 / `INFO` | `src.*` 로그를 파일에도 남긴다(비밀값 치환). `level`은 `DEBUG`·`INFO`·`WARNING` 중 하나다. |

- Management 기본 모델은 `claude-opus-5-5`이다.
  2026-09-25 사용자 결정에 따른 것이다.
  `claude-opus-5`(입력 $5, 출력 $25/MTok)보다 저렴하다(입력 $4, 출력 $20/MTok, 출처: [Anthropic 가격 문서](https://platform.claude.com/docs/en/about-claude/pricing), 2026-12-21 조회).
  `claude-opus-5`, `claude-fable-5-1`, `claude-fable-5-2`로 바꿀 수 있다.

## 3. 환경 변수

| 변수 | 용도 |
|---|---|
| `ANTHROPIC_API_KEY` | Claude(Management 필수)에 사용한다. `claude_code`를 쓰면 필요 없다. |
| `OPENAI_API_KEY`, `GEMINI_API_KEY`, 사용자 정의(`DEEPSEEK_API_KEY` 등) | 하위 계층 프로바이더에 사용한다. |
| `DISCORD_BOT_TOKEN` | Discord 봇에 사용한다. |
| `GITHUB_TOKEN` | GitHub PR 생성에 사용한다. `ADW_UPDATE_TOKEN`이 없으면 프로그램 업데이트가 새 빌드를 조회하고 다운로드하는 데에도 사용한다. |
| `GITLAB_TOKEN` | GitLab MR 생성(`api` 범위)에 사용한다. |
| `ADW_UPDATE_TOKEN` | 프로그램 업데이트가 ADW 저장소(`MolecularPaper/agent-dynamic-workflow`)의 새 빌드를 조회하고 다운로드하는 데 사용하는 GitHub 토큰이다. 이 저장소의 Actions 읽기 권한이 필요하다. 없으면 `GITHUB_TOKEN`을 사용한다(09 문서 8절). |
| `ADW_UPDATE_API` | 개발 전용이다. 프로그램 업데이트가 GitHub API 대신 요청을 보낼 서버의 주소다. 소스에서 실행한 프로그램과 Debug 빌드만 읽고 Release 빌드는 읽지 않는다. |
| `ADW_HOME` | ADW 사용자 홈(기본값 `~/.adw`)이다. 메시지 이력 파일(`ledger/<project>`), `secrets.yaml`, `desktop.json`, 프로그램 업데이트의 임시 디렉터리(`updates`), Codex CLI의 실행 디렉터리(`codex`), Antigravity CLI의 세션 디렉터리(`antigravity`)를 둔다. |
| `ADW_TEST_CHROMIUM` | 개발 전용이다. 브라우저 테스트가 쓸 Chromium 실행 파일 경로다. |
| `ADW_REQUIRE_BROWSER` | 개발 전용이다. 설정하면 브라우저 테스트가 Chromium을 못 띄울 때 skip 대신 실패한다(CLAUDE.md '검증'의 브라우저 테스트 명령이 설정한다). |

## 4. 대시보드에서 설정과 비밀값 관리

- 대시보드는 루프백 주소에서만 제공하므로(09 문서 7절) 설정과 비밀값의 쓰기(`POST /api/settings`, `POST /api/secrets`)는 데스크톱 프로그램을 실행한 기기에서만 가능하다.
- 설정 화면(`#/settings`)은 `AdwConfig`의 JSON 스키마에서 폼을 만든다(`src/dashboard/settings.py::form_sections`).
  모든 항목(메신저, 모델·프로바이더, 워크플로, git, 도구·샌드박스, 규칙, 로깅)을 편집할 수 있고, '설정 저장'은 폼 전체를 `AdwConfig.model_validate`로 검증한 뒤 `.adw/config.yaml`에 쓴다(`POST /api/settings`).
  검증에 실패하면 400과 항목별 오류(`errors[].loc`)를 돌려주고 파일은 바꾸지 않는다.
  프로그램이 쓴 파일에는 손으로 적은 주석이 남지 않는다.
  기존 파일이 검증에 실패하는 상태이면 폼에는 그 파일의 값을 기본값 위에 병합해 보여주고(문법이 깨진 경우만 기본값), 저장은 `overwrite: true`가 있어야 받는다(페이지가 확인 대화상자를 띄운다).
  검증에 실패한 한 항목을 수정할 때 나머지 값이 기본값으로 바뀌지 않게 하기 위한 것이다.
  - Discord 서버 ID처럼 2^53을 넘는 정수는 JSON에서 문자열로 주고받는다.
    JavaScript의 `Number`는 그 이상을 반올림하기 때문이다(출처: [MDN의 `Number.MAX_SAFE_INTEGER` 문서](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Number/MAX_SAFE_INTEGER)).
    pydantic은 숫자 문자열을 `int` 필드로 읽는다.
  - 기본 프로바이더(anthropic, openai, gemini)는 `AdwConfig.load`가 항상 기본값 위에 병합하므로 삭제할 수 없고, 키가 없으면 쓰이지 않는다.
    사용자 정의 프로바이더는 추가·삭제할 수 있다.
  - 저장한 값은 다음 런타임 시작부터 적용된다.
    데스크톱 프로그램에서는 '재시작' 버튼으로 곧바로 적용한다.
- 비밀값(API 키, 봇 토큰, PR 토큰)은 설정 파일에 쓰지 않는다.
  같은 화면의 'API 키·토큰'은 설정이 참조하는 환경 변수 이름(프로바이더의 `api_key_env`, `messenger.discord.token_env`, `GITHUB_TOKEN`, `GITLAB_TOKEN`, `ADW_UPDATE_TOKEN`)만 나열하고(`src.secrets.secret_names`), 값은 `$ADW_HOME/secrets.yaml`에 저장한 뒤 이 프로세스의 환경 변수로 내보낸다(`POST /api/secrets`).
  `ADW_UPDATE_TOKEN`은 설정과 관계없이 항상 나열한다.
  이름은 대문자·숫자·`_`이고 `KEY`·`TOKEN`·`SECRET`·`PASSWORD` 중 하나를 포함해야 한다.
  설정 API로 프로바이더의 `api_key_env`를 `LD_PRELOAD`나 `PATH`로 바꿔도 저장할 수 없다.
  이 네 단어는 `tools/shell.py::scrubbed_env`가 Worker 명령과 docker의 환경에서 제거하는 단어이므로(`shell.py`가 같은 상수를 임포트한다), 저장된 값이 그 프로세스에 전달되지 않는다.
  git은 자격 증명 도우미가 토큰 환경 변수를 읽을 수 있어 환경 전체로 실행된다(`gitops/service.py`).
  조회(`GET /api/secrets`)는 설정 여부, 출처(`store`: 이 파일, `environment`: 프로세스 환경), 12자 이상인 값의 마지막 4자만 돌려주고 값은 돌려주지 않는다.
  - 같은 이름의 환경 변수가 이미 있어도 파일에 저장한 값이 우선한다(대시보드가 '저장됨'으로 표시하는 값이 실제로 쓰이는 값이다).
    환경 변수 값으로 돌아가려면 저장된 값을 삭제한다.
    삭제는 프로세스가 시작할 때 덮어쓰기 전에 기억해 둔 값을 되돌린다.
    파일이 손상되어 읽을 수 없으면 데스크톱 프로그램은 화면 상단의 오류 알림과 'API 키·토큰'에 표시한 채 계속 실행된다.
    그 화면의 '깨진 파일 치우기'(`POST /api/secrets {reset: true}`)가 파일을 `secrets.yaml.broken-<시각>`으로 옮겨 빈 저장소로 계속하게 하며, 밖에서 파일을 수정하면 다음 상태 조회에서 다시 읽어 반영한다.
  - 손으로 편집한 파일에서 이름이 비밀값 규칙(`KEY`·`TOKEN`·`SECRET`·`PASSWORD` 포함, 대문자·숫자·`_`)에 맞지 않는 항목(`PATH`, `LD_PRELOAD` 등)은 내보내지 않고 다음 저장 때 삭제한다.
    값이 따옴표 없는 숫자나 `yes`처럼 문자열이 아닌 항목은 내보내지 않지만 파일에는 그대로 보존하고, 'API 키·토큰' 화면 상단에 그 항목을 표시한다(따옴표를 붙이거나 화면에서 값을 다시 저장하면 해소된다).
  - 파일은 소유자만 읽을 수 있는 권한(0600)으로 만들지만 평문이다.
    OS 키체인은 쓰지 않는다.
    Windows에서는 `os.chmod`가 읽기 전용 플래그만 바꾸고 소유자 전용 권한 비트를 적용하지 못하므로(출처: [Python `os.chmod` 문서](https://docs.python.org/3/library/os.html#os.chmod)) 사용자 프로필 폴더의 ACL에 의존한다.
  - 실행 중인 런타임의 LLM 프로바이더 목록은 시작 시점에 만들어지므로, 키를 새로 저장한 뒤에는 런타임을 재시작해야 그 프로바이더가 쓰인다.

## 5. Claude Code 구독으로 실행

```yaml
# .adw/config.yaml
models:
  providers:
    anthropic:
      kind: claude_code      # API 키 대신 `claude` CLI 로그인 사용
      # cli_path: /usr/local/bin/claude   # PATH에 없을 때만
```
- 설치: `uv sync --extra claude-code`(또는 `pip install -e .[claude-code]`), 그리고 `claude` CLI 로그인.
  extras 표는 09 문서 1절에 있다.
- 프로그램 탐색: 시작 전 점검, 로그인 점검, 조치는 `claude` 프로그램을 다음 순서로 찾는다: 설정의 `cli_path`, `claude-agent-sdk`에 포함된 사본, PATH, Claude Code 설치 프로그램이 실행 파일을 두는 위치.
  Claude Code 설치 프로그램이 실행 파일을 두는 위치는 macOS와 Linux에서 `~/.local/bin/claude`, Windows에서 `%USERPROFILE%\.local\bin\claude.exe`다.
  Claude Code 설치 프로그램은 PATH를 변경하지 않으므로 ADW를 실행한 환경의 PATH에 `~/.local/bin`이 없을 수 있다(출처: [Claude Code 설치 문제 해결 문서](https://code.claude.com/docs/en/troubleshoot-install), 2026-12-24 확인).
  단일 실행 파일에는 `claude-agent-sdk`에 포함된 사본이 없다.
- `cli_path`: `cli_path`에 적은 경로는 앞뒤 공백을 제거하고 첫머리의 `~`를 홈 디렉터리로 바꾸어 읽는다.
  `codex`와 `antigravity` 프로바이더의 `cli_path`도 같은 방식으로 읽는다.
  모델을 호출할 때 `claude_code` 프로바이더는 `cli_path`에 적은 경로를 같은 방식으로 읽어 `claude-agent-sdk`에 전달한다.
  `cli_path`를 적지 않으면 `claude-agent-sdk`가 프로그램을 찾는다.
- 시작 검사: 에이전트 실행 방식으로 런타임을 시작할 때, 사용하는 프로바이더(`enabled`가 true인 프로바이더)의 `cli_path`에서 실행할 수 있는 프로그램을 찾지 못하면 런타임을 시작하지 않는다(검사 함수는 `src/agents/factory.py`의 `require_cli_paths`, 문제 코드는 `cli_path_invalid`).
  이에 해당하는 경우는 세 가지다: 그 경로에 파일이 없다, 그 경로가 폴더다, 파일에 실행 권한이 없다.
  문제 코드의 표는 06 문서 6절에 있다.
- 사용량은 Claude·Claude Code 전체 사용과 한도를 공유한다.
  한도에 도달하면 run은 실패하지 않고 재설정 시각까지 멈춘 뒤 자동으로 이어진다.
- run의 비용에는 Claude Code가 보고하는 정가 추정 비용을 기록한다(구독에서는 실제 청구액이 아니다).
  이 금액은 `workflow.budget_usd`에 집계하지 않으므로, 구독 로그인만 사용하는 run은 예산으로 멈추지 않는다(사용자 결정, 2026-12-23).
  Claude Code가 API 키로 인증한 세션(`ANTHROPIC_API_KEY` 환경 변수, `apiKeyHelper`, Console 계정 로그인이 만든 키)은 토큰 단위로 청구되므로 예산에 집계한다.
  판정 방법과 구별하지 못하는 경우는 07 문서 2절에 있다.
- 이용 정책: Agent SDK 문서는 "제3자 개발자가 자신의 제품에 claude.ai 로그인을 제공하는 것"을 사전 승인 없이 허용하지 않는다고 명시한다(출처: [Claude Agent SDK 개요 문서](https://code.claude.com/docs/en/agent-sdk/overview)).
  본인 구독으로 본인이 실행하는 경우의 허용 여부는 확인하지 못했다.

## 6. Codex 로그인으로 실행

```yaml
# .adw/config.yaml
models:
  providers:
    codex:
      kind: codex            # API 키 대신 `codex` CLI 로그인 사용
      # cli_path: /usr/local/bin/codex   # PATH에 없을 때만
```
- 설치: Codex CLI를 설치하고 `codex login`으로 로그인한다.
  추가로 설치할 extra는 없다.
  단일 실행 파일에는 어댑터가 포함되므로 실행 파일 밖의 `codex` CLI만 있으면 된다.
  `codex` 프로그램은 PATH에서 찾으며 PATH에 없으면 `cli_path`에 위치를 적는다.
- 프로바이더 이름과 모델: 프로바이더 이름은 운영자가 정한다.
  설정의 모델 화면에서 '프로바이더 모델 동기화'를 실행하면 Codex CLI가 제공하는 모델 ID가 운영자 카탈로그(`.adw/models.yaml`)에 추가된다.
  패키지 카탈로그가 프로바이더 `openai`로 등록한 ID(`gpt-6.3-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`)는 ID와 프로바이더 이름만 기록된다.
  이 항목의 가격과 점수에는 패키지 카탈로그의 값이 사용되므로 운영자가 값을 입력하지 않아도 배정 대상이 된다(04 문서 3절).
  패키지 카탈로그에 없는 ID는 미평가 상태로 추가되며, 운영자가 점수와 가격을 입력해야 배정 대상이 된다.
  Codex CLI가 제공하는 모델 ID가 패키지 카탈로그의 ID와 같은지는 실제 `codex` CLI의 모델 목록으로 확인하지 않았다.
  카탈로그는 모델 ID 하나를 프로바이더 하나에만 등록한다.
  OpenAI API 키를 사용하는 프로바이더 `openai`가 런타임에 있으면 패키지 카탈로그의 ID는 `openai`에 남고 `codex` 프로바이더의 항목은 추가되지 않는다.
  `gpt-6.1-terra`와 `gpt-6-luna`는 패키지 카탈로그에 `tool_calling: false`로 등록되어 있다.
  프로바이더가 다른 항목은 이 값을 상속하지 않으므로 두 모델은 `codex` 프로바이더에서 배정 대상이 된다.
  두 모델이 Codex에서 도구를 호출하는지는 실제 호출로 확인하지 않았다.
  `codex` 프로바이더의 이름을 `openai`로 정하면 두 모델에 `tool_calling: false`가 적용되어 배정되지 않는다.
  이 경우 두 모델을 배정하려면 운영자 카탈로그에 두 모델의 항목을 추가하고 `tool_calling: true`를 적는다.
- 배정 범위: Codex의 모델은 Management 역할에 배정되지 않는다.
  Management 모델은 `kind`가 `anthropic` 또는 `claude_code`인 프로바이더의 모델만 허용하기 때문이다(01 문서 6절).
- 사용량 한도: 사용량은 Codex의 요금제 사용량과 한도를 공유한다.
  요금제 문서는 로컬 메시지와 클라우드 채팅이 요금제의 사용량을 공유하고 주간 한도가 적용될 수 있다고 적는다(출처: [Codex 요금제 문서](https://learn.chatgpt.com/docs/pricing.md), 2026-12-23 확인).
  한도에 도달하면 run은 실패하지 않고 재설정 시각까지 멈춘 뒤 자동으로 이어진다.
- 비용: Codex는 토큰 수만 보고하므로 run의 비용에는 카탈로그에 입력한 가격으로 계산한 추정 비용을 기록한다.
  ChatGPT 요금제 로그인으로 실행한 턴의 비용은 `workflow.budget_usd`에 집계하지 않는다.
  API 키로 로그인한 Codex CLI의 턴은 토큰 단위로 청구되므로 예산에 집계한다.
  판정 방법은 07 문서 2절에 있다.
- 격리: 에이전트는 Codex의 내장 도구, MCP 서버, `AGENTS.md`와 스킬을 사용하지 않고 ADW의 프롬프트와 도구만 사용한다(04 문서 2절).
  이 격리를 지원하지 않는 버전의 Codex CLI에서는 턴을 시작하지 않고 프로바이더를 배정에서 제외하므로 CLI를 업데이트한다.
  동작을 확인한 버전은 codex-cli 0.180.0이다.
- 로그인 점검: 런타임을 시작할 때 Codex의 로그인 상태는 점검하지 않는다.
  로그인되어 있지 않으면 첫 턴에서 프로바이더가 배정에서 제외되고 오류 문구가 `codex login` 실행을 안내한다.
- 확인하지 않은 범위: 2026-12-23에 Linux에서 codex-cli 0.180.0을 로컬 모의 모델 API에 연결하여 확인했다.
  실제 ChatGPT 계정으로 실행한 턴, Windows에서의 동작, 단일 실행 파일로 빌드한 프로그램에서의 실행은 확인하지 않았다.
- 이용 정책: 요금제 문서의 기능 표는 'Codex SDK, `codex exec`, 스크립트 워크플로'를 Plus, Pro, Business, Enterprise, API Key에서 사용할 수 있다고 표시한다(출처: [Codex 요금제 문서](https://learn.chatgpt.com/docs/pricing.md), 2026-12-23 확인).
  app-server 문서는 app-server 인증이 상업용 서비스와 호스팅 서비스에는 허용된 적이 없으며 로컬 앱과 오픈소스 앱은 계속 사용할 수 있다고 적는다(출처: [app-server 문서](https://developers.openai.com/codex/app-server), 2026-12-23 확인).
  본인의 PC에서 본인의 계정으로 ADW를 실행하는 경우를 직접 다룬 문구는 확인하지 못했다.

## 7. Antigravity 로그인으로 실행

```yaml
# .adw/config.yaml
models:
  providers:
    antigravity:
      kind: antigravity      # API 키 대신 `agy` CLI 로그인 사용
      # cli_path: /usr/local/bin/agy   # PATH에 없을 때만
```

- 설치: Antigravity CLI를 설치하고 `agy login`으로 로그인한다.
  추가로 설치할 extra는 없다.
  단일 실행 파일에는 어댑터가 포함되므로 실행 파일 밖의 `agy` CLI만 있으면 된다.
  `agy` 프로그램은 PATH에서 찾으며 PATH에 없으면 `cli_path`에 위치를 적는다.
  동작을 확인한 버전은 `agy` 1.6.3이다.
  Antigravity CLI 레퍼런스는 한도 조회에 사용하는 `agy usage`가 1.5.22 이상에 있다고 적는다(출처: [Antigravity CLI 레퍼런스](https://antigravity.google/docs/cli/reference), 2026-12-23 확인).
- 프로바이더 이름과 모델: 프로바이더 이름은 운영자가 정한다.
  패키지 카탈로그는 Antigravity의 모델 ID 8개를 프로바이더 `antigravity`로 등록한다(04 문서 3절).
  프로바이더 이름이 `antigravity`이면 이 모델 8개는 동기화를 실행하지 않아도 배정 대상이 된다.
  프로바이더 이름이 다르면 설정의 모델 화면에서 '프로바이더 모델 동기화'를 실행한다.
  `agy models`가 출력한 모델 ID 가운데 패키지 카탈로그에 있는 ID는 운영자 카탈로그(`.adw/models.yaml`)에 ID와 프로바이더 이름만 기록되고, 가격과 점수에는 패키지 카탈로그의 값이 사용된다.
  패키지 카탈로그에 없는 ID는 미평가 상태로 추가되며, 운영자가 점수와 가격을 입력해야 배정 대상이 된다.
  모델 ID는 effort를 포함한다(예: `gemini-helium-high`, `gemini-helium-low`).
  effort마다 별개의 모델로 등록된다.
  카탈로그는 모델 ID 하나를 프로바이더 하나에만 등록한다.
- 배정 범위: Antigravity의 모델은 Management 역할에 배정되지 않는다.
  Management 모델은 `kind`가 `anthropic` 또는 `claude_code`인 프로바이더의 모델만 허용하기 때문이다(01 문서 6절).
- 사용량 한도: 사용량은 Google 계정 요금제의 한도에서 차감된다.
  Antigravity 요금제 문서는 요금제에 따라 주간 한도만 적용되거나, 5시간마다 재설정되는 한도와 주간 한도가 함께 적용된다고 적는다(출처: [Antigravity 요금제 문서](https://antigravity.google/docs/plans/), 2026-12-23 확인).
  2026-12-24에 확인한 계정에서는 토큰 1,000개가 주간 한도의 약 0.14%에서 0.15%였다(주로 `gemini-helium-low`, 프롬프트 11회, 약 24,300 토큰으로 측정).
  이 비율로 계산하면 주간 한도는 약 65만에서 71만 토큰이며, 요금제와 모델에 따라 달라질 수 있다.
  에이전트의 모델 요청은 매번 대화 전체를 다시 보내므로 run 하나가 주간 한도를 모두 사용할 수 있다.
  ADW run의 실제 사용량은 측정하지 않았다.
  한도에 도달하면 run은 실패하지 않고 재설정 시각까지 멈춘 뒤 자동으로 이어진다.
  주간 한도는 재설정까지 최대 7일이 걸릴 수 있다.
  남은 한도는 `agy usage`로 확인한다.
- 비용: Antigravity CLI는 토큰 수만 보고하므로 run의 비용에는 카탈로그에 입력한 가격으로 계산한 추정 비용을 기록한다.
  Google 계정 로그인으로 실행한 턴의 비용은 `workflow.budget_usd`에 집계하지 않는다.
  판정 방법은 07 문서 2절에 있다.
- 격리: 에이전트는 Antigravity CLI의 파일 도구, 명령 도구, 브라우저 도구와 기본 지침을 사용하지 않고 ADW의 프롬프트와 도구만 사용한다(04 문서 2절).
  CLI가 ADW의 에이전트 정의로 시작하지 않으면 프롬프트를 보내지 않고 프로바이더를 배정에서 제외한다.
  모델이 ADW의 도구가 아닌 도구를 실행하면 세션을 종료하고 그 턴을 실패로 처리한다.
- 대화 데이터: Antigravity CLI는 세션마다 대화 데이터를 자신의 디렉터리(`~/.gemini/antigravity-cli`)에 저장한다.
  2026-12-24에 확인한 세션은 하나에 90 KB에서 480 KB였다.
  ADW는 이 데이터를 삭제하지 않는다.
  Antigravity CLI 레퍼런스는 저장된 대화를 조회하고 정리하는 명령으로 `agy conversations`(`list`, `clean`, `compact`)를 적는다(출처: [Antigravity CLI 레퍼런스](https://antigravity.google/docs/cli/reference), 2026-12-23 확인).
  `agy conversations clean`의 실제 삭제는 실행하여 확인하지 않았다.
- 로그인 점검: 런타임을 시작할 때 Antigravity의 로그인 상태는 점검하지 않는다.
  로그인되어 있지 않으면 첫 턴에서 프로바이더가 배정에서 제외되고 오류 문구가 `agy login` 실행을 안내한다.
- 확인하지 않은 범위: 2026-12-24에 Windows에서 `agy` 1.6.3과 Google 계정 로그인으로 세션의 구성(에이전트 정의, MCP 서버, 권한 설정, 이벤트)을 확인했다.
  확인에는 같은 구성을 사용하는 별도의 스크립트를 사용했다.
  ADW run 전체의 실행, Linux와 macOS에서의 동작, 단일 실행 파일로 빌드한 프로그램에서의 실행, 요금제 한도가 소진되었을 때의 동작은 확인하지 않았다.
- 이용 정책: Antigravity 약관 6항은 Antigravity CLI를 헤드리스 모드로 사용하는 것, 다른 harness에서 도구나 하위 에이전트로 호출하는 것, 사용자 지정 에이전트와 MCP 서버를 사용하는 것을 허용한다고 적는다(출처: [Antigravity 약관](https://antigravity.google/terms), 2026-12-24 확인).
  같은 항은 Antigravity harness를 외부 에이전트 루프의 모델 프록시로 사용하는 것, 인증 정보(OAuth 토큰 등)를 공식 런타임 밖에서 사용하는 것, 개인의 이용 권한을 여러 사용자가 공유하는 것을 금지하고, 위반하면 Antigravity 접근이 정지될 수 있다고 적는다(출처: [Antigravity 약관](https://antigravity.google/terms), 2026-12-24 확인).
  ADW는 도구 루프를 Antigravity CLI가 실행하게 하고 인증 정보를 읽지 않는다.
  본인의 PC에서 본인의 계정으로 ADW를 실행하는 경우를 직접 다룬 문구는 약관 6항에서 찾지 못했다.

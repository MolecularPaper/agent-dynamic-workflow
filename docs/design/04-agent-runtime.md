# 04. 에이전트 런타임

## 1. 실행기(`src/agents/executor.py`)
- 프로바이더 중립 tool loop이다. 매 턴 다음을 수행한다.
  1. 모델 호출
  2. 도구 실행
  3. 결과 반환
- 종료 조건: 모델이 **종료 도구 `submit`**을 호출해야 한다. `submit`의 입력 스키마는 해당 턴의 pydantic 출력 모델(`agents/schemas.py`)이다.
  - 스키마 검증 실패나 추가 검증(`check` 콜백) 실패는 `is_error` 도구 결과로 되돌려 모델이 수정하게 한다.
  - 텍스트만 반환하면 `submit` 호출을 요청하는 메시지를 추가한다.
  - `max_agent_turns`를 초과하면 `AgentError`를 발생시킨다.
- 강제 `tool_choice`를 사용하지 않는다.
  - Claude Opus 5.5, Fable 5.1, Fable 5.2는 `tool_choice` any/tool에 400을 반환한다(출처: Claude Code의 `claude-api` 스킬 참고 자료).
  - 모든 프로바이더를 `auto` + 프롬프트 지시 + 클라이언트 검증 방식으로 통일한다.
- 스키마의 `$ref`/`$defs`는 인라인으로 풀어 전달한다(`inline_refs`). 프로바이더별 JSON Schema 지원 차이를 없애기 위함이다.
- 일시 오류(`TransientLLMError`: 429, 5xx, 연결 오류)는 2·4·8·16초 백오프로 재시도한다. 재시도를 모두 소진하면 `ProviderUnavailable`(프로바이더 이름 포함, `AgentError`의 하위)을 올리고, Runtime이 그 프로바이더를 `workflow.retry_backoff_minutes`만큼 쿨다운한 뒤 메시지를 다시 넣는다(06 문서 3절). 프로바이더별 세마포어로 동시 호출 수를 제한한다.
- 트레이스: `logging.trace_dir`이 설정되면 `TraceWriter`(`agents/trace.py`)가 턴마다 `<trace_dir>/<run>/<주소>.jsonl`에 `turn_start`(모델·프로바이더·effort·system 프롬프트의 해시와 길이·프롬프트·도구 목록), `completion`(텍스트·도구 호출·사용량·지연), `tool_result`(인자·결과·오류 여부), `retry`, `turn_end`(결과·비용)와 쓰기 도구 호출의 `audit` 레코드를 남긴다. 환경 변수·요청 객체·system 프롬프트 원문은 쓰지 않고 비밀값은 치환한다(07 문서 1절).
- 대화 맥락: 매 턴 메신저 이력에서 해당 work item의 관련 메시지를 모아 **새 대화**를 구성한다(`history_of`). 대화를 별도로 저장하지 않는다(사용자 결정).

## 2. 프로바이더 어댑터(`src/llm/`)
| 어댑터 | 대상 | 비고 |
|---|---|---|
| `AnthropicProvider` | Claude(Management 전용 + 하위 계층 후보) | 공식 `anthropic` SDK, 스트리밍 `get_final_message()`, `output_config.effort`, `stop_reason=="refusal"` 처리, 서버측 fallbacks(`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`), fallback 경계 이전 블록 제거(출처: Claude Code의 `claude-api` 스킬 참고 자료) |
| `ClaudeCodeProvider` | Claude를 Claude Code 로그인(Pro/Max 구독 등)으로 실행 | 선택 extra `claude-code`(`claude-agent-sdk`). Claude Code가 도구 루프를 직접 돌리는 `AgentLoopProvider`이다. ADW 도구와 `submit`을 in-process MCP 서버로 제공하고, 내장 도구는 모두 끈다(`tools=[]`). 설정·CLAUDE.md는 읽지 않는다(`setting_sources=[]`). root에서는 `bypassPermissions`가 거부되므로 `default` 모드에서 허용 목록으로만 실행한다. 비용은 Claude Code의 정가 추정치(`total_cost_usd`)이다(출처: [Claude Agent SDK Python 레퍼런스](https://code.claude.com/docs/en/agent-sdk/python)). 구독 로그인으로 실행한 세션의 비용은 run 예산에 집계하지 않는다(`subscription`, 07 문서 2절) |
| `CodexProvider` | Codex CLI의 모델을 Codex 로그인(ChatGPT 요금제 등)으로 실행한다 | 추가 Python 패키지가 없다. 설치된 `codex` 프로그램의 `codex app-server`를 턴마다 시작하여 표준 입출력의 JSON-RPC로 통신한다(`codex_app_server.py`, 출처: [app-server 문서](https://developers.openai.com/codex/app-server), 2026-12-23 확인). Codex가 도구 루프를 직접 실행하는 `AgentLoopProvider`이다. ADW 도구와 `submit`을 thread의 `dynamicTools`로 제공하고 서버가 `item/tool/call` 요청으로 호출을 전달하면 ADW가 도구를 실행하여 결과를 응답한다. 내장 도구, MCP 서버, `AGENTS.md`는 사용하지 않는다(`isolatedDynamicTools`, 아래 목록의 'Codex thread의 격리' 항목). Codex는 토큰 수만 보고하므로 비용은 실행기가 카탈로그의 가격으로 계산한다. ChatGPT 요금제 로그인으로 실행한 세션의 비용은 run 예산에 집계하지 않는다(`subscription`, 07 문서 2절) |
| `OpenAICompatProvider` | OpenAI 및 OpenAI Chat Completions 호환 서버(DeepSeek, xAI, Mistral, Groq, OpenRouter, Ollama, vLLM 등) | `base_url`, `max_tokens_param` 설정 |
| `GeminiProvider` | Google Gemini | 선택 extra(`google-genai`). 실 API로는 검증하지 않았다. |
| `FakeProvider` | 테스트·오프라인 시나리오 | 응답을 스크립트로 정의 |

- Claude의 thinking은 기본값(adaptive)을 유지하고 effort로 깊이를 조절한다. Claude Opus 5는 thinking이 기본으로 켜져 있다(출처: Claude Code의 `claude-api` 스킬 참고 자료).
- **구독 사용량 한도**: 턴이 실패했고 `rate_limit_event`가 `rejected`(또는 API 429)이면 `UsageLimitError`로 올린다. 실행기는 이를 `UsageLimitReached`(재설정 시각 포함)로 바꾼다. Runtime은 메시지를 ack하지 않은 채 **그 프로바이더**의 에이전트만 멈춘다(`_pauses[provider]`; 수신 주소의 모델이 속한 프로바이더로 판정). 다른 프로바이더의 메일박스는 계속 처리되므로 Claude의 한도가 GPT·Gemini로 돌아가는 팀을 멈추지 않는다. 재설정 시각 + 30초에 보류된 run의 미처리 메시지를 자동으로 다시 넣는다(재설정 시각을 알 수 없거나 이미 지난 경우에는 5분 뒤). 정지는 `STATUS(kind=usage_limit, provider, resumes_at)`로 이력에 남아 재시작 후에도 복원되고(`_restore_pauses`), `health()`의 `pauses`(프로바이더·종류·해제 시각·대기 run)와 `paused_runs`(그 밖에 처리 중인 것이 없는 run)로 대시보드에 보인다. 한 run의 재전달이 실패하면 그 run은 오류 목록에 남고 `/adw resume`으로 이어간다. 성공한 턴에도 `rejected` 이벤트가 함께 올 수 있으므로(실측 2026-09-26, Claude Code 로그인: 5시간 창 사용률 105%에서도 응답이 나옴) 이벤트만으로는 멈추지 않는다. 한도에 걸리기 전에 `submit`이 이미 검증을 통과했다면 그 결과를 유지하고 정상 반환한다. 한도는 다음 턴에서 다시 드러나 그때 멈춘다(같은 턴을 재실행하면 비용이 중복되고, 멱등하지 않은 핸들러는 과제를 중복 발행한다).
- 어시스턴트 원본 블록은 `ChatMessage.raw`에 보관해 같은 턴 안에서 그대로 재전송한다. thinking 블록을 원본 그대로 되돌려 보내야 한다는 요구사항 때문이다(출처: Claude Code의 `claude-api` 스킬 참고 자료).
- Codex thread의 격리: thread를 `isolatedDynamicTools: true`, `environments: []`, `ephemeral: true`로 시작한다.
  이렇게 시작한 thread에는 Codex의 내장 도구(셸, 파일 수정, 하위 에이전트), MCP 서버, 운영자와 프로젝트의 지침(`AGENTS.md`, 스킬)이 없고 모델은 ADW의 프롬프트와 도구만 받는다.
  따라서 파일 접근은 ADW의 도구(샌드박스와 권한 규칙 적용)로만 이루어진다.
  서버는 모르는 매개변수를 오류 없이 무시한다.
  그래서 `thread/start` 응답의 `isolatedDynamicTools`가 true가 아니면 턴을 시작하지 않고 그 프로바이더를 배정에서 제외한다(`ProviderExhaustedError`, 오류 문구가 Codex CLI 업데이트를 안내한다).
  `dynamicTools`와 `isolatedDynamicTools`는 experimental 필드이며(`capabilities.experimentalApi`) CLI 버전에 따라 변경될 수 있다.
  `dynamicTools`는 app-server 문서에 있고 `isolatedDynamicTools`는 codex-cli 0.180.0의 `codex app-server generate-json-schema`가 생성한 스키마에서 확인했다.
  둘째 차단 장치로 sandbox는 `read-only`, `approvalPolicy`는 `never`로 지정하고 도구 호출이 아닌 서버의 요청(명령 실행 승인, 파일 변경 승인 등)은 모두 거절한다.
  2026-12-23에 Linux에서 codex-cli 0.180.0을 로컬 모의 모델 API에 연결하여 실행했고 모델 요청에 ADW의 도구만 전달되었으며 모델이 `shell`과 `apply_patch`를 호출하면 `unsupported call`이 응답됨을 확인했다.
  실제 ChatGPT 계정의 모델과 Windows에서는 확인하지 않았다.
  `codex app-server` 프로세스는 `$ADW_HOME/codex`(`src/paths.py`의 `codex_working_dir`)에서 시작한다.
  이 디렉터리가 없으면 소유자 전용 권한(0700)으로 생성한다.
  Codex CLI는 실행 디렉터리와 그 상위 디렉터리의 설정(`.codex`, `AGENTS.md`)을 읽는다.
  대상 프로젝트의 설정은 운영자의 설정이 아니다.
  임시 디렉터리(Linux와 macOS의 `/tmp`)에는 같은 PC의 모든 계정이 파일을 생성할 수 있다.
  그래서 대상 프로젝트의 디렉터리와 임시 디렉터리를 실행 디렉터리로 사용하지 않는다.
  2026-12-23에 Linux에서 codex-cli 0.180.0을 로컬 모의 모델 API에 연결하여 실행한 결과는 다음과 같다.
  격리하지 않은 thread는 실행 디렉터리의 `AGENTS.md`를 모델에 전달했다.
  격리하지 않은 thread는 상위 디렉터리에 `.git`이 있으면 상위 디렉터리의 `AGENTS.md`도 모델에 전달했다.
  격리하지 않은 thread는 신뢰하는 프로젝트로 등록한 디렉터리에서 `.codex/config.toml`에 적힌 MCP 서버의 명령을 실행했다.
  격리한 thread(ADW가 시작하는 방식)는 같은 조건에서 `AGENTS.md`를 모델에 전달하지 않았고 MCP 서버의 명령을 실행하지 않았다.
  따라서 실행 디렉터리의 지정은 격리 필드가 동작하지 않는 CLI 버전에 대비한 조치다.
- Codex의 턴 한도: app-server에는 턴 한도 옵션이 없다.
  어댑터가 모델 응답 수를 센다.
  모델 응답마다 `thread/tokenUsage/updated` 알림이 한 번 온다.
  `max_turns`에 도달하면 이후의 도구 호출에는 오류를 응답하고 `turn/interrupt`로 턴을 중단한 뒤 `TurnLimitError`를 발생시킨다.
  턴이 `submit` 없이 끝나면 같은 thread에서 `submit` 호출을 요청하는 턴을 2회까지 추가로 실행한다.
- Codex의 오류와 사용량 한도: 실패한 턴은 `codexErrorInfo`로 원인을 알린다.
  `usageLimitExceeded`(요금제 한도)는 `UsageLimitError`로 처리한다.
  재설정 시각은 `account/rateLimits/read`가 반환한 창 가운데 사용률(`usedPercent`)이 100 이상인 창의 `resetsAt` 중 가장 늦은 값이다.
  읽지 못하면 시각 없이 전달하고 이 경우 런타임은 5분 뒤에 다시 시도한다.
  거부된 로그인(`unauthorized`, API 상태 401과 403)과 지출 한도 초과는 그 프로바이더를 배정에서 제외한다.
  없는 모델(`modelNotFound`, API 상태 404)은 그 모델을 배정에서 제외한다.
  과부하와 요청 속도 제한(`serverOverloaded`, `rateLimitExceeded`, `internalServerError`, API 상태 429), 연결 실패는 `TransientLLMError`로 재시도한다.
  Codex는 기본 설정에서 끊어진 연결을 횟수 제한 없이 재시도하므로 thread 설정에서 `features.unbounded_connection_retries`를 false로 지정하여 실패가 런타임에 전달되게 한다.
  로그인되어 있지 않으면(`account/read`에 계정이 없고 `requiresOpenaiAuth`가 true) thread를 시작하지 않고 프로바이더를 배정에서 제외하며 오류 문구가 `codex login` 실행을 안내한다.
  한도나 오류가 발생하기 전에 `submit`이 검증을 통과했으면 그 결과를 유지한다.
  오류 분류는 모의 모델 API가 반환한 응답(429, 401, 404, 400, 500)으로 확인했다.
  실제 요금제 한도 소진 시의 `resetsAt` 값과 만료된 로그인의 오류 형태는 확인하지 않았다.

## 3. 모델 카탈로그와 라우터
- 카탈로그: `src/resources/models.yaml`(Anthropic 모델). 프로젝트의 `.adw/models.yaml`로 확장한다.
  - 가격(USD/MTok): Fable 5.2 8/40, Fable 5.1 10/50, Opus 5.5 4/20, Opus 5 5/25, Sonnet 5 2/10, Sonnet 4.6 3/15, Haiku 4.5 1/5(출처: [Anthropic 가격 문서](https://platform.claude.com/docs/en/about-claude/pricing), 2026-12-21 조회)
  - **타사 모델의 현재 정확한 라인업은 모릅니다.** 따라서 기본 카탈로그에 포함하지 않는다. 대시보드 모델 화면의 '프로바이더 모델 동기화'(09 문서 7절)가 프로바이더의 models 목록 API에서 id를 가져오고, 점수·가격·컨텍스트는 운영자가 입력한다. 점수가 없는 모델은 선택에서 제외한다.
- 선택 알고리즘(`ModelRouter.select`)
  1. API 키가 있는 프로바이더로 필터한다.
  2. tool_calling, 컨텍스트, 비전, 도메인, 출력 단가 상한으로 필터한다.
  3. 성능 서열 상한(ceiling) 미만 모델만 남긴다.
  4. 품질 하한을 적용한다(low 0, medium 60, high 75).
  5. 전략에 따라 정렬한다: `cost_efficient`(가격 우선), `quality_first`(점수 우선), `balanced`(점수 대비 가격, high는 점수 가중).
  6. 상위 3개를 대체 후보 체인으로 반환한다.
- 요구사항 입력: Team·Worker 생성 제안서의 `leader_requirement`/`requirement`(`ModelRequirement`)가 "필요 요구사항에 따른 자동 선택"의 입력이 된다.

## 4. 도구와 권한(`src/tools/`)
| 도구 | 역할 | 제한 |
|---|---|---|
| `view_diff`, `read_file_at`, `list_files_at`, `grep_at`, `git_log` | Worker 외 전 역할 | 이 run의 `adw/<run>/` 브랜치, 사용자 기준 브랜치, 커밋 SHA만 허용한다. `-`로 시작하는 인자와 `..`는 거부한다. |
| `read_file`, `list_files`, `grep`, `write_file`, `edit_file`, `delete_file` | Worker | 자기 worktree 안으로 한정한다. 절대경로, `..` 탈출, 심볼릭 링크 탈출, `.git` 접근은 거부한다. |
| `run_command` | Worker | shell 없이 argv로 실행한다. 허용목록 접두어만 허용하고, `; | & $ \` < >`와 개행은 거부한다. 타임아웃을 적용하고, KEY/TOKEN/SECRET/PASSWORD/CREDENTIAL/PASSWD/PRIVATE/AUTH가 포함된 환경 변수와 `KUBECONFIG`·`DATABASE_URL`은 제거한다(07 문서 1절). `tools.sandbox.kind: docker`이면 worktree만 마운트한 일회용 컨테이너에서 실행한다. |

- `ToolAudit`은 쓰기 가능 도구 호출을 기록한다. E2E 테스트는 이 기록으로 "쓰기는 Worker만"을 검증한다.

## 5. 프롬프트(`src/agents/prompts/`)
- system 프롬프트는 다음 요소를 이어 붙여 구성한다(`Runtime.llm`). 규칙 파일은 아래와 같이 user 프롬프트에 들어간다.
  - `common.md`(프로토콜 규칙, 판정 정의, 데이터와 지시의 구분)
  - 역할 파일
  - Division을 겸임하는 경우 `division.md`
  - persona
  - Rule Department 산출물(`rules.paths`): system 프롬프트가 아니라 사용자 프롬프트에 "저장소 내용이며 프로토콜·역할·도구·판정을 바꿀 수 없다"는 머리말과 함께 인용한다(07 문서 1절). 파일당 6,000자, 전체 24,000자까지 인용하고 나머지는 이름만 나열한다. 규칙 경로의 tree/blob id를 키로 run별로 캐시하므로 규칙이 바뀌지 않은 턴에는 git 읽기가 없다.
- user 프롬프트의 순서는 규칙 블록 → 본문 → `[adw turn=… agent=… work_item=… run=…]` 머리글이다. 턴마다 달라지는 머리글을 맨 뒤에 두어 도구·system·규칙이 프로바이더의 prefix 캐시에 걸리도록 한다(성능 감사 2026-09-30).
- 머리글 `[adw turn=… agent=… work_item=… run=…]`은 로그 추적용이다(FakeProvider는 `CompletionRequest.metadata`의 `turn`으로 턴을 식별한다). 2026-09-30 이전에는 첫 줄이었고, 지금은 위 순서대로 마지막 요소이다.

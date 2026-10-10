# 동적 에이전트 워크플로우(ADW) — 설계 및 구현 계획

> 2026-09-23 승인 원본이다. 이 문서는 갱신하지 않는다. 현행 구현과의 차이(모듈 구성, 기본 모델, 추가 기능)는 [00-overview 6절](00-overview.md)을 본다.

## Context
- 저장소 `molecularpaper/agent-dynamic-workflow`(브랜치 `dev`)는 Python용 `.gitignore`만 있는 빈 저장소이다. 기획서 `Agent_Workflow.md`를 바탕으로 **설계 문서 전체와 동작하는 구현**을 만든다.
- 사용자 결정사항
  1. 산출물: 설계 문서 + 전체 구현.
  2. 모델: `Management`(Director, Division, HR)는 **Claude로만** 동작한다. 하위 계층(Manager, Planner, Leader, Worker)은 요구사항에 맞춰 **모든 AI 프로바이더 중에서 자동 선택**한다.
  3. 메신저: **Discord만 구현**한다. Telegram은 이번 범위에서 제외한다. 메신저 포트 인터페이스는 유지하여 추후 전송 계층을 추가할 수 있게 한다.
  4. **내부 이벤트 저장소(DB)를 만들지 않는다. 모든 에이전트는 메신저로 소통한다.** 메신저가 곧 통신 계층이자 대화 원장이다.
- 기본 방침: 워크플로우의 **절차**(지시 → 계획 → 검토 → 병합)는 결정론적 코드로 고정한다. **조직 구성, 작업 분해, 판정**은 LLM이 동적으로 결정한다.

## 1. 전체 아키텍처
```
            ┌──────────────────── Discord 서버 (유일한 통신·기록 매체) ─────────────────────┐
사용자 ───▶ │ #adw-control  │ run 포럼 게시글 │ Division 스레드 │ Department/Team 스레드 ... │
            └───────▲───────────────────────────────┬──────────────────────────────────────┘
                    │ 게시(webhook/봇, 레이트리밋 큐)   │ 수신(gateway 이벤트)
            ┌───────┴───────────────────────────────▼──────┐
            │ ADW Runtime: Message Router → Agent Handlers  │  (상태는 메모리 캐시일 뿐, 재시작 시
            │  (역할별 상태머신, DAG 스케줄러)                  │   메신저 이력 + git에서 재구성)
            └──┬───────────────┬────────────────┬───────────┘
      Agent Executor     Tool Registry        GitOps
      (LLM 프로바이더)    (역할별 권한)         (브랜치·worktree·병합·PR)
```
- 에이전트 간의 모든 지시, 제출, 검토, 제안, 판정, 질의는 **메신저 메시지로만** 전달한다. 프로세스 내부에서 직접 함수 호출로 전달하지 않는다.
  - 에이전트 A가 턴을 마치면 Runtime이 결과를 메시지로 게시한다.
  - Router는 메신저에서 수신한 메시지만 보고 수신자 에이전트 B의 핸들러를 실행한다.
- 영속 상태는 두 곳에만 둔다.
  - ① 메신저 이력: 대화, 판정, 진행 상태, 비용 기록.
  - ② git: 산출물과 브랜치 상태, `.adw/org/registry.yaml`.
- 별도 DB와 이벤트 로그 파일은 만들지 않는다. 로컬 디스크에는 Worker의 git worktree(작업 디렉터리)만 둔다.

## 2. 조직 모델(기획서 매핑)
| 소속 | 역할 | 모델 | 권한 |
|---|---|---|---|
| Management | Director, Division, HR | Claude 전용(기본 `claude-opus-5-5`(2026-09-25 사용자 결정), 설정으로 `claude-opus-5`/`claude-fable-5-1` 교체) | 읽기 전용 git 도구 + 판정 |
| Department | Manager, Planner | ModelRouter 자동 선택 | 읽기 전용 |
| Team | Leader | ModelRouter 자동 선택 | 읽기 전용 |
| Team | Worker | ModelRouter 자동 선택 | **유일한 파일 쓰기**(자기 worktree 한정) + 허용된 명령 실행 |

- 성능 서열(Management > Department > Team)은 카탈로그의 `performance_score`로 강제한다.
  - Team 에이전트의 점수는 소속 Department의 Manager 점수보다 낮아야 한다.
  - Department 에이전트의 점수는 상위 Management 에이전트 점수보다 낮아야 한다.
  - HR이 모델 선택 결과를 검토한다.
- Department가 하나뿐인 Division은 그 Department의 Manager가 Division을 겸임한다. 겸임 Manager는 Management 역할이므로 Claude로 실행한다. HR은 인사(HR) Department들의 Division을 겸한다.
- 초기 조직(seed): `hr`(HR), `engineering`(Develop, QA), `governance`(Rule, Document). 이후 재편은 HR이 제안한다.
- 조직 레지스트리 `.adw/org/registry.yaml`
  - git에 커밋한다. Runtime의 시스템 커밋으로 기록한다.
  - "파일 쓰기는 Worker만" 원칙은 에이전트에게 적용되고, Runtime은 예외이다.
  - 사람이 읽는 `ORG_CHART.md`는 HR Department의 Worker가 작성한다.
  - 조직 변경 제안과 승인 과정은 메신저의 `#adw-org` 채널에 남는다.

## 3. 메신저 통신 프로토콜(핵심)
**메시지 봉투(Envelope)**
- 사람이 읽는 본문과 기계가 읽는 JSON 블록으로 구성한다.
  ```
  [engineering/Division → develop/Manager] 작업지시 WO-3.1: 로그인 API 구현 …(요약)
  ```adw
  {"v":1,"run":"r20260923-01","id":"<uuid>","type":"WORK_ORDER","from":"div:engineering",
   "to":"mgr:develop","reply_to":null,"work_item":"WO-3.1","branch":"adw/r…/develop.1/_dept",
   "payload":{…},"usage":{"model":"…","in":1234,"out":567,"usd":0.012}}
  ```
  ```
- 메시지 유형
  - 지시와 계획: `DIRECTIVE`, `ANALYSIS`, `ORG_ASSESSMENT`, `ORG_PROPOSAL`, `DISPATCH_PLAN`, `WORK_ORDER`, `PLAN`.
  - 제출과 판정: `SUBMISSION`, `REVIEW{verdict}`, `TEAM_PROPOSAL`, `WORKER_PROPOSAL`.
  - 통제: `ESCALATION`, `QUESTION`/`ANSWER`(사용자 포함), `MERGE_NOTICE`, `STATUS`, `FINAL_REPORT`.
- 크기 제한 대응
  - Discord 메시지 본문은 2,000자로 제한된다.
  - 큰 payload(계획서, 검토 의견)는 `envelope.json` 또는 `.md` **첨부 파일**로 보낸다.
  - 코드 diff는 첨부하지 않고 **git ref/커밋 SHA로만 참조**한다. 검토자는 git 읽기 도구로 직접 조회한다.

**라우팅·멱등성·복구**
- Router는 수신 메시지의 `to`로 핸들러를 선택한다.
- 멱등 처리
  - 처리 완료 여부는 "해당 메시지 `id`를 `reply_to`로 가진 응답 메시지가 존재하는가"로 판정한다.
  - 봇 자신이 게시한 메시지(webhook 메시지 포함)도 수신 대상이다.
- `adw resume <run>`
  1. run 포럼 게시글과 하위 스레드 이력을 Discord channel messages 조회 API로 페이지 단위로 읽는다.
  2. git 브랜치 상태와 대조한다.
  3. 응답이 없는 메시지부터 재처리한다.
- 에이전트 대화 맥락: 매 턴마다 해당 작업 스레드에서 자신과 관련된 메시지를 모아 새 LLM 대화를 구성한다. 대화 이력을 별도로 저장하지 않는다.
- 비용 집계: run 스레드 전체 봉투의 `usage`를 합산한다. 예산 임계치에 도달하면 Director가 `QUESTION`으로 사용자 승인을 요청하고 일시정지한다.
- Director의 현황 문서: run 포럼 게시글의 **고정(pinned) `STATUS` 메시지**를 Director가 갱신하고, 최종 `FINAL_REPORT`는 PR 본문에도 넣는다. 파일로 필요하면 `adw status --export`로 메신저 이력에서 렌더링한다.

**채널 구조**
- **Discord(`discord.py`)**
  - `#adw-control`: slash command `/adw run base:<branch> instruction:<text>`, `/adw status`, `/adw answer`, `/adw cancel`를 받는다. slash command에는 privileged intent가 필요 없다.
  - `#adw-org`: HR ↔ Director 조직 제안을 주고받는다.
  - `adw-runs` 포럼: run마다 게시글 1개를 만든다(Director ↔ Division).
  - Division별 텍스트 채널: Department 작업지시마다 스레드를 만든다(Division ↔ Manager ↔ Planner ↔ Leader ↔ Worker). Discord 스레드는 중첩할 수 없으므로 Team/Worker 대화는 Department 스레드 안에서 `to` 주소로 구분한다.
  - 화자 표시: 채널 webhook의 `username`/`avatar_url` 오버라이드로 에이전트별 이름과 아바타를 쓴다. 에이전트는 동적으로 생성되므로 봇 계정을 에이전트마다 만들 수 없다.
  - 스레드의 봇·사용자 메시지 본문을 읽기 위해 MESSAGE_CONTENT intent를 켠다.
- **레이트리밋 큐**: 대상별 토큰 버킷과 429 `retry_after`를 준수한다. 메시지를 합치지 않는다. 각 메시지는 프로토콜 단위이다.

**메신저 전송 방식의 알려진 제약(설계 문서에 명시)**
- 처리량 상한은 Discord 한도가 결정한다. 전역 한도는 50 req/s이고, 웹훅당 약 30건/분이다. Division 채널별로 웹훅을 나눠 병렬도를 확보한다.
- 테스트용 `InMemoryMessenger`는 같은 인터페이스를 구현한 테스트 더블이다. 운영 경로에서는 쓰지 않는다.

## 4. 워크플로우 단계
**판정(Verdict) 정의**
- `APPROVE`: 승인.
- `FEEDBACK`: 같은 브랜치에서 수정한다.
- `REJECT`: 브랜치를 부모 HEAD로 리셋하고 재계획한다. 제안서였다면 해당 제안을 종결한다.
- 역할별 허용 판정은 기획서를 따른다. Director는 APPROVE/FEEDBACK만 허용한다.

**단계**
1. **Intake**: `/adw run`(또는 CLI `adw run`, 이 경우에도 명령은 메신저에 게시한다)으로 시작하고 Director에게 `DIRECTIVE`를 보낸다.
2. **Director**가 분석한다. 모호하면 사용자에게 `QUESTION`을 보낸다. 이후 HR에게 지시사항을 전파하고 대기한다.
3. **HR.ORG_ASSESS**
   - 조직이 충분하면 종료를 알린다.
   - 부족하면 근거를 포함한 `ORG_PROPOSAL`(Department 생성·통폐합, Division 생성)을 Director에게 보내고, Director 피드백을 반영해 재제출한다.
   - 승인되면 레지스트리에 반영하고 Manager/Planner를 배치한다(모델 자동 선택).
4. **Director.DISPATCH_PLAN**: Division 작업지시를 DAG(`depends_on`)로 작성한다. 작업용 브랜치를 생성한다. 조직 변경이 있었다면 HR 조직도 문서화 작업을 마지막에 추가한다.
5. **Division**: Department별 `WORK_ORDER`를 보낸다. Division 내부 의존성도 허용한다(예: QA는 Develop이 병합된 뒤 시작).
6. **Manager**
   - Planner의 `PLAN`을 검토한다(approve/reject/feedback).
   - 적합한 Team이 없으면 HR에게 `TEAM_PROPOSAL`을 보낸다.
   - Leader에게 작업을 지시한다.
7. **Leader**
   - 작업을 Worker 과제로 분할한다.
   - Worker가 부족하면 `WORKER_PROPOSAL`을 Manager에게 보내고, Manager가 검토해 HR에 전달한다. HR 피드백은 Manager를 거쳐 Leader가 수정한다.
8. **Worker**: 자기 worktree에서 작업하면 Runtime이 커밋한다. 커밋 SHA를 담아 `SUBMISSION`을 보내고 Leader 검토 루프를 거친다.
9. **상향 병합과 검토 연쇄**
   - 모든 Worker 과제 승인 → Team 브랜치로 병합 → Manager 검토.
   - 모든 Team 승인 → Department 브랜치로 병합 → Division(겸임 Manager의 경우 Director) 검토.
   - **Division 승인 시 작업용 브랜치에 병합**하고 Director에게 제출한다. Director는 병합 커밋들의 first-parent diff를 검토한다.
10. **Director 피드백**: 후속 작업지시(새 라운드 브랜치)를 만든다. QA 결함 등 교차 Division 수정은 DAG에 동적으로 추가한다.
11. **완료**: 전체 checks를 실행하고 `FINAL_REPORT`를 작성한다. 이후 push하고 PR(작업용 → 사용자 지정 브랜치)을 생성한 뒤 사용자에게 보고한다.

**통제 장치**
- 루프 한도: `max_feedback_rounds`=3, `max_rejects`=2. 초과하면 `ESCALATION`을 올리고, 최상위에서는 사용자에게 질의한다.
- 에이전트별 `max_turns`를 둔다.
- 병렬 처리: asyncio와 프로바이더별 세마포어를 쓴다. git ref 쓰기는 단일 락으로 직렬화한다.

## 5. 에이전트 런타임(멀티 프로바이더)
- `LLMProvider` 프로토콜과 어댑터
  - `AnthropicProvider`(공식 `anthropic` SDK)
    - 스트리밍 + `get_final_message()`를 사용한다.
    - effort는 `output_config.effort`로 지정한다(adaptive thinking 기본).
    - `stop_reason=="refusal"`을 처리하고, 서버측 fallbacks(`server-side-fallback-2026-07-01`, `"default"`)를 켠다.
    - 강제 `tool_choice`를 쓰지 않는다(auto + strict tool).
  - `OpenAICompatProvider`(`openai` SDK Chat Completions + tools): `base_url`만 바꿔 OpenAI, DeepSeek, xAI, Mistral, Groq, OpenRouter, Ollama, vLLM 등을 처리한다.
  - `GeminiProvider`(`google-genai`, 선택 extra).
  - `FakeProvider`(테스트용).
- `config/models.yaml` 카탈로그
  - Anthropic 항목(Opus 5 $5/$25, Opus 5.5 $4/$20, Sonnet 5 $2/$10, Haiku 4.5 $1/$5 per MTok)은 검증된 값을 넣는다.
  - **타사 모델의 현재 정확한 라인업은 모릅니다.** 템플릿으로 두고 `adw models sync`로 각 프로바이더의 models 목록 API에서 가져온다. 점수는 운영자가 설정한다.
- `ModelRouter`
  - 처리 순서: API 키가 있는 프로바이더로 필터 → capability(tool_calling 필수) 필터 → 성능 서열 상한 적용 → 전략(`cost_efficient`/`balanced`/`quality_first`)으로 선택.
  - 대체 후보 체인을 함께 반환한다.
- `AgentExecutor`
  - 프로바이더 중립 tool loop이다.
  - 최종 산출은 종료 도구 `submit_<turn>`(pydantic 스키마)로 받는다. 검증에 실패하면 재시도시킨다.
  - 결과는 봉투로 변환해 메신저에 게시한다.
- 도구
  - fs 도구: read/write/edit/glob/grep. worktree 루트로 경로를 제한하고 `.git` 접근과 심볼릭 링크 탈출을 차단한다.
  - git 읽기 도구: `view_diff`, `read_file_at`, `list_files_at`, `grep_at`.
  - `run_command`: 허용목록과 타임아웃을 적용한다.
  - 역할별 도구 세트는 `permissions.py`에서 정한다.
- 프롬프트: `agents/prompts/<role>.md`(공통 프로토콜 서문 + 역할 지침 + persona)로 구성한다. Rule Department의 산출물(`rules.paths`)을 주입하고, 저장소 내용과 메신저 사용자 입력은 데이터로 취급한다.

## 6. Git 전략
- 브랜치 이름(ref의 디렉터리/파일 충돌을 피하도록 리프 이름에 `_` 접두어를 쓴다)
  - 작업용: `adw/<run>/_base`
  - Department: `adw/<run>/<dept>.<n>/_dept`
  - Team: `…/<team>/_team`
  - Worker: `…/<team>/<worker>.<m>`
- 생성 순서는 기획서와 같다. Worker만 `git worktree`를 가진다.
- 병합: `git merge-tree --write-tree` → `commit-tree` → `update-ref`(CAS)로 처리하므로 통합 브랜치에는 worktree가 필요 없다(git 2.43 확인). 병합할 때마다 메신저에 `MERGE_NOTICE`를 게시한다.
- 충돌: 자식 브랜치 쪽에서 해결한다. Runtime이 부모를 자식으로 병합해 충돌 마커를 남기면 Worker가 ConflictResolution 과제로 해소한다.
- REJECT 시 해당 브랜치를 리셋한다. 완료 시 push하고 GitHub REST로 PR을 생성한다(`GITHUB_TOKEN`).

## 7. 저장소 구성(생성할 파일)
```
pyproject.toml (uv, python>=3.11; deps: anthropic, openai, pydantic, pydantic-settings, typer, pyyaml, httpx, discord.py;
                extras: gemini(google-genai); dev: pytest, pytest-asyncio, ruff)
README.md
docs/design/ 00-overview, 01-organization, 02-messaging-protocol, 03-workflow, 04-agent-runtime,
             05-git-strategy, 06-recovery, 07-security-cost, 08-configuration, 09-operations, references.md
config/models.yaml, config/default-org.yaml, config/adw.example.yaml
src/adw/ cli.py config.py
  domain/{org,work,proposals,envelope}.py
  messaging/{base,envelope_codec,router,ratelimit,discord_transport,memory_transport}.py
  orchestration/{runtime,dag,review_loop,director,division,hr,department,team,escalation,budget,recovery}.py
  agents/{executor,factory,schemas,context_builder}.py agents/prompts/*.md
  llm/{base,anthropic_provider,openai_compat_provider,gemini_provider,fake_provider,catalog,router}.py
  tools/{base,fs,gitread,shell,permissions}.py
  gitops/{naming,service,merge,pr}.py
tests/unit/... tests/integration/test_e2e_run.py
```
- CLI 명령: `adw init | serve | run | status [--export] | resume | cancel | org show | models list|sync|check`

## 8. 구현 순서(각 단계마다 커밋하고 `dev`에 push)
1. 스캐폴드, 도메인 모델, 봉투 코덱, 설정
2. 메신저 전송 계층(포트, 레이트리밋, Discord, InMemory)과 Router
3. LLM 계층(프로바이더, 카탈로그, 라우터, executor, 도구 권한)
4. GitOps
5. 오케스트레이션(역할 핸들러, 검토 루프, DAG, HR 조직 변경, 에스컬레이션, 예산, 복구)
6. CLI, 설계 문서(한국어, 출처 표기), README

## 9. 검증
- `uv run ruff check`, `uv run pytest`
- 단위 테스트: 봉투 인코딩/디코딩(분할·첨부), 멱등 판정(reply_to), 레이트리밋 큐, 라우터 성능 서열, 경로 샌드박스, 역할별 도구 차단, 판정 의미론, DAG 검증, ref 명명 충돌 부재
- **E2E**(FakeProvider + InMemory 메신저 + 임시 git 저장소 + PR API mock)
  - 시나리오: 지시 → HR의 Department 생성 제안 → Director 피드백 → 승인 → Develop/QA → FEEDBACK/REJECT → 충돌 해결 → PR
  - 확인 항목
    - **모든 에이전트 간 전달이 메신저 메시지로만 이루어졌는지**(transcript 검사)
    - 병합 순서, Worker만 파일을 썼는지
    - 중간에 Runtime을 재시작한 뒤 메신저 이력만으로 재개되는지
- 제약: 이 환경에는 LLM API 키가 없고, discord.com으로 나가는 연결이 차단되어 있다. 따라서 실제 모델 호출과 Discord 연동은 여기서 검증할 수 없다. Discord 전송 계층은 HTTP/gateway 모의 객체로 테스트하고, 실연동 절차는 `09-operations.md`에 문서화한다.

## 출처
- Claude Agent SDK 레퍼런스: https://code.claude.com/docs/en/agent-sdk/python
- Claude 모델 ID, 가격, effort, refusal/fallbacks: Claude Code 번들 `claude-api` 스킬(models 표, `shared/model-migration.md`, 2026-06-24 캐시)
- Discord 레이트리밋과 웹훅 오버라이드: https://discord.com/developers/docs/topics/rate-limits , https://discord-webhook.com/en/blog/discord-webhook-username-avatar/
- Discord privileged intent: https://support-dev.discord.com/hc/en-us/articles/4404772028055 , https://discordpy.readthedocs.io/en/latest/intents.html
- git merge-tree / worktree: https://git-scm.com/docs/git-merge-tree , https://git-scm.com/docs/git-worktree

# 09. 운영

## 1. 설치

사전 요구사항:

| 요구사항 | 이유 |
|---|---|
| Python 3.11 이상 | `pyproject.toml`의 `requires-python`이 요구하는 버전이다. |
| git 2.38 이상(호스트 실행 파일) | 통합 브랜치 병합이 `git merge-tree --write-tree`를 쓴다(05 문서 2절, 출처: [git 2.38 릴리스 노트](https://github.com/git/git/blob/master/Documentation/RelNotes/2.38.0.txt)). 런타임과 단일 실행 파일 모두 호스트의 `git`을 호출한다. |
| uv(권장) 또는 pip | 의존성을 설치한다. 워크플로(`claude-code-review.yml`, `desktop-build.yml`)와 로컬 검증은 `uv sync --frozen`으로 `uv.lock`을 고정한다. |
| Docker(선택) | `tools.sandbox.kind: docker`일 때만 필요하다(07 문서 1절). |
| `claude` CLI(선택) | `models.providers.anthropic.kind: claude_code`일 때만 필요하다(08 문서 5절). |
| `codex` CLI(선택) | kind가 `codex`인 프로바이더를 사용할 때만 필요하다(08 문서 6절). |
| `agy` CLI(선택) | `kind`가 `antigravity`인 프로바이더를 사용할 때만 필요하다(08 문서 7절). |

```bash
uv sync                      # 또는 pip install -e .   (PyPI 배포는 없다. 소스 설치만 지원한다)
uv sync --extra <name>       # 아래 표의 extra가 필요할 때
```

| extra | 용도 | 필요한 경우 |
|---|---|---|
| `gemini` | `google-genai` | Gemini 프로바이더를 사용할 때 필요하다. |
| `claude-code` | `claude-agent-sdk` | Claude Code 로그인(구독)으로 Management를 실행할 때 필요하다(08 문서 5절). 단일 실행 파일에서 쓰려면 빌드 환경에도 설치해야 한다(8절). |
| `desktop` | `pywebview` | 데스크톱 프로그램(`adw-desktop`)을 창으로 띄울 때 필요하다(없으면 시스템 브라우저를 사용한다). |
| `build` | `pyinstaller` | 단일 실행 파일을 빌드할 때 필요하다(8절). |
| `debug` | `debugpy` | 디버거를 연결하는 `--debug-port` 옵션과 Debug 빌드를 사용할 때 필요하다(8절). |
| `dev` | pytest, ruff, pyright | 개발과 테스트에 필요하다. |
| `browser` | playwright | 대시보드 페이지의 브라우저 테스트(`tests/browser`, 개발 전용)를 실행할 때 필요하다. |

## 2. Discord 준비

1. Developer Portal에서 애플리케이션과 봇을 만든다.
2. Bot 설정에서 MESSAGE_CONTENT intent를 켠다(출처: [Discord Message Content Privileged Intent FAQ](https://support-dev.discord.com/hc/en-us/articles/4404772028055), [discord.py Intents 문서](https://discordpy.readthedocs.io/en/latest/intents.html)).
3. 봇을 서버에 초대한다.
   필요한 scope와 권한은 다음과 같다.
   - scope: `bot`, `applications.commands`
   - 권한: Manage Channels, Manage Webhooks, Manage Threads, Create Public Threads, Send Messages in Threads, Read Message History, Add Reactions, Attach Files
     `Manage Threads` 권한은 대시보드에서 run을 삭제할 때 run의 스레드를 삭제하는 데 사용한다(출처: [Discord Channel Resource](https://docs.discord.com/developers/resources/channel), 2026-12-24 확인).
     이 권한이 없는 봇에서는 run 삭제만 거부되고 다른 기능은 그대로 동작한다.
4. `DISCORD_BOT_TOKEN`을 설정하고(환경 변수 또는 대시보드의 'API 키·토큰'), 서버 ID를 `.adw/config.yaml`의 `messenger.discord.guild_id`에 기록한다.
   서버 ID는 Discord 클라이언트의 '개발자 모드'를 켠 뒤 서버 이름을 우클릭 → 'ID 복사'로 얻는다(출처: [Discord 지원 문서](https://support.discord.com/hc/en-us/articles/206346498)).
5. 데스크톱 프로그램에서 '에이전트 실행' 방식으로 런타임을 시작한다(4절).
   시작할 때 `/adw` slash command를 그 서버에 등록한다(관찰 전용 방식의 런타임은 등록하지 않는다).
   프로젝트의 카테고리(이름은 `messenger.discord.category`, 비어 있으면 프로젝트 이름)가 없으면 만들고, 채널(`adw-control`, `adw-org`, `adw-runs` 포럼, `adw-dept-*`; 이름은 `messenger.discord.*` 설정, 08 문서 2절)을 그 카테고리 안에 만든다.
   `adw-control`은 에이전트 실행 방식의 런타임을 시작할 때, 나머지 채널은 처음 사용할 때 만든다.
   명령이 Discord에 보이지 않으면 봇 초대 시 `applications.commands` scope가 빠졌는지와 `guild_id`가 맞는지 확인한다.
6. Discord 서버(길드) 하나에서 여러 프로젝트를 실행할 수 있다(사용자 결정, 2026-12-22).
   데스크톱 프로그램 하나는 프로젝트 하나를 열므로 프로젝트마다 프로그램을 하나씩 실행하고, 각 프로젝트의 설정에 같은 `guild_id`를 입력한다.
   각 프로세스는 자기 프로젝트의 카테고리에 있는 채널의 메시지와 명령만 처리한다(02 문서 5절).
   - `/adw` 명령은 대상 프로젝트의 카테고리에 있는 채널이나 스레드에서 입력한다.
     어느 프로젝트의 카테고리에도 속하지 않는 채널에서 입력한 명령에는 어느 프로세스도 응답하지 않는다.
     Discord는 3초 안에 첫 응답을 받지 못한 명령의 토큰을 무효로 처리한다(출처: [Discord Receiving and Responding 문서](https://docs.discord.com/developers/interactions/receiving-and-responding), 2026-12-22 확인).
   - 카테고리 하나에는 채널을 50개까지, 서버 하나에는 카테고리를 50개까지 둘 수 있다(출처: [Discord Channel 문서](https://docs.discord.com/developers/resources/channel), 2026-12-21 확인, [Discord Account Caps, Server Caps, and More](https://support.discord.com/hc/en-us/articles/33694251638295), 2026-12-22 확인).
     `adw-control`, `adw-org`, `adw-runs`가 3개를 차지하므로 프로젝트 하나의 Department 채널은 47개까지 만들 수 있다.
   - 이름이 같은 프로젝트를 한 서버에서 실행하면 같은 카테고리를 사용하므로 `messenger.discord.category`에 서로 다른 이름을 지정한다.
     카테고리는 이름의 대소문자와 공백의 차이를 구분하지 않고 찾는다.
   - 같은 이름의 카테고리가 여러 개이면 ID가 가장 작은 카테고리, 곧 먼저 생성된 카테고리를 사용한다.
     카테고리가 없는 서버에서 한 프로젝트의 두 프로세스(에이전트 실행 방식과 관찰 전용 방식)를 동시에 시작하면 카테고리가 두 개 생길 수 있다.
     이때도 두 프로세스는 같은 카테고리를 사용하므로, 채널이 없는 나머지 카테고리는 Discord에서 삭제한다.
   - Discord에서 카테고리의 이름을 변경하면 `messenger.discord.category`도 같은 이름으로 변경한다.
     변경하지 않으면 다음에 시작할 때 설정에 있는 이름의 카테고리를 새로 만들고, 이름을 변경한 카테고리에 있는 run은 조회하지 못한다.
   - 런타임이 실행 중일 때 채널을 카테고리 밖으로 옮기거나 카테고리를 삭제하면 그 채널의 메시지를 처리하지 않는다.
     카테고리를 삭제해도 Discord는 그 안의 채널을 삭제하지 않고 채널의 `parent_id`만 제거한다(출처: [Discord Channel 문서](https://docs.discord.com/developers/resources/channel), 2026-12-21 확인).
   - 0.5.2 이하 버전이 만든 채널은 카테고리에 속해 있지 않다.
     새 버전의 런타임을 시작하기 전에 Discord에서 프로젝트 이름의 카테고리를 만들고 기존 채널을 그 카테고리로 옮긴다.
     옮기지 않으면 카테고리에 채널을 새로 만들며, 이전 채널에 있는 run은 조회하거나 재개하지 못한다.

## 3. 대상 프로젝트 준비

1. 데스크톱 프로그램을 실행하고(4절) 열기 화면에서 대상 프로젝트의 git 저장소 폴더를 연다.
   이미 연 프로젝트가 있으면 상단 막대의 프로젝트 이름을 눌러 열리는 팝업에서 다른 폴더를 연다.
   `.adw/config.yaml`과 `.adw/org/registry.yaml`이 없으면 프로그램이 생성한다(`src/project.py::init_project`).
   `adw-desktop --project <project>`로 실행해도 동일하게 생성한다.
2. 설정 화면에서 값을 입력하여 저장한 뒤, 생성된 파일을 커밋한다.
   ```bash
   cd <project> && git add .adw && git commit -m "chore: add ADW configuration"
   ```
3. 런타임을 시작하고 모델 화면의 '모델 배정 점검'으로 모델 배정과 성능 서열을 확인한다(7절).

### 실연동 사전 점검(권장)

- 실제 API 키로 짧은 지시 1건을 실행한다(예: 'README에 한 줄 소개 추가').
  `messenger.type: file`로 설정하면 Discord 없이 실행 화면의 '새 run'으로 실행할 수 있다.
  콘솔 메신저를 사용하던 `adw run --local`은 CLI와 함께 삭제했다.
- 목적: Anthropic 요청 형태(top-level `cache_control`, fallbacks 베타, effort)가 실제 API에서 수락되는지 확인한다.
  단위 테스트는 설치된 SDK의 메서드 시그니처로만 검증한다.

## 4. 실행

ADW는 데스크톱 프로그램으로만 실행한다.
명령줄 인터페이스(`adw` 명령)는 2026-12-09에 삭제했다(사용자 결정).

| 방법 | 절차 |
|---|---|
| 프로그램 실행 | `uv run adw-desktop [--project <repo>] [--port 8765] [--browser] [--no-open] [--verbose]` 또는 단일 실행 파일로 실행한다(8절). 마지막으로 연 프로젝트가 있으면 저장된 실행 방식으로 런타임을 자동으로 시작하고, 런타임을 중지한 상태로 종료했다면 다음 실행에서는 시작하지 않는다(`$ADW_HOME/desktop.json`). |
| 실행 방식 | 런타임이 정지한 동안 상단 막대의 실행 방식 선택 상자에서 선택한다. '에이전트 실행'은 이 프로세스가 run을 처리하고, '관찰 전용'은 에이전트 실행 방식의 다른 프로세스가 run을 처리할 때 메신저 이력과 git만 읽는다(7절). |
| run 시작 | Discord에서 프로젝트 카테고리의 `#adw-control`에 `/adw run base:main instruction:<지시>`를 입력하거나 실행 화면의 '새 run'(`POST /api/runs`)을 사용한다. |
| 질문 응답 | `/adw answer text:<답변> [run:<run id>] [budget_usd:<추가 예산>]` (인자는 이름으로 지정하므로 순서는 무관하다. run을 생략하면 가장 최근 run의 열린 질문에 답한다. 재기동 후 이전 run에 답하려면 run을 지정한다.) 또는 실행 화면의 답변 폼을 사용한다. |
| 예산 도달 | Director가 `QUESTION(kind=budget)`을 게시하고 run이 멈춘다. `/adw answer text:<답변> budget_usd:<추가액>` 또는 답변 폼의 '추가 예산'으로 예산을 늘리면 이어진다(07 문서 2절). |
| 현황 | `/adw status` 또는 실행 화면에서 확인한다. `/adw status`의 답장은 진행도 요약과 상태 문서를 이 순서로 표시한다. 상태 문서는 실행 화면의 '문서' 탭과 `GET /api/runs/{run}`의 `status_markdown`에 있다. |
| 취소 | `/adw cancel run:<run>` 또는 실행 화면의 'run 취소'로 취소한다. |
| run 숨기기와 삭제 | 실행 화면의 run 목록에서 '선택'을 누르고 run을 선택한 뒤 '숨기기' 또는 '삭제'를 누른다(7절의 'run 목록 관리'). 숨긴 run은 '숨김' 탭에서 '숨기기 해제'로 다시 표시한다. 삭제는 에이전트 실행 방식의 프로그램에서만 실행할 수 있다. 진행 중인 run은 삭제할 수 없으므로 먼저 취소한 뒤에 삭제한다. 삭제한 run은 복구할 수 없다. Discord의 `/adw` 명령에는 이 기능이 없다. |
| 재개 | 재시작 후에는 자동이다(`workflow.auto_resume`, 06 문서 3절). 수동 재개는 에이전트 실행 방식의 런타임이 실행 중일 때 Discord `/adw resume run:<run id>` 또는 실행 화면의 '재전달'로 한다. 두 프로세스가 같은 run을 동시에 처리하면 메시지가 중복 처리된다(메시지 이력 파일은 락으로 두 번째 서빙 프로세스를 거부한다). |
| 문제 조치 | 런타임이 시작하지 못하거나 run이 '조치 필요'로 표시되면 화면에 표시된 원인을 확인하고 조치 버튼을 선택한다(7절의 '문제 진단과 조치'). Discord에서는 `ERROR` 메시지의 요약으로 원인을 확인하고, 원인을 해결한 뒤 `/adw resume run:<run id>`로 멈춘 메시지를 다시 시도한다. |
| 프로바이더 정지 | 플랜 사용량 한도와 일시 오류 쿨다운은 프로바이더별로 걸리고 저절로 풀린다(`STATUS(kind=usage_limit\|retry)`로 이력에 기록). 대시보드 상단 막대의 런타임 상태를 눌러 여는 패널의 '프로바이더 정지' 행과 run 목록의 상태 칩(`사용량 한도 정지 (anthropic)`, `프로바이더 재시도 대기 (openai)`)으로 본다. `/adw resume`은 쿨다운만 즉시 해제한다. |
| 조직 조회 | 조직 화면에서 선택 상자로 대상을 선택하여 조회한다. 프로젝트의 조직은 `HEAD`의 레지스트리다. run의 조직은 실행 화면 '문서' 탭의 '이 run의 조직'에 있고 다른 ref는 `GET /api/org?ref=<ref>`로 조회한다. |
| 모델 | 모델 화면에서 카탈로그 목록, '모델 배정 점검', '프로바이더 모델 동기화'를 제공한다(7절). |

### 삭제한 CLI 명령의 대체 방법

| 삭제한 명령 | 대체 방법 |
|---|---|
| `adw init` | 데스크톱 프로그램이 프로젝트를 열 때 설정 파일과 레지스트리를 생성한다(3절). |
| `adw serve`, `adw serve --dashboard` | 실행 방식 '에이전트 실행'을 사용한다. 대시보드는 항상 함께 제공한다. |
| `adw dashboard` | 실행 방식 '관찰 전용'을 사용한다. |
| `adw desktop` | `adw-desktop`을 사용한다. |
| `adw run "<지시>"` | 실행 화면의 '새 run' 또는 `/adw run`을 사용한다. |
| `adw run --local` | 없다. 콘솔 메신저를 삭제했다. Discord 없이 실행하려면 `messenger.type: file`을 사용한다. |
| `adw status <run>` | 실행 화면이나 `/adw status`를 사용한다. |
| `adw status <run> --export <파일>` | 없다. 상태 문서는 실행 화면의 '문서' 탭과 `GET /api/runs/{run}`의 `status_markdown`에서 읽는다. |
| `adw cancel <run>` | 실행 화면의 'run 취소' 또는 `/adw cancel`을 사용한다. |
| `adw resume <run>` | 런타임 시작 시의 자동 재개, 실행 화면의 '재전달', `/adw resume`을 사용한다. |
| `adw org show --ref <ref>` | 조직 화면이나 `GET /api/org?ref=<ref>`를 사용한다. |
| `adw models list` | 모델 화면의 카탈로그 표를 사용한다. |
| `adw models check` | 모델 화면의 '모델 배정 점검'(`GET /api/models/check`)을 사용한다. |
| `adw models sync` | 모델 화면의 '프로바이더 모델 동기화'(`POST /api/models/sync`)를 사용한다. |
| `adw dashboard --host`, 설정의 `dashboard` 섹션, `ADW_DASHBOARD_TOKEN` | 없다. 대시보드는 `127.0.0.1`에서만 제공하고 포트는 `--port`로 지정한다(7절). |

## 5. 검증 방법과 결과

마지막 갱신: 2026-12-09, 커밋 `8e80c04`(Linux, Python 3.13.18, `uv sync --frozen --extra dev --extra browser`).
숫자는 그 시점의 값이며 기준값이 아니다.
자기 환경에서는 "모두 통과"만 확인한다.

| 항목 | 명령 | 결과 |
|---|---|---|
| 정적 검사 | `uv run --frozen ruff check src tests` | 통과한다. |
| 타입 검사 | `uv run --frozen pyright src` | 오류가 4건 발생하며 모두 선택 extra 미설치에 의한 것이다(`pywebview`: `desktop/app.py`, `desktop/controller.py`, `google-genai`: `gemini_provider.py` 2건). `desktop`, `gemini`, `build` extra를 설치한 환경에서는 0건이다. |
| 단위·통합 테스트 | `uv run --frozen pytest -q --ignore=tests/browser` | 384개가 통과하고 1개는 skip된다(`ADW_LIVE_CLAUDE_CODE`를 설정해야 실행하는 Claude Code 실호출 테스트). |
| E2E 시나리오 | `tests/integration/test_e2e_run.py` | 통과한다. |
| 성능 회귀 | `tests/unit/test_perf_regressions.py` | 타임아웃 뒤에도 출력하는 명령의 반환, 출력 상한, 단일 패스 상태 맵, 규칙 캐시, 스레드 파일 탐색을 검증한다. |
| 페이지(브라우저) 테스트 | `uv sync --extra browser && uv run playwright install chromium && uv run pytest tests/browser` | 9개가 통과한다. `playwright`가 없거나 브라우저를 열 수 없으면 skip한다. `ADW_TEST_CHROMIUM`(개발 전용 변수)으로 기존 Chromium을 지정할 수 있다. |

- CI: 린트와 테스트를 실행하는 CI 워크플로는 두지 않는다(`.github/workflows/ci.yml` 삭제, 사용자 결정, 2026-12-12).
  위 정적 검사와 테스트는 로컬에서 실행한다(CLAUDE.md '검증').
  PR에서는 리뷰 워크플로(`claude-code-review.yml`)의 리뷰어가 Python 3.12에서 `ruff`와 `pytest`를 실행하며, `browser` extra를 설치하지 않으므로 `tests/browser`는 skip한다.
  의존성은 `uv.lock`으로 고정한다(`uv sync --frozen --extra dev --extra browser`).

E2E 시나리오는 스크립트 모델, InMemory 메신저, 실제 git 저장소, bare 원격 저장소, PR 모의 객체를 사용하며 다음을 검증한다.
- HR의 Department 생성 제안에 대해 Director가 `FEEDBACK` 후 `APPROVE`하고, 레지스트리가 커밋되는지
- 계획 `FEEDBACK`, Worker `FEEDBACK`과 `REJECT`, 충돌 해결 과제
- 병합 순서(Worker → Team → Department → 작업용)와 QA가 Develop 병합 이후에 시작하는지
- Director `FEEDBACK`의 하향 전파
- 파일 쓰기를 Worker만 했는지
- 모든 메시지가 메신저를 경유하고 ack되었는지
- push와 PR 생성
- 중단 후 새 Runtime의 재개, 예산 정지와 재개

## 6. 이 환경에서 검증하지 못한 항목

- 실제 LLM 호출: 이 개발 환경에는 LLM API 키가 없다.
  Anthropic 어댑터는 요청 형태(fallbacks 베타, effort, 강제 tool_choice 미사용, refusal 처리)를 모의 클라이언트로 검증했다.
- 실제 Discord 연동: 이 개발 환경에서는 discord.com으로 나가는 연결이 차단되어 있다.
  채널 라우팅 규칙과 봉투 인코딩은 단위 테스트로 검증했다.
  실연동은 위 2~4절 절차로 확인해야 한다.
  프로젝트별 카테고리 구분(2절 6항)은 Discord 객체를 대신하는 테스트용 객체로만 검증했다.
  같은 봇 토큰으로 접속한 여러 프로세스가 서버의 메시지와 slash command를 모두 수신한다는 전제와, Discord가 카테고리 이름의 대소문자와 공백 외에는 변경하지 않고 저장한다는 전제는 실제 서버에서 확인하지 않았다.
- Gemini 어댑터: 실 API로 검증하지 않았다.
- Windows 런타임: Worker 명령의 인자 분리(`shlex.split`, POSIX 규칙)와 타임아웃 시 프로세스 그룹 종료(`os.killpg`, POSIX 전용)는 Windows에서 검증하지 않았다.
  데스크톱 창·빌드의 미검증 항목은 8절에 있다.

## 7. 관리자 대시보드

로컬 웹 페이지 한 장으로 run·조직·모델·설정·런타임 상태를 확인하고, slash command와 같은 조치(run 시작, 질문 답변, 취소, 재전달)를 한다.
데스크톱 프로그램(8절)이 항상 함께 제공하며, 대시보드만 따로 실행하는 명령은 없다.
구현은 `src/dashboard/`(aiohttp; `pyproject.toml`의 직접 의존성이며 discord.py도 이를 요구한다)와 `src/resources/dashboard.html`(외부 자원 없는 단일 파일)이다.

| 실행 방식 | 데이터 원천 | 용도 |
|---|---|---|
| 에이전트 실행(`serve`) | 메신저 이력 + git + 이 프로세스의 메일박스·처리 중 메시지·오류·프로바이더별 정지 상태(사용량 한도·재시도 쿨다운)·이력 미러 상태 | 상시 운영. 이 프로세스가 run을 처리한다 |
| 관찰 전용(`observe`) | 메신저 이력(관찰 전용 연결) + git | 에이전트 실행 방식의 프로그램이 다른 프로세스나 다른 기기에서 실행 중일 때. LLM 키가 필요 없다. 에이전트는 실행하지 않으므로 재개(미처리 메시지의 재전달, `/api/runs/{run}/resume`)는 불가하다(`/adw resume` 사용). 관찰 전용 연결은 `/adw` slash command를 등록하지 않으므로(같은 봇 토큰의 두 게이트웨이 세션이 같은 인터랙션을 받는다) 명령은 에이전트 실행 방식의 프로세스만 응답한다 |

기본 주소는 `http://127.0.0.1:8765/`이다.
포트는 `adw-desktop --port <번호>`로 지정하며(0은 빈 포트), 지정한 포트를 사용할 수 없으면 빈 포트를 선택한다.
프로젝트를 열기 전에는 저장소 경로 입력란, 폴더 탐색, '업데이트' 버튼만 있는 열기 화면을 표시하며, 상단 막대와 메뉴를 표시하지 않는다.
'업데이트' 버튼은 업데이트 화면(8절의 '프로그램 업데이트')을 연다.
프로젝트를 열면 상단 막대에 프로젝트 이름, 메뉴, 런타임 상태, 런타임 조작 버튼을 표시한다.
화면은 실행(run 목록, 새 run 시작, 선택한 run의 상세), 조직(레지스트리의 부문, 부서, 팀과 에이전트), 모델(프로바이더별 카탈로그와 키 유무, 모델 배정 점검, 프로바이더 모델 동기화), 설정(설정 폼과 API 키·토큰), 업데이트(업데이트 이력, 새 빌드의 변경 내용, 프로그램 업데이트의 진행 상태)로 구성되며 5초마다 갱신된다.
run 상세는 조치가 필요한 문제('조치 필요'), 열린 질문과 답변 폼, 재전달할 메시지를 맨 위에 두고, 나머지 정보는 보고, 작업 항목(진행도 요약, 작업 항목 트리, 브랜치·worktree), 메시지(타임라인), 사용량(에이전트별), 기록(오류, 에스컬레이션, 검토 한도 중재, Director 메모), 지시사항(서식을 적용한 지시사항 전체), 문서(상태 문서, run의 조직) 탭으로 나눈다.

'작업 항목' 탭의 첫 항목은 진행도 요약이다(사용자 결정, 2026-12-27).
진행도 요약은 전체 퍼센트와 막대, Todo List, 현재 작업으로 구성된다.
Todo List에는 작업 지시서(`W1`, `W2`)를 한 줄에 하나씩 표시하고, 진행 중인 작업 지시서에 부서가 둘 이상이면 부서별 작업도 표시한다.
Todo List의 마지막 줄은 '최종 검증과 보고서 작성'이다.
현재 작업에는 처리하지 않은 메시지가 있는 에이전트마다 가장 오래된 메시지 하나를 활동, 작업 제목, 작업 항목, 에이전트로 표시한다.
작업 제목은 계획에 적힌 목표의 첫 줄이다.

진행도는 메시지 이력에서 계산하며 LLM을 호출하지 않는다.
승인된 항목은 100%다.
승인되지 않은 항목은 바로 아래 항목의 평균에 0.9를 곱한 값이며, 나머지 10%는 그 항목 자신의 승인이다.
전체 퍼센트는 작업 지시서를 바로 아래 항목으로 하여 같은 방법으로 계산하고, `FINAL_REPORT`가 게시되면 100%가 된다.
아직 발행하지 않은 항목은 `DISPATCH_PLAN`, `DIVISION_PLAN`, 승인된 `PLAN`, `TEAM_PLAN`에서 읽어 0%로 계산한다.
`REJECT`를 받은 항목은 브랜치가 초기화되므로 그 아래 항목의 이전 결과를 계산에서 제외한다.
따라서 후속 작업 지시서가 추가되거나 작업이 반려되면 퍼센트가 내려갈 수 있다.

조직 화면은 선택 상자에서 선택한 대상의 조직을 표시한다.
선택 항목은 프로젝트와 숨기지 않은 run이며, run이 하나도 없으면 선택 상자를 표시하지 않는다.
운영자가 선택하기 전에는 취소되지 않은 run 가운데 가장 최근에 시작한 run의 조직을 표시하고, 그런 run이 없으면 프로젝트의 조직을 표시한다.
run에서 승인된 조직 변경은 그 run의 작업용 브랜치(`adw/<run>/_base`)에 기록되고, 그 브랜치가 병합되어야 프로젝트의 조직에 반영되기 때문이다(01 문서 4절).
Discord 메신저를 사용할 때 런타임을 다시 시작하면 실행 화면에서 아직 열지 않은 run은 이력을 읽지 않은 상태라 취소 여부를 알 수 없으므로, 취소되지 않은 run으로 취급해 취소된 run의 조직이 표시될 수 있다.
실행 화면에서 그 run을 열면 이력을 읽어 취소 여부가 반영된다.
프로젝트의 조직은 프로젝트 저장소 `HEAD`의 레지스트리다.
레지스트리가 아직 없는 run(작업용 브랜치가 생성되기 전이거나 이 PC에 그 브랜치가 없는 run)을 선택하면 프로젝트의 조직을 표시한다.
런타임의 세부 상태(처리 중 메시지, 메일박스, 프로바이더 정지, 이력 미러, 최근 오류)와 자동 갱신 설정은 상단 막대의 런타임 상태를 누르면 열리는 팝업에 있고, 조직 변경 이력과 모델 점검·동기화 결과도 팝업으로 표시한다.

메시지 탭은 run의 전체 메시지를 최신순으로 페이지로 나누어 표시한다.
탭 제목의 개수는 98까지 숫자로 표시하고, 99개부터 `99+`로 표시한다(사용자 결정, 2026-12-26).
도구 모음에는 페이지 크기 선택 상자(10, 20, 50, 100개, 기본값 20개), 유형 선택 상자, 검색 입력란, 메시지의 총 개수를 이 순서로 둔다(사용자 결정, 2026-12-26).
총 개수는 유형 선택과 검색의 영향을 받지 않는다.
유형이나 검색어를 지정하면 조건에 맞는 메시지의 개수를 총 개수의 툴팁에 표시한다.
페이지 이동 버튼은 목록의 위와 아래에 있으며, 페이지가 하나이면 표시하지 않는다.
유형 선택과 검색은 현재 페이지가 아니라 run의 전체 메시지에 적용한다.
유형이나 페이지 크기를 선택한 뒤에도, 검색어를 입력하는 동안에도 5초마다 목록과 총 개수를 갱신한다.
선택한 페이지 크기는 저장하지 않으며, 화면을 새로 열면 기본값으로 돌아간다.

화면 구성의 규칙은 다음과 같다(사용자 결정, 2026-12-10과 2026-12-12).

- 메뉴: 프로젝트를 연 뒤에만 상단 막대와 메뉴를 표시하며, 런타임이 실행 중이 아니면 실행, 조직, 모델 메뉴를 표시하지 않는다.
  이 세 화면은 런타임의 데이터만 표시하기 때문이다.
  주소에 화면이 없거나 표시하지 않는 화면이면 런타임이 실행 중일 때는 실행 화면을, 아니면 설정 화면을 표시하고 주소를 그 화면으로 바꾼다.
  페이지에서 런타임을 시작하면 시작이 끝난 뒤 실행 화면으로 이동한다.
  '업데이트' 메뉴는 런타임이 실행 중이 아니어도 표시한다.
  프로젝트를 열기 전에 열기 화면의 '업데이트' 버튼으로 업데이트 화면을 열면, 상단 막대에 '프로젝트'와 '업데이트' 두 항목만 표시한다.
  '프로젝트'를 누르면 열기 화면으로 돌아간다.
- 정보량: 화면에는 현재 필요한 정보와 운영자가 선택한 정보만 표시한다.
  세부 정보는 툴팁, 팝업, 탭으로 옮기고, 상태는 색과 점멸로 표시한다.
  같은 대상을 다루는 버튼과 값은 한 묶음으로 모은다(상단 막대의 런타임 상태와 조작 버튼, run 상세의 PR·재전달·취소 버튼).
  조작 확인과 결과 표시는 브라우저의 `confirm()` 대신 페이지 안의 팝업을 사용한다.
- 계층: 화면의 상자는 3단까지만 중첩하며(조직 화면의 부문 > 부서 > 팀), 작업 항목의 들여쓰기도 3단까지다.
- 설명: 화면 본문에 설명문을 두지 않는다.
  값의 의미처럼 조작에 필요한 설명만 툴팁으로 제공하며, 툴팁이 있는 레이블은 점선 밑줄로 표시한다.
  툴팁 문구는 요소의 `data-tip` 속성에 두고, 마우스를 올리거나 키보드 초점을 두면 페이지의 툴팁 상자(`#tipbox`) 하나가 그 요소 옆에 표시한다.
  스크롤 영역 안의 요소도 툴팁이 잘리지 않도록 CSS 의사 요소 대신 이 상자를 사용한다.
  설정 항목의 툴팁 문구는 문구 파일의 `settings.fields.<설정 경로>` 아래 `help` 키에 있다.
- 화면 문구: 화면 문구는 코드에 직접 적지 않고 `src/locales/ko.json`(한국어)과 `src/locales/en.json`(영어)에 같은 키로 둔다(사용자 결정, 2026-12-24).
  문구 파일은 영역별로 중첩한 JSON 객체다.
  키는 중첩한 이름을 점으로 이은 것이다(예: `settings.language.label`).
  문구에 들어가는 값은 `{{name}}`으로 적는다(예: `"{{name}} 저장"`).
  서버(Python)는 `src/i18n.py`의 `t("키", name=값)`으로 현재 화면 언어의 문구를 조회한다.
  대시보드 페이지(`src/resources/dashboard.html`)는 서버가 `/locales/<언어>.json`으로 제공하는 같은 문구 파일을 읽고, `tr("키", { name: 값 })`으로 문구를 조회한다.
  `tx`는 같은 문구를 HTML에 삽입할 수 있게 이스케이프하여 반환한다.
  분리한 화면 문구의 범위는 대시보드 페이지의 문구, 설정 항목의 이름과 툴팁, 오류 문구, 문제 진단의 제목과 원인과 조치 버튼, 조치 결과, 메신저에 남기는 운영자용 알림, 명령 결과 알림, Discord `/adw` 명령의 설명과 응답, 창 제목이다.
  번역하지 않고 영어로 유지하는 글은 에이전트가 읽는 글(프롬프트, 상태 문서, 조직 요약, 메시지 요약), 에이전트와 외부 프로그램이 생성한 내용(run 제목, 보고서, 메시지 본문, git과 LLM 프로바이더의 오류 원문), 로그 파일과 콘솔 출력(`adw-desktop --help`의 설명 포함)이다.
  상태 문서는 Director의 입력으로도 사용되므로 화면 언어를 변경하면 에이전트의 입력이 달라지기 때문이다.
  `tests/unit/test_i18n.py`는 두 문구 파일의 키, `{{name}}` 변수, 줄 수가 같은지 검사한다.
  `tests/integration/test_locale_regressions.py`는 코드가 참조하는 키가 문구 파일에 있는지, 문구 파일에 사용하지 않는 키가 없는지, `src/`의 Python 파일과 대시보드 페이지에 한글 문자열이 없는지 검사한다.
  툴팁 작성 규칙(존댓말, 한 줄에 한 문장, 40자 이하)은 한국어 문구에 적용하며, 영어 툴팁은 한국어 툴팁과 같은 줄 수로 작성한다.
- 화면 언어: 화면 언어는 설정 화면의 '언어' 메뉴에서 선택한다(사용자 결정, 2026-12-24).
  '언어'는 설정 화면 왼쪽 메뉴의 마지막 항목이며 'API 키·토큰' 다음에 있다.
  주소는 `#/settings/language`다.
  '언어'는 프로젝트의 설정 파일(`.adw/config.yaml`)의 항목이 아니라 프로그램의 설정이다.
  그래서 '저장' 버튼을 누르지 않아도 선택한 즉시 적용된다.
  선택한 언어는 `$ADW_HOME/desktop.json`의 `language`에 저장된다.
  이 PC에서 여는 모든 프로젝트, 프로젝트를 열기 전의 열기 화면, 창 제목에 적용된다.
  언어 목록에는 각 언어를 그 언어의 이름으로 표시한다(한국어, English).
  페이지는 `POST /api/app/language`로 언어 변경을 요청하고, `GET /api/app/status`의 `language`와 `languages`에서 현재 화면 언어와 언어 목록을 읽는다.
  앱 컨트롤러(`src/desktop/controller.py`)의 `change_language`가 화면 언어를 변경하고 `desktop.json`에 저장하며, pywebview 창이 있으면 창 제목을 새 언어로 변경한다.
  운영자가 언어를 선택한 적이 없으면(처음 실행 포함) 프로그램을 시작할 때마다 컴퓨터의 로케일에서 언어를 선택한다(사용자 결정, 2026-12-24).
  로케일의 언어가 한국어나 영어가 아니거나 로케일을 읽을 수 없으면 영어를 사용한다.
  로케일은 `src/desktop/system_locale.py`의 `system_locales`가 읽는다.
  Windows에서는 Kernel32의 `GetUserDefaultLocaleName`으로 읽는다(출처: [GetUserDefaultLocaleName 문서](https://learn.microsoft.com/en-us/windows/win32/api/winnls/nf-winnls-getuserdefaultlocalename)).
  Windows가 아닌 운영 체제에서는 환경 변수 `LANGUAGE`, `LC_ALL`, `LC_MESSAGES`, `LANG`의 순서로 읽으며, 값이 있는 첫 변수를 사용한다.
  이 순서는 gettext가 읽는 순서와 같다(출처: [Python gettext 문서](https://docs.python.org/3/library/gettext.html#gettext.find)).
  값이 `C`나 `POSIX`인 로케일은 언어를 나타내지 않으므로 제외한다.
  macOS에서는 환경 변수에 로케일이 없으면 `defaults read -g AppleLocale` 명령의 출력을 사용한다.
  Finder에서 시작한 프로그램에는 로케일 환경 변수가 없기 때문이다.
  화면 언어를 변경하기 전에 이미 생성된 문구는 변경되지 않는다.
  해당하는 문구는 세 가지로, 런타임 시작 오류와 문제 목록, 메신저의 이력에 기록된 알림, Discord에 등록된 `/adw` 명령의 설명이다.
  런타임 시작 오류와 문제 목록, Discord 명령의 설명은 런타임을 다시 시작하면 새 언어로 생성된다.
  이력에 기록된 알림은 기록할 때의 언어로 남는다.
  `tests/unit/test_system_locale.py`는 운영 체제별 로케일 조회를 검사한다.
  Windows와 macOS의 조회는 대역(fake)으로 검사한다.
  `tests/browser/test_desktop_page.py`의 `test_the_language_chosen_in_the_settings_applies_at_once_and_is_kept`는 설정 화면에서 언어를 선택하면 화면 문구가 바로 변경되고, 페이지를 다시 읽거나 다른 프로젝트를 열어도 유지되는지 검사한다.
  Windows와 macOS의 실제 로케일 조회, pywebview 창의 제목 변경, 실제 Discord 서버의 명령 설명은 실행하여 확인하지 않았다.
  Linux에서는 단일 실행 파일을 로케일 `ko_KR.UTF-8`, `ja_JP.UTF-8`, `en_US.UTF-8`로 실행하여 화면 언어가 각각 `ko`, `en`, `en`으로 선택되는 것을 확인했다(2026-12-24).
- 툴팁 문구: 툴팁은 ADW와 관련 기술을 모르는 운영자가 읽는다는 기준으로 짧게 작성한다(사용자 결정, 2026-12-21).
  전문 용어는 쉬운 단어로 풀어서 적는다.
  존댓말로 작성하고, 한 줄에 한 문장만 적는다(사용자 결정, 2026-12-23).
  문장은 '-니다.'나 '-세요.'로 끝내고, 그 요소가 하는 일 한 가지만 적는다(사용자 결정, 2026-12-23).
  운영자가 할 조치나 입력에 필요한 값을 안내할 때만 다음 줄에 문장을 하나 더 적는다.
  run 상태 '예산 승인 대기'의 툴팁은 첫 줄이 "정해진 예산이 모두 소진되었습니다.", 둘째 줄이 "계속하려면 작업의 '예산 승인' 항목에서 예산을 늘려주세요."다.
  선택지는 문장 다음 줄부터 `- 이름: 설명` 형식으로 한 줄에 하나씩 적는다(상단 막대의 실행 방식 선택).
  내부 동작, 예외 조건, 다른 화면의 안내는 적지 않으며, 설명할 내용이 여러 개이면 쉼표로 이어 한 문장에 담지 않고 내용을 줄인다.
  툴팁의 문장에는 괄호를 사용하지 않는다(사용자 결정, 2026-12-23).
  입력에 필요한 값(0의 뜻, 비웠을 때 사용하는 값, 단위)과 표시할 값은 다음 줄에 문장으로 적는다.
  '카테고리'의 툴팁은 첫 줄이 "채널을 묶을 Discord 카테고리 이름입니다.", 둘째 줄이 "비우면 프로젝트의 이름이 사용됩니다."다.
  '새로고침' 버튼의 툴팁은 둘째 줄에 "3초 전에 새로고침되었습니다."를 표시한다.
  예시는 `예: 4g`처럼 이름을 붙인 줄로 적는다.
  저장 위치, 에이전트의 주소, 개수처럼 값만 표시하는 줄은 문장으로 세지 않으며, 문장과 함께 표시할 때는 문장 다음 줄에 둔다.
  설정 화면의 모든 섹션과 설정 항목, 프로바이더 표의 모든 열에 툴팁이 있으며, 섹션 제목의 툴팁에는 설정 경로를 표시하지 않는다.
  `tests/unit/test_dashboard.py`의 `test_every_setting_and_section_has_a_short_tooltip_in_plain_words`가 툴팁이 있는지, 한 줄에 한 문장인지, 문장이 두 개 이하인지, 존댓말인지, 문장에 쉼표가 없는지, 문장에 괄호가 없는지, 문장이 40자 이하인지를 검사한다.
  검사 기준은 `tests/wording.py`의 `tooltip_faults`이며, 조치 버튼의 툴팁(`tests/unit/test_diagnosis.py`)과 화면에 표시된 툴팁(`tests/browser/`)도 같은 기준으로 검사한다.
- 오류 문구: 화면에 표시하는 오류는 원인과 운영자가 할 조치를 적은 문장이다(사용자 결정, 2026-12-21).
  오류 문구도 한국어와 영어로 작성하여 문구 파일에 둔다(사용자 결정, 2026-12-24).
  설정 값의 검증 오류와 비밀값 변수 이름의 오류에는 운영자가 입력한 값을 표시하지 않고, 파일을 읽지 못한 오류에는 파일의 내용을 표시하지 않는다.
  API 키나 토큰을 다른 칸에 입력했을 때 그 값이 화면에 표시되지 않게 하기 위해서다.
  모델 이름, 브랜치 이름, 폴더 경로, run 이름처럼 조치에 필요한 이름은 표시한다.
  설정 저장의 검증 오류는 `src/explain.py`가 pydantic의 오류 종류를 문장으로 변환하며(`validation_problems`), 항목은 설정 경로가 아니라 화면의 레이블로 가리킨다(`src/dashboard/settings.py`의 `ConfigInvalid`).
  설정 파일, 비밀값 파일, 모델 카탈로그를 읽지 못하면 실패한 종류와 YAML의 줄 위치만 표시한다(`explain_read_failure`).
  런타임 시작을 막는 `SetupError`의 문구도 같은 기준으로 작성한다.
  run 내부에서 발생한 LLM 프로바이더, git, 에이전트의 오류 원문과 로그는 변환하지 않는다.
- 모양: 모든 요소의 모서리 곡률은 0이다(`border-radius: 0`).
  상태가 아닌 요소(버튼, 링크, 선택 표시, 상단 막대)의 색은 운영자가 지정한 팔레트 `#0049FF`, `#2957CC`, `#3D5799`, `#3D4966`, `#292C33`에서 선택하며, 배경색은 팔레트와 별개다.
- 테마: 운영 체제의 색 모드(`prefers-color-scheme`)를 따라 라이트 모드는 흰색 배경, 다크 모드는 검은색 배경으로 표시하며, 페이지에 전환 버튼은 없다.
  운영 체제에서 동작 줄이기(`prefers-reduced-motion`)를 설정하면 점멸과 전환 효과를 표시하지 않는다.
- 상태 색: run, 런타임, 검토 결과처럼 상태를 나타내는 색은 IEC 60073:2002의 색 의미를 따른다(출처: [IEC 60073:2002](https://webstore.iec.ch/en/publication/587), 본문은 공식 판매본이 아닌 사본으로 확인했다).
  이 규격은 색마다 의미(표 2)를 정하고 화면 표시에도 같은 의미를 일관되게 적용하도록 하지만(4.2.1.2), 화면의 sRGB 값은 정하지 않으므로 아래 값은 대비를 기준으로 선택한 값이다.

  | IEC 60073 색과 의미 | 값 | 적용 대상 |
  |---|---|---|
  | 빨강, 위험·고장 | `#D92D20`(다크 모드 글자 `#F04438`) | 배달 실패로 정지한 run, `ERROR` 메시지, run의 문제 개수, 런타임 시작을 막는 문제와 런타임 오류, 이력 미러 오류, 설정 입력 오류, 오류 안내, 실패한 조치의 이유 |
  | 노랑, 경고·이상 | `#F5B800`(글자 `#292C33`) | 사용량 한도나 재시도 대기로 멈춘 run, 처리할 메시지 없이 멈춘 run, `FEEDBACK`·`REJECT`, 검토 한도 중재의 재작업 결정, 프로바이더 정지, 설정 파일 경고, 런타임이 시작한 뒤의 경고(Claude Code 로그인) |
  | 초록, 안전·정상 | `#15803D`(상단 막대 `#16A34A`) | 진행 중인 run, 진행도 요약의 Todo List 진행 중인 항목, 진행도 요약의 현재 작업 활동 이름, 실행 중인 런타임, `APPROVE`와 승인된 작업 항목, 저장된 키, 사용 가능한 프로바이더, 완료 안내 |
  | 파랑, 필수 조치 | `#0049FF` | 답변이나 예산 승인을 기다리는 run, 진단된 문제의 조치를 기다리는 run('조치 필요') |
  | 흰색·회색·검정, 특정 의미 없음 | 회색 `#3D4966`, 칠 없음 | 완료한 run은 회색, 취소한 run과 적재하지 않은 run은 칠 없음, 진행도 요약의 Todo List 완료한 항목은 회색, 진행도 요약의 Todo List 시작 전인 항목은 칠 없음 |

  런타임이 시작하거나 중지하는 동안에는 상태 표시를 흰색으로 0.5 Hz, 점등과 소등 1:1로 점멸한다.
  이 값은 규격의 점멸 주파수 f1 범위인 0.4~0.8 Hz(4.2.3)에 있다.
  위험 동작 버튼(run 취소, run 삭제, 런타임 중지, 값 삭제)은 빨간 글자와 테두리로 표시한다.
  규격은 정지 조작기에 검정을 우선하되 빨강도 허용한다(5.2.1.2).
- 설정 화면의 메뉴: 왼쪽 메뉴는 설정 파일의 최상위 섹션마다 한 항목(일반, 메신저, 모델, 워크플로우, Git, 도구, 규칙, 로깅)과 'API 키·토큰', '언어'로 구성된다.
  '언어'는 설정 파일의 항목이 아니라 프로그램의 설정이다.
  그래서 '저장' 버튼을 누르지 않아도 선택한 즉시 적용된다.
  한 번에 한 항목의 폼만 표시하며 주소는 `#/settings/<항목>`이다(예: `#/settings/workflow`).
  항목 분류는 서버가 섹션마다 `group`과 `group_label`로 내려 준다(`form_sections`).
  다른 항목으로 이동해도 저장하지 않은 편집 내용은 유지되며, 메뉴 전환은 설정을 다시 조회하지 않는다.
- 설정 검색: 메뉴 위의 검색란에 입력하면 레이블, 설정 경로(`workflow.budget_usd`), 툴팁 문구, 비밀값의 환경 변수 이름이 일치하는 항목을 모든 메뉴에서 찾아 한 화면에 표시하고, 메뉴 항목 옆에 일치한 개수를 표시한다.
  운영자는 항목이 어느 메뉴에 있는지 모를 때 설정 파일의 키 이름으로 찾을 수 있다.
- 저장 거부: 검증에 실패하면 오류가 있는 항목의 메뉴로 이동하고, 메뉴 항목 옆에 오류 개수를 표시한다.

모델 화면은 프로바이더마다 표 하나에 모델을 표시한다(`GET /api/models`).
표의 열은 모델, 종합, 코딩, 문서 작성, 창의성, 응답 속도, 입력 $/MTok, 출력 $/MTok, 컨텍스트다.
'종합'은 `performance_score`이고 '코딩', '문서 작성', '창의성', '응답 속도'는 분야 점수 `scores`의 `coding`, `writing`, `creativity`, `speed`이며, 값이 없는 분야의 칸은 비워 둔다.
`GET /api/models` 응답의 모델 항목에서 종합 점수는 `score`, 분야 점수는 `scores`다.

모델 화면의 두 버튼은 삭제한 CLI 명령 `adw models check`와 `adw models sync`의 기능이다(`src/dashboard/routes_models.py`).

- 모델 배정 점검(`GET /api/models/check`): 실행 중인 런타임의 모델 라우터로 프로젝트 `HEAD`의 레지스트리(없으면 기본 조직)에 모델을 배정하고 성능 서열 위반을 확인한다(`src/dashboard/data.py::model_check`).
  응답은 사용 가능한 프로바이더(`available`), 배정 결과(`changes`), 위반 목록(`problems`), 배정할 수 없는 이유(`error`), 판정(`ok`)이다.
  배정 결과는 점검에만 사용하며 레지스트리에 저장하지 않는다.
  키를 저장한 직후에는 런타임을 재시작해야 그 프로바이더가 점검에 포함된다(08 문서 4절).
- 프로바이더 모델 동기화(`POST /api/models/sync`): 실행 중인 런타임의 각 프로바이더에 모델 목록을 요청하고(프로바이더마다 30초 제한), 카탈로그가 배정할 수 없는 ID를 운영자 카탈로그 파일(`models.catalog_path`, 기본 `.adw/models.yaml`)에 추가한다(`src/llm/catalog.py::add_discovered_models`).
  패키지 카탈로그와 운영자 카탈로그 파일에 모두 없는 ID는 `performance_score: null`로 추가한다.
  패키지 카탈로그에 있는 ID는 패키지 카탈로그에 등록된 프로바이더가 런타임에 없을 때만 추가하며, ID와 목록을 보낸 프로바이더의 이름만 적는다.
  이 항목의 가격과 점수에는 패키지 카탈로그의 값이 사용된다(04 문서 3절).
  Codex 로그인 프로바이더가 프로바이더 `openai`로 등록된 모델을 사용하는 경우가 그 예다.
  운영자 카탈로그 파일에 이미 있는 ID는 다시 기록하지 않는다.
  응답은 기록한 파일(`path`), 추가한 모델(`added`), 목록을 받지 못한 프로바이더와 이유(`errors`), 재시작 필요 여부(`restart_required`)이다.
  추가할 모델이 없으면 파일을 기록하지 않는다.
  목록을 기다리는 동안 런타임이 정지되었거나 다른 런타임으로 교체되었으면 파일을 기록하지 않고 409로 응답한다.
  파일을 다시 기록하면 손으로 적은 주석은 남지 않으므로 페이지가 실행 전에 확인을 받는다.
  추가한 모델은 런타임을 재시작한 뒤 카탈로그에 나타난다.
  `performance_score: null`로 추가한 모델은 미평가로 나타나며, 운영자가 점수와 가격을 입력해야 배정 대상이 된다(04 문서 3절).
  모델 목록은 Anthropic과 OpenAI 호환 프로바이더의 models 목록 API, Codex 프로바이더의 `codex app-server`(`model/list`), Antigravity 프로바이더의 `agy models` 명령으로 조회하며 LLM 추론은 호출하지 않는다.
  Gemini 프로바이더는 목록 조회를 구현하지 않아 빈 목록을 반환하고 Claude Code 프로바이더는 목록을 제공할 수 없다는 오류로 `errors`에 보고된다(`src/llm/base.py`의 `list_models`).

동작 원리: 대시보드는 run 목록의 짧은 캐시, 개요 행 캐시(메시지 수·마지막 메시지 ID가 같으면 재계산하지 않음), 숨긴 run의 목록 파일(`$ADW_HOME/hidden-runs/`) 외에 자체 상태를 두지 않는다.
작업 항목 상태는 이력을 한 번 순회하여 계산하므로(`RunView.latest_states`) 5,000개 메시지의 run 5개에서 개요 응답이 약 1.8초에서 0.16초로 줄었다(성능 감사 2026-09-30).
run 목록(`list_runs`, Discord에서는 runs 포럼의 아카이브 스레드까지 읽는 REST 호출)은 30초 동안 캐시하고 '새로고침' 버튼(`POST /api/runs/refresh`, JSON 본문 필요)으로 강제 갱신하되 5초에 한 번을 넘지 않는다.
run 목록은 GET 요청으로 강제 갱신할 수 없고, 존재하지 않는 run ID는 길드 전체 스캔(`load_run`) 전에 404로 거부한다.
다만 이 프로세스가 아직 적재하지 않은 실제 run의 상세 조회(`GET /api/runs/<run>`)는 그 run의 이력을 처음 한 번 내려받으므로, 브라우저가 다른 사이트에서 보낸 요청임을 표시한 `/api/` 요청(`Sec-Fetch-Site: cross-site`·`same-site`. `no-cors` GET에는 `Origin` 헤더가 없어 이 값으로만 구분할 수 있다)은 403으로 거부한다.
대시보드 페이지 자신의 요청은 `same-origin`이고, curl처럼 이 헤더가 없는 클라이언트는 그대로 동작한다(출처: https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Sec-Fetch-Site ).
모든 화면은 요청 시점에 메신저 이력(`RunView`)·레지스트리·카탈로그에서 도출하고, 조치는 `Runtime.start_run/answer/cancel`을 호출해 메신저에 게시한다.
따라서 Discord의 `/adw` 명령과 결과가 같고, 이력에도 같은 형태로 남는다(요청자는 `dashboard`로 기록된다).
Discord에서는 이 프로세스가 열지 않은 run의 상태를 알 수 없으므로 run 목록에 "미로드"로 표시되고, 상세를 열면 그때 이력을 내려받는다.

Markdown 입력: '새 run'의 지시사항과 답변 폼의 답변은 Markdown으로 작성한다(사용자 결정, 2026-12-21).
- 입력란(`dashboard.html`의 `mdInput`)에는 '작성' 탭과 '미리보기' 탭이 있다.
  '미리보기' 탭은 입력한 글을 `POST /api/markdown`으로 보내고, 응답의 HTML을 입력란 자리에 표시한다.
- 입력란의 높이는 3줄에서 시작하여 줄 수에 맞춰 조절된다(`fit`).
  창 높이의 55%에 도달하면 더 커지지 않고 입력란 안에서 스크롤하므로 팝업의 버튼이 화면 밖으로 밀려나지 않는다.
- 목록 줄이나 인용 줄에서 Enter를 누르면 다음 줄에 같은 기호를 입력하고, 번호 목록에는 다음 번호를 입력한다.
  내용이 없는 항목에서 Enter를 누르면 기호를 지워 목록을 끝낸다.
  목록 항목에서, 또는 여러 줄을 선택한 상태에서 Tab은 4칸 들여 쓰고 Shift+Tab은 4칸 내어 쓰며, 그 밖의 자리에서 Tab은 다음 입력란으로 이동한다.
  입력기(IME)가 글자를 조합하는 중에 누른 Enter는 처리하지 않는다(`mdKey`).
- 렌더링은 서버의 `src/markdown.py`가 `markdown-it-py`의 `js-default` 프리셋으로 수행한다.
  이 프리셋은 HTML 태그를 해석하지 않고 글자로 출력하며, 사용자가 제출한 글을 처리하는 웹 애플리케이션에 권장되는 프리셋이다(출처: [markdown-it-py 문서의 Security](https://markdown-it-py.readthedocs.io/en/latest/security.html), 2026-12-21 확인).
  줄바꿈은 줄바꿈으로 표시하고(`breaks`), 체크 목록을 표시하며(`tasklists`), 이미지는 표시하지 않고, 링크는 `http`와 `https` 주소만 링크로 만든다.
  페이지는 서버가 렌더링한 HTML만 삽입하고, Markdown을 해석하는 코드가 없다.
- run 목록과 run 상세의 제목은 지시사항에서 글자가 있는 첫 줄을 Markdown 기호 없이 표시한다(`src/markdown.py`의 `title_of`, 응답의 `title`, 최대 500자).
  `# **로그인** 기능 추가`로 시작하는 지시사항의 제목은 `로그인 기능 추가`다.
  run 상세의 '지시사항' 탭은 `GET /api/runs/{run}`의 `instruction_html`을 표시한다.
- 에이전트와 메신저에는 작성한 원문이 그대로 전달된다(`DIRECTIVE`의 `payload.instruction`, `ANSWER`의 `payload.text`).
  상태 문서의 `- Directive:` 줄에는 원문 대신 위의 제목을 기록한다(`src/orchestration/status.py`).
  여러 줄의 Markdown을 그대로 기록하면 지시사항의 제목과 목록이 상태 문서의 절과 섞이기 때문이다.

문제 진단과 조치: 원인이 ADW 밖에 있는 문제(Claude Code의 버전과 로그인, Discord 설정, 커밋이 없는 저장소)는 원인을 진단하여 표시하고, 프로그램이 대신 실행할 수 있는 조치는 운영자가 선택하는 버튼으로 제공한다(사용자 결정, 2026-12-21).
문제 코드, 판별 근거, 문제별 조치 목록은 06 문서 6절에 있다.
- 표시 위치: 런타임 시작을 막는 문제와 시작한 뒤의 경고는 모든 화면 위의 문제 줄에, run의 배달 실패는 run 상세 맨 위의 '조치 필요'에, run을 시작할 수 없는 문제는 '새 run' 팝업에 표시한다.
  항목마다 문제의 제목, 원인 문장, 조치 버튼을 표시하고, 오류 원문은 '오류 원문' 툴팁으로 제공한다(600자까지).
  조치 버튼의 툴팁에는 그 조치가 실행하는 일을 적는다.
- 시작 전 점검(`src/preflight.py`의 `start_errors`): 에이전트 실행 방식으로 시작할 때 시작 경로의 검사 함수(`require_git`, `require_cli_paths`, `require_management_provider`, `build_router`, `require_sandbox`, `require_guild`, `require_token`)를 모두 호출하여 문제를 한 번에 수집한다.
  시작 경로는 첫 문제에서 중단하므로, 수집하지 않으면 운영자는 문제 하나를 해결하고 다시 시작할 때마다 다음 문제를 만난다.
  점검과 시작이 같은 함수를 호출하므로 점검 결과와 시작이 거부하는 조건은 서로 다르지 않다.
  문제가 있으면 런타임을 시작하지 않고 문제마다 빨강 줄 하나를 표시하며, 줄의 마지막 버튼은 '다시 시작'이다.
  점검을 통과한 뒤 시작하는 도중에 발생한 오류(Discord의 봇 토큰 거부, Message Content Intent 꺼짐, 서버 접근 불가)도 같은 줄로 표시한다.
- 로그인 점검(`login_warning`): 에이전트 실행 방식의 런타임이 시작한 뒤 `claude_code` 프로바이더의 CLI로 `claude auth status`를 실행하고, 종료 코드가 1이고 출력의 `authMethod`가 `none`이면 노랑 줄로 경고한다(출처: [Claude Code CLI 참조](https://code.claude.com/docs/en/cli-reference), 2026-12-22 확인).
  런타임은 로그인 없이도 시작되고 run의 첫 모델 호출에서 실패하므로, run을 시작하기 전에 알리기 위한 점검이다.
  그 밖의 응답(이 명령이 없는 CLI, 제한 시간 20초 초과, 다른 종료 코드)은 판정하지 않으며, 모델을 호출하지 않으므로 API 비용이 발생하지 않는다.
  경고 줄의 '다시 확인'은 이 점검을 다시 실행한다.
- run의 배달 실패: `GET /api/runs/{run}`의 `problems`는 진단된 배달 실패를 문제 코드와 원인 문장이 같은 것끼리 한 항목으로 묶고, 항목마다 해당하는 메시지 목록(`messages`)을 둔다.
  같은 원인으로 여러 에이전트의 메시지가 멈추어도 운영자는 조치를 한 번만 선택한다.
  진단되지 않은 배달 실패는 `dead_letter_rows`로 내려 주며 '재전달할 메시지' 목록에 표시한다.
  남은 배달 실패가 모두 진단된 run은 run 목록과 상세에 '조치 필요'(파랑)로 표시한다(응답의 `action_needed`).
  이 값은 표시에만 사용하며 run의 상태 값(`blocked`, `in_progress`)은 변경하지 않는다.
- 조치 실행(`POST /api/app/fix`, `src/desktop/remedies.py`): 페이지는 조치의 ID와, run의 문제이면 run과 문제 코드만 보낸다.
  실행할 명령, 주소, 경로는 서버의 고정 표와 설정에서 정하며 요청에서 받지 않는다.
  요청의 run은 주소에 run을 적는 라우트와 같은 검사(`RunList.require`)를 거쳐, 형식이 잘못된 ID는 400으로, run 목록에 없는 ID는 404로 거부한다.
  조치는 전달받은 run의 이력을 메신저에서 가져오므로, 검사하지 않으면 목록에 없는 ID마다 Discord 서버의 채널 목록과 프로젝트 카테고리의 보관된 스레드를 모두 조회한다(`DiscordMessenger.load_run`).
  ADW 밖의 대상을 변경하는 조치(Claude Code 설치, Discord 애플리케이션, 저장소)는 페이지의 확인 팝업에서 운영자가 확인한 뒤에 실행하고, 조치는 한 번에 하나만 실행한다.
  설정 화면을 여는 조치는 서버를 호출하지 않고 `#/settings/<항목>`으로 이동한다.

  | 조치 | 동작 | 성공한 뒤 |
  |---|---|---|
  | Claude Code 업데이트 | 프로바이더가 사용하는 `claude` 프로그램으로 `claude update`를 실행한다(제한 시간 10분). 업데이트한 버전이 오류가 요구한 버전보다 낮으면 실패로 보고한다 | 그 run에서 버전 문제로 멈춘 메시지를 다시 전달한다 |
  | 권한 켜기 | 저장된 봇 토큰으로 Discord의 `GET`·`PATCH /applications/@me`를 호출하여 `flags`에 `GATEWAY_MESSAGE_CONTENT_LIMITED`(`1 << 19`)를 추가한다(출처: [Discord Application Resource](https://docs.discord.com/developers/resources/application), 2026-12-21 확인) | 런타임을 다시 시작한다 |
  | 첫 커밋 만들기 | 빈 트리로 커밋 하나를 만들어 `HEAD`가 가리키게 한다(`GitService.create_first_commit`). 작업 폴더의 파일과 스테이징한 내용은 변경하지 않는다 | '새 run' 팝업이 기준 브랜치 목록을 다시 조회한다 |
  | 다시 시도 | 그 run에서 같은 문제 코드로 멈춘 메시지를 다시 전달한다(`Runtime.redeliver`) | 없다 |
  | 다시 시작 | 런타임을 다시 시작한다 | 없다 |
  | 다시 확인 | 로그인 점검을 다시 실행한다 | 없다 |
  | 설치 안내 열기, Discord 개발자 포털 열기, Git 설치 페이지 열기 | 운영자의 기본 브라우저에서 코드에 고정된 주소를 연다 | 없다 |

  'Claude Code 업데이트'는 ADW가 `claude-agent-sdk` 패키지에 포함된 CLI 사본을 사용하는 소스 설치에서는 실행하지 않고, 패키지를 업데이트하라고 안내한다.
  `claude update`는 PC에 설치된 프로그램만 업데이트하기 때문이다(실행 파일 빌드는 사본을 포함하지 않으므로 PC의 프로그램을 사용한다, 8절).
  run에 속한 조치('다시 시도', run 상세의 'Claude Code 업데이트')는 에이전트 실행 방식의 런타임에서만 실행하며, '첫 커밋 만들기'는 관찰 전용 방식에서도 실행한다.
- 조치의 결과: 성공하면 결과 문장을 5초 동안 알림으로 표시한다.
  실패하면 실패한 이유와 운영자가 대신 할 수 있는 조치를 적은 문장을 빨강 알림으로 표시하며, 이 알림은 화면이 갱신되어도 운영자가 닫을 때까지 남는다.
  조치가 실행되는 동안에는 모든 조치 버튼을 비활성화하고 실행 중인 버튼에 진행 문구('업데이트하는 중')를 표시한다.
- '새 run' 팝업의 기준 브랜치: `GET /api/new-run`이 로컬 브랜치 목록(`adw/`로 시작하는 브랜치 제외)과 기본값(체크아웃된 브랜치)을 내려 주고, 팝업은 이를 선택 목록으로 표시한다.
  없는 브랜치 이름을 입력하여 run 시작이 실패하는 경우를 없애기 위한 구성이다.
  원격 추적 브랜치, 태그, 커밋 SHA를 기준으로 하는 run은 Discord의 `/adw run base:<값>`으로 시작한다.
  저장소에 커밋이 없으면 팝업 위쪽에 `repo_without_commit` 문제와 '첫 커밋 만들기' 버튼을 표시하고 'run 시작' 버튼을 비활성화한다.
- 검증: `tests/unit/test_preflight.py`, `tests/unit/test_remedies.py`, `tests/unit/test_dashboard.py`, `tests/browser/test_problem_page.py`.
  조치는 프로그램 실행, 브라우저 열기, Discord 요청을 모의 객체로 대체하여 테스트했다.
  실제 환경에서 확인하지 않은 항목은 Windows에서의 `claude update` 실행 결과, API 키 인증을 사용하는 PC에서의 `claude auth status` 종료 코드, 실제 봇의 `PATCH /applications/@me` 응답이다.

run 목록 관리: run 목록에서 run을 숨기고, 숨긴 run을 다시 표시하고, run을 삭제한다(사용자 결정, 2026-12-25).
- 선택 방식: 목록 위의 '선택' 버튼을 누르면 run마다 체크박스를 표시한다.
  목록 위에는 '숨기기' 버튼('숨김' 탭에서는 '숨기기 해제' 버튼), '삭제' 버튼, '완료' 버튼, 선택한 개수, '전체 선택' 버튼을 표시한다.
  선택 방식에서는 run을 눌러도 run 상세를 열지 않고 그 run을 선택한다.
  작업을 실행하거나 '완료'를 누르면 선택 방식을 종료한다.
- 탭: 숨긴 run이 하나 이상 있을 때만 목록 위에 '목록' 탭과 '숨김' 탭을 표시한다.
  탭마다 run 개수를 표시한다.
  목록 위의 run 개수와 비용은 표시 중인 탭의 run으로 집계한다.
- 숨기기: 숨김 상태는 run의 메시지 이력이 아니라 이 PC의 파일 `$ADW_HOME/hidden-runs/<프로젝트 폴더 이름>.json`에 run ID의 JSON 배열로 저장한다(`src/dashboard/hidden_runs.py`의 `HiddenRuns`).
  숨겨도 run의 메시지, 브랜치, 에이전트의 진행은 변경되지 않는다.
  숨김 상태는 다른 PC의 대시보드와 Discord에는 반영되지 않는다.
  메시지 이력에 저장하지 않는 이유는 Discord에서 이 프로세스가 열지 않은 run의 이력을 읽지 않으므로, 이력에 저장하면 목록을 표시할 때마다 모든 run의 이력을 내려받아야 하기 때문이다.
  숨기기와 숨기기 해제는 에이전트 실행 방식과 관찰 전용 방식 모두에서 실행할 수 있고, 되돌릴 수 있으므로 확인 팝업 없이 실행한다.
  숨긴 run의 상세에는 '숨김' 표시가 나타난다.
- 삭제 조건: 삭제는 에이전트 실행 방식의 프로그램에서만 실행하며, 관찰 전용 방식의 페이지는 '삭제' 버튼을 표시하지 않는다.
  삭제할 수 있는 run은 완료된 run(`FINAL_REPORT`가 있음), 취소된 run(`CANCEL`이 있음), `DIRECTIVE`가 없는 run이다.
  진행 중인 run은 먼저 취소해야 삭제할 수 있다.
  run의 메시지가 메일박스에서 대기 중이거나 처리 중이면 삭제를 거부한다.
  거부할 때는 409와 함께 원인과 운영자가 할 조치를 적은 문장으로 응답한다(`src/errors.py`의 `RunDeletionRefused`).
- 삭제 대상: 삭제하는 것은 run의 메시지 이력, 로컬 브랜치 `adw/<run>/...` 전부(병합되지 않은 브랜치 포함), worktree, 트레이스 디렉터리 `<trace_dir>/<run>/`이다.
  원격 저장소의 브랜치와 PR은 삭제하지 않는다.
  삭제한 run은 복구할 수 없으므로 페이지가 확인 팝업에서 운영자의 확인을 받은 뒤에 요청한다.
- 삭제 순서: 구현 위치는 `Runtime.delete_run`과 `src/orchestration/removal.py`의 `RunRemoval`이다.
  순서는 조건 검사, 메신저의 사전 검사(`Messenger.check_deletable`), worktree 제거와 브랜치 삭제(`Delivery.delete_branches`), 트레이스 디렉터리 삭제(`TraceWriter.delete_run`), 메시지 이력 삭제(`Messenger.delete_run`), 프로세스의 메모리와 run 목록과 숨김 목록에서 run 제거의 여섯 단계다.
  조건 검사를 통과한 뒤부터는 그 run의 메시지를 메일박스에 추가하지 않고 폐기한다.
  그 이유는 삭제한 뒤에 실행되는 재시도 타이머가 삭제된 run의 핸들러를 실행하여 모델을 호출하는 것을 막기 위해서다.
  메시지 이력을 마지막에 삭제하는 이유는 run 목록을 메시지 이력에서 읽으므로, 삭제가 도중에 실패해도 run이 목록에 남아 다시 삭제할 수 있기 때문이다.
  `git branch -D`와 worktree 제거는 실패를 호출자에게 전달하지 않으므로, 삭제한 뒤 남은 브랜치를 조회하여 남은 브랜치가 있으면 삭제를 중단하고 브랜치 이름을 오류 문구에 표시한다.
- 전송 계층: `file` 전송은 이력 파일 `<ledger_dir>/<run>.jsonl`을 삭제하며, 다른 프로세스가 이력 디렉터리를 서비스 중이면 삭제를 거부한다.
  Discord 전송은 run의 스레드를 모두 삭제하며, 삭제한 스레드는 Discord에서 복구할 수 없다.
  스레드 삭제에는 `Manage Threads` 권한이 필요하다(출처: [Discord Channel Resource](https://docs.discord.com/developers/resources/channel), 2026-12-24 확인).
  사전 검사에서 봇의 권한을 확인하고(`undeletable_channels`), 권한이 없는 채널이 있으면 아무것도 삭제하지 않고 그 채널의 이름을 오류 문구에 표시한다.
  부서 채널과 조직 채널의 스레드를 먼저 삭제하고, run을 목록에 나타내는 `adw-runs` 포럼의 게시글을 마지막에 삭제한다.
- 이력 미러: 삭제한 run의 이력 파일은 다음 동기화에서 미러 브랜치의 최신 커밋에서 제거되고, 이전 커밋에는 남는다.
  삭제한 브랜치의 push 기록(`refs/adw-mirror/<remote>/...`)은 삭제한다(`LedgerMirror.forget_branches`).
  원격 저장소의 run 브랜치는 삭제하지 않는다.
- API와 페이지: 경로는 `POST /api/runs/{run}/hide`, `unhide`, `delete`다.
  페이지는 선택한 run마다 요청을 하나씩 순서대로 보내고, 실행 중인 버튼에 진행 개수('삭제하는 중 1/3')를 표시한다.
  일부 run의 요청이 실패해도 나머지 run을 계속 처리하고, 모두 끝나면 처리한 개수, 처리하지 못한 개수, 실패한 이유를 알림으로 표시한다.
  `GET /api/overview`는 run마다 `hidden`을 내려 주며, `totals`는 숨기지 않은 run을, `hidden_totals`는 숨긴 run을 집계한다.
  `GET /api/runs/{run}`의 응답에도 `hidden`이 있다.
- 검증: 테스트 파일은 `tests/unit/test_hidden_runs.py`, `tests/unit/test_dashboard.py`, `tests/unit/test_file_messenger.py`, `tests/unit/test_messaging_consistency.py`, `tests/unit/test_trace.py`, `tests/integration/test_run_removal.py`, `tests/browser/test_run_list_page.py`다.
  Discord의 스레드 삭제는 모의 객체로 대체하여 테스트했다.
  실제 환경에서 확인하지 않은 항목은 실제 Discord 서버에서의 스레드 삭제와, Windows에서 worktree 디렉터리나 이력 파일을 다른 프로그램이 사용 중일 때의 삭제다.

보안: 인증이 없으므로 루프백 주소 `127.0.0.1`에서만 제공하며, 바인드 주소를 바꾸는 설정과 옵션은 없다(`src/config.py`의 `DASHBOARD_HOST`).
`Host` 헤더가 루프백 이름(`localhost`, `127.0.0.1`, `::1`)이 아닌 요청(DNS rebinding)은 421로 거부하고, 조치 요청은 JSON 본문을 요구해 다른 사이트의 폼 전송(CSRF)을 막는다(`src/dashboard/guard.py`).
응답에는 API 키·토큰이 포함되지 않는다(환경 변수 이름과 유무만 표시).
네트워크에 노출하는 기능(`adw dashboard --host`, 설정의 `dashboard.host`·`allowed_hosts`·`token_env`, `X-ADW-Token` 헤더)은 CLI와 함께 삭제했다(2026-12-09).
기존 설정 파일에 남은 `dashboard` 섹션은 알 수 없는 키로 경고한 뒤 무시한다(08 문서 2절).
다른 기기에서 접속해야 하면 그 기기의 루프백 주소로 연결을 전달하는 방법(예: SSH 포트 포워딩)을 사용한다.
이 방법에서는 `Host` 헤더가 루프백 이름이 되어 검사를 통과할 것으로 추정하며, 실제 연결로 검증하지는 않았다.

API 경로(라우트 표는 `src/dashboard/server.py`, 핸들러는 `src/dashboard/routes_*.py`).
런타임이 없을 때(프로그램에서 런타임을 시작하기 전) run·조직·모델 경로는 409를 돌려준다.

| 경로 | 메서드 | 데이터 원천 | 런타임 없을 때 |
|---|---|---|---|
| `/api/overview`, `/api/runs/{run}`, `/api/models` | GET | 메신저 이력 + git(+ 라이브 프로세스의 상태) | 409 |
| `/api/runs/{run}/messages` | GET | 메신저 이력. run의 메시지 한 페이지를 최신순으로 반환한다. 요청 인자는 `page`(1부터, 기본값 1), `size`(기본값 20, 100을 초과하면 100), `type`(메시지 유형), `search`(검색어)다. 검색어는 대소문자를 구분하지 않고 요약의 앞 500자, 발신자, 수신자, 작업 항목에서 찾는다. 응답의 `total`은 run의 전체 메시지 수이고 `matched`는 `type`과 `search`에 맞는 메시지 수다. `page`가 마지막 페이지보다 크면 마지막 페이지를 반환한다. `page`나 `size`가 1 이상의 정수가 아니면 400으로 응답한다. | 409 |
| `/api/org` | GET | git의 레지스트리(+ 라이브 프로세스의 상태). `GET /api/org?run=<run>`은 그 run의 조직을 반환하며, `run`을 지정하지 않거나 레지스트리가 없는 run이면 `ref`(기본값 `HEAD`)의 조직을 반환한다. `run`의 형식이 잘못되면 400, 목록에 없는 run이면 404로 응답한다. | 409 |
| `/api/new-run` | GET | git(로컬 브랜치 목록, 체크아웃된 브랜치, 커밋 유무). '새 run' 팝업의 선택 항목이다 | 409 |
| `/api/models/check` | GET | 이 프로세스의 모델 라우터 + `HEAD`의 레지스트리 | 409 |
| `/api/models/sync` | POST | 이 프로세스의 프로바이더, 운영자 카탈로그 파일에 기록 | 409 |
| `/api/markdown` | POST | 요청 본문의 `text`(Markdown). 응답은 `html`이며 저장하는 것은 없다 | 동작 |
| `/api/runs`(시작), `/api/runs/{run}/answer`·`cancel`, `/api/runs/refresh` | POST | 메신저에 게시 | 409 |
| `/api/runs/{run}/resume`·`redeliver` | POST | 이 프로세스의 런타임. 관찰 전용 방식에서는 409 | 409 |
| `/api/runs/{run}/hide`·`unhide` | POST | 이 PC의 숨김 목록 파일(`$ADW_HOME/hidden-runs/`)에 기록하며, 메신저에는 게시하지 않는다. | 409 |
| `/api/runs/{run}/delete` | POST | 이 프로세스의 런타임이 run의 메시지 이력, 로컬 브랜치, worktree, 트레이스를 삭제한다. 관찰 전용 방식과 삭제할 수 없는 run에는 409로 응답한다. | 409 |
| `/api/settings`, `/api/secrets` | GET | `.adw/config.yaml`, `$ADW_HOME/secrets.yaml`(값은 힌트만) | 동작 |
| `/api/settings`, `/api/secrets` | POST | 위 파일에 기록 | 동작 |
| `/api/app/status`, `/api/app/browse` | GET | 데스크톱 컨트롤러 | 동작 |
| `/api/app/project`, `/api/app/runtime/start`·`stop`·`restart`, `/api/app/pick-folder` | POST | 데스크톱 컨트롤러 | 동작 |
| `/api/app/fix` | POST | 데스크톱 컨트롤러의 조치 실행. 본문은 조치의 `id`와 선택 항목 `run`, `code`다. `run`은 run 목록에 있는 ID만 받는다(형식이 잘못되면 400, 목록에 없으면 404). 조치가 실패하면 400과 이유 문장을 돌려준다 | 동작(런타임이 필요한 조치는 400) |
| `/api/app/history` | GET | 실행 파일에 포함된 업데이트 이력이며, 소스에서 실행한 프로그램은 저장소의 git 이력이다. 새 빌드가 있으면 그 빌드의 변경 내용도 함께 응답한다. | 동작 |
| `/api/app/update/check`·`start`·`cancel`·`switch`·`auto` | POST | 데스크톱 프로그램의 업데이터다. 요청별 동작은 8절의 '프로그램 업데이트'에 있다. | 동작 |
| `/api/app/update/ready` | POST | 데스크톱 프로그램의 업데이터다. 업데이트로 시작된 새 프로세스가 보내는 준비 신호이며 페이지는 사용하지 않는다. | 동작 |

`GET /api/runs/{run}`의 `message_count`는 run의 전체 메시지 수이고, `messages`는 최신 메시지의 목록이다.
`messages`에 담는 메시지 수는 요청 인자 `message_limit`으로 0부터 200까지 지정하며, 지정하지 않으면 200개다.
이전 버전의 API를 사용하는 프로그램이 같은 응답을 받도록 `messages`의 기본 개수와 형식을 유지한다.
대시보드 페이지는 메시지를 `/api/runs/{run}/messages`로 조회하므로 `message_limit=0`으로 요청하여 5초마다 받는 응답의 크기를 줄인다.

`GET /api/runs/{run}`의 `progress`는 진행도 요약이다.
`percent`는 전체 퍼센트다.
`todo`는 Todo List이며 항목마다 `id`, `title`, `depth`(작업 지시서는 1, 부서별 작업은 2), `state`, `percent`가 있다.
`report`는 최종 검증과 보고서 작성의 상태다.
`todo`의 `state`와 `report`의 값은 `done`(완료), `active`(진행 중), `planned`(시작 전) 가운데 하나다.
`current`는 현재 작업이며 항목마다 `agent`, `activity`, `work_item`, `title`, `since`(메시지의 게시 시각)가 있다.

모든 POST는 `Content-Type: application/json`과 JSON 객체 본문을 요구한다(그 외는 415·400).
`Host` 헤더 검사(421)와 `Sec-Fetch-Site` 검사(403)는 모든 경로에 적용된다.

## 8. 데스크톱 프로그램(단일 실행 파일)

2026-09-27 사용자 요청: "GUI 프로그램 형태로 실행 가능하게 빌드, 한 파일만 실행하면 모든 구동 절차가 진행되고 추가 설치가 없을 것", "모든 설정값(API KEY 포함)을 프로그램 대시보드에서 관리할 것".

### 구성

| 구성 요소 | 파일 | 역할 |
|---|---|---|
| 진입점 | `src/desktop/app.py`(`adw-desktop`, `python -m src.desktop`, 실행 파일) | 루프백 주소에 대시보드 서버를 띄우고 pywebview 창(`desktop` extra, 출처: [pywebview 설치 문서](https://pywebview.flowrl.com/guide/installation.html))을 연다. 창을 열 수 없으면(extra 미설치, Linux에 GTK/Qt 바인딩 없음, `--browser`) 시스템 브라우저를 연다. asyncio 루프(HTTP 서버, Discord 클라이언트, 에이전트)는 백그라운드 스레드에서 돌고 GUI는 메인 스레드를 쓴다. 창을 닫으면 런타임과 서버를 정지한다 |
| 앱 컨트롤러 | `src/desktop/controller.py` | 프로젝트 선택(`git` 저장소 루트 검증, `.adw/config.yaml`·레지스트리가 없으면 `src/project.py::init_project`로 생성), 런타임 시작·중지·재시작(프로세스 안에서 `build_runtime`), 폴더 탐색, 상태 보고. 시작 전 점검과 로그인 점검에서 찾은 문제를 상태의 `runtime.problems`로 보고하고(시작을 막는 문제는 `blocking: true`), 운영자가 선택한 조치를 `Remedies`에 전달한다(`fix`). 마지막 프로젝트와 실행 방식은 `$ADW_HOME/desktop.json`에 남겨 다음 실행 때 자동으로 시작한다. 운영자가 선택한 화면 언어도 같은 파일에 저장하고(`change_language`), 선택한 언어가 없으면 컴퓨터의 로케일에서 선택한다(`src/desktop/system_locale.py`) |
| 문제 점검과 조치 | `src/preflight.py`, `src/desktop/remedies.py`, `dashboard/routes_app.py`의 `/api/app/fix` | 런타임 시작을 막는 문제의 수집, Claude Code 로그인 점검, 운영자가 선택한 조치의 실행(`claude update`, Discord 봇의 Message Content Intent 켜기, 첫 커밋, 재전달, 안내 페이지 열기). 동작과 미검증 항목은 7절의 '문제 진단과 조치'에 있다 |
| 열기 화면·상단 막대·설정 화면 | `src/resources/dashboard.html`, `dashboard/routes_app.py`의 `/api/app/*`, `dashboard/routes_settings.py`의 `/api/settings`, `/api/secrets` | 프로젝트를 열기 전의 열기 화면(프로젝트 폴더), 상단 막대(프로젝트 이름, 실행 방식, 시작/중지/재시작, 런타임 상태와 오류)와 설정 화면(설정 폼, API 키·토큰, 언어 선택). 런타임이 없는 동안 run·조직·모델 API는 409를 돌려주고 페이지는 이 세 화면을 메뉴에서 숨긴다 |
| 빌드 | `src/desktop/build.py`(`python -m src.desktop.build`), 진입 스크립트 `src/desktop/__main__.py` | PyInstaller one-file 빌드(출처: [PyInstaller 사용 설명서](https://pyinstaller.org/en/stable/usage.html)). ADW 전체 모듈(`--collect-submodules src`: LLM 프로바이더 어댑터는 `build_providers`에서 지연 임포트되므로 정적 분석으로는 수집되지 않는다)과 패키지 데이터(`--collect-data src`: `resources/*.yaml`, `dashboard.html`, `agents/prompts/*.md`, `locales/*.json`), pywebview가 설치되어 있으면 그 라이브러리(`--collect-all webview`)를 담는다. Windows·macOS에서 `pywebview`가 있으면 Release 빌드만 콘솔 창 없이(`--windowed`) 빌드한다. 선택 프로바이더 SDK(`claude-agent-sdk`, `google-genai`, 표는 `src/llm/optional.py`)는 빌드 환경에 설치된 것만 모듈 단위로 명시 수집(`--collect-submodules`)하며, 빠진 것은 빌드 로그에 안내로 남기고 `--require <module>`이면 빌드를 실패시킨다. 실행 파일의 `/api/app/status`는 `optional_sdks`로 자신이 임포트할 수 있는 SDK를 보고한다. `claude-agent-sdk`에 묶인 약 230 MB의 `claude` CLI 사본(`_bundled/`)은 담지 않고 기기에 설치된 `claude` CLI를 쓴다. `--collect-submodules src`가 `build.py`도 수집하므로 PyInstaller 자체는 `--exclude-module PyInstaller`로 제외한다 |
| 디버거 | `src/desktop/debugger.py` | `--debug-port`로 지정한 포트에서 디버거 클라이언트(VS Code 등)의 연결을 받는다(`debugpy` 사용, `debug` extra 필요). 디버그 어댑터를 프로그램과 같은 프로세스에서 실행하는데, `debugpy`의 기본 방식은 `sys.executable`로 별도의 Python 프로세스를 실행하지만 실행 파일에서는 `sys.executable`이 `adw-desktop` 자신이기 때문이다. Release 빌드는 이 모듈과 `debugpy`를 제외한다. |
| 하위 프로세스의 콘솔 창 | `src/desktop/console.py`의 `hide_child_consoles`(`app.py`의 `main`이 시작할 때 호출) | Windows에서 콘솔이 없는 프로그램이 콘솔 프로그램을 실행하면 그 프로그램의 콘솔 창이 새로 생기고 프로그램이 끝나면 닫힌다(출처: [subprocess, Hiding the window of a child process on Windows](https://docs.python.org/3/library/subprocess.html#subprocess-hide-window)). `--windowed`로 빌드한 실행 파일은 콘솔이 없어 `git`, `claude` CLI, `docker`, Worker의 명령을 실행할 때마다 창이 표시되므로, 시작할 때 `subprocess.Popen`의 `creationflags` 기본값에 `CREATE_NO_WINDOW`를 추가한다. 실행 지점마다 플래그를 전달하지 않는 이유는 `claude-agent-sdk`가 `claude` CLI를 직접 실행하고(`anyio.open_process`) 호출자의 플래그를 받지 않기 때문이다. asyncio와 anyio도 `subprocess.Popen`의 하위 클래스(`asyncio.windows_utils.Popen`)로 프로세스를 생성하므로 기본값 하나가 모든 실행 지점에 적용된다. Windows가 아닌 운영체제에서는 아무것도 변경하지 않는다 |
| 프로그램 업데이트 | `src/desktop/updater.py`, `src/desktop/update_source.py`, `src/desktop/handover.py`, `src/desktop/history.py`, `src/build_info.py`, `dashboard/routes_app.py`의 `/api/app/update/*`와 `/api/app/history` | 실행 중인 프로그램을 종료하지 않고 GitHub의 Desktop build 워크플로가 만든 새 빌드로 교체한다. `updater.py`는 새 빌드의 확인과 업데이트의 진행을, `update_source.py`는 GitHub에서의 빌드 조회와 다운로드와 검증을, `handover.py`는 실행 파일의 교체와 새 프로세스의 시작과 복구를, `history.py`는 업데이트 이력을, `build_info.py`는 실행 파일에 기록된 빌드 식별 정보를 담당한다. 동작은 이 절의 '프로그램 업데이트'에 있다. |

### 실행 방식

| 방식 | 명령 | 조건 |
|---|---|---|
| 개발 환경 | `uv sync --extra desktop && uv run adw-desktop [--project <repo>] [--port 8765] [--browser] [--no-open] [--verbose]` | Python 3.11+와 uv가 필요하다 |
| 단일 실행 파일 | `uv sync --extra desktop --extra build --extra claude-code && uv run python -m src.desktop.build --require claude_agent_sdk` → `dist/adw-desktop`(Windows: `adw-desktop.exe`) 실행 | 빌드한 운영체제·아키텍처에서만 실행된다. Python 설치가 필요 없다. `claude-code` extra 없이 빌드한 파일은 `claude_code` 프로바이더를 거부한다(런타임 시작 시 "provider kind claude_code needs claude-agent-sdk") |

실행 옵션(`src/desktop/app.py::main`, 실행 파일도 동일하다):

| 옵션 | 설명 |
|---|---|
| `--project <repo>` | 열 git 저장소의 루트. 생략하면 마지막으로 연 프로젝트를 연다. git 저장소의 루트가 아니면 오류를 출력하고 종료 코드 2로 끝난다 |
| `--port <번호>` | 대시보드의 루프백 포트(기본 8765, 0은 빈 포트). 0부터 65535까지의 정수가 아니면 사용법 오류로 끝나고, 지정한 포트를 사용할 수 없으면 빈 포트를 선택한다 |
| `--browser` | 창 대신 시스템 브라우저를 연다 |
| `--no-open` | 브라우저를 열지 않고 주소만 출력한다. 창을 사용하지 않을 때(`--browser` 또는 창을 열 수 없는 환경) 적용된다 |
| `--verbose`, `-v` | 표준 오류의 로그 수준을 WARNING에서 INFO로 낮춘다 |
| `--debug-port <번호>` | 디버거의 연결을 받을 루프백 포트이며 0은 빈 포트다. 지정하지 않으면 디버거를 시작하지 않는다. Release 실행 파일에는 이 옵션이 없다. |
| `--build-info [<파일>]` | 빌드 식별 정보(버전, 빌드 번호, 브랜치, 커밋, 빌드 타입, 대상, 빌드 시각)를 JSON으로 표준 출력에 출력하고 종료 코드 0으로 끝난다. 파일을 지정하면 표준 출력 대신 그 파일에 기록한다. 소스에서 실행한 프로그램은 `null`을 출력한다. 대시보드 서버와 창은 시작하지 않는다. 콘솔이 없는 Windows 실행 파일은 표준 출력이 없으므로 파일을 지정한다. |
| `--handover <티켓 파일>` | 프로그램 업데이트가 새 프로세스를 시작할 때 전달하는 내부 옵션이다. 운영자는 사용하지 않으며 도움말에 표시하지 않는다. |

첫 실행 절차(모두 화면에서): ① 프로젝트 폴더 선택(창에서는 OS 폴더 대화상자, 브라우저에서는 페이지의 폴더 탐색기) → `.adw/config.yaml`과 조직 레지스트리 생성 ② 설정 화면에서 Discord 서버 ID·채널 이름·프로바이더 입력 후 저장 ③ 같은 화면의 'API 키·토큰'에 봇 토큰과 LLM 키 저장 ④ 상단 막대에서 런타임 시작(에이전트 실행 또는 관찰 전용).
이후 실행부터는 마지막 프로젝트로 자동 시작한다.
포트 8765가 사용 중이면 빈 포트를 고른다.

### 빌드 타입

실행 파일의 빌드 타입은 Release와 Debug 두 가지다(사용자 요청, 2026-12-26).
빌드 스크립트에서는 `--build-type` 옵션으로 지정하고, 지정하지 않으면 Release로 빌드한다.
워크플로를 수동으로 실행할 때는 실행 화면의 'Build type'에서 선택하며, `v*` 태그로 실행되는 워크플로는 Release로 빌드한다.

| 구분 | Release | Debug |
|---|---|---|
| 용도 | 사용자에게 배포 | 버그 수정(중단점 추적, 변수 확인) |
| 바이트코드 최적화(PyInstaller의 `--optimize`) | 수준 1(`assert` 문과 `if __debug__:` 블록 제거) | 수준 0(최적화 없음) |
| 디버거(`debugpy`) | 제외 | 포함(빌드 환경에 `debug` extra 설치 필요) |
| Windows와 macOS의 콘솔 창 | 없음 | 있음(로그와 오류 표시) |
| `/api/app/status`의 `debug` | `false` | `true` |
| 워크플로가 올리는 파일과 아티팩트의 이름 | 빌드 타입 표시 없음(파일 예 `adw-desktop.exe`, 아티팩트 `adw-desktop-<대상>` 예 `adw-desktop-windows-x64`) | 끝에 `-debug` 추가(파일 예 `adw-desktop-debug.exe`, 아티팩트 `adw-desktop-<대상>-debug` 예 `adw-desktop-windows-x64-debug`) |

수준 1은 Python의 `-O` 옵션과 같은 최적화다(출처: [Python 명령줄 문서](https://docs.python.org/3/using/cmdline.html#cmdoption-O)).
이 최적화는 기계어를 생성하지 않으며, 실행 속도의 차이는 측정하지 않았다.
수준 2는 docstring도 제거한다.
실행 중에 docstring을 읽는 라이브러리가 있을 수 있으므로 수준 2는 사용하지 않는다.

### 디버거 연결

1. 빌드한 커밋을 체크아웃한 저장소의 루트에서 `adw-desktop --debug-port 5678`을 실행한다.
2. VS Code에서 그 저장소를 열고, 아래 설정을 `.vscode/launch.json`의 `configurations`에 추가한 뒤 디버깅을 시작한다(출처: [VS Code Python 디버깅 문서](https://code.visualstudio.com/docs/python/debugging)).

   ```json
   {
     "name": "adw-desktop",
     "type": "debugpy",
     "request": "attach",
     "connect": { "host": "127.0.0.1", "port": 5678 }
   }
   ```

3. 소스 파일에 중단점을 지정하면 프로그램이 그 행에서 정지하고, 변수의 값을 확인할 수 있다.

- 실행 파일의 코드에는 소스 파일의 경로가 저장소 루트 기준의 상대 경로로 기록되어 있다.
  다른 폴더에서 실행하면 중단점에서 정지하지 않으며, 프로그램이 콘솔에 경고를 출력한다.
- 디버거에 연결한 클라이언트는 프로그램 안에서 임의의 코드를 실행할 수 있으므로 `127.0.0.1`에서만 연결을 받는다.
- 지정한 포트를 사용할 수 없으면 오류를 출력하고 종료 코드 2로 끝난다.
- git, `claude` CLI, Worker의 명령 같은 하위 프로세스는 디버깅 대상이 아니다.
- 소스 설치에서도 `uv sync --extra desktop --extra debug`로 설치하면 `uv run adw-desktop --debug-port 5678`로 같은 디버거를 사용할 수 있다.

### 프로그램 업데이트

2026-12-31 사용자 요청: "무중단 업데이트 기능을 추가해줘. (앱 실행 상태에서 업데이트) Github 빌드 -> 프로그램 업데이트 알림 -> 사용자 승인 -> 프로그램 무중단 업데이트.".

프로그램 업데이트는 실행 중인 프로그램을 종료하지 않고 GitHub의 Desktop build 워크플로(`.github/workflows/desktop-build.yml`)가 만든 새 빌드로 교체한다.
대시보드의 주소(포트)는 업데이트 전후에 같고, 끝나지 않은 run은 새 프로세스가 재개한다.
구현 위치는 `src/desktop/updater.py`(`Updater`: 새 빌드 확인과 업데이트의 진행), `src/desktop/update_source.py`(`BuildSource`: GitHub에서 새 빌드 조회, 다운로드, 검증), `src/desktop/handover.py`(실행 파일 교체, 새 프로세스 시작, 준비 신호, 복구), `src/desktop/history.py`(업데이트 이력), `src/build_info.py`(`BuildInfo`: 빌드 식별 정보)이다.

#### 조건

- 업데이트는 Desktop build 워크플로가 만든 실행 파일에서만 동작한다.
  이 실행 파일에는 빌드 번호가 기록되어 있다.
- 소스에서 실행한 프로그램(`uv run adw-desktop`)과 빌드 번호 없이 로컬에서 빌드한 실행 파일은 업데이트를 지원하지 않는다.
  이 경우 업데이트 화면은 업데이트 이력만 표시하고 '지금 확인' 버튼과 '자동 확인'은 비활성 상태다.
- 빌드 스크립트(`python -m src.desktop.build`)의 옵션 `--build-number`, `--build-branch`, `--build-commit`이 빌드 번호, 브랜치, 커밋을 실행 파일에 기록한다.
  워크플로는 러너의 환경 변수 `GITHUB_RUN_NUMBER`, `GITHUB_REF_NAME`, `GITHUB_SHA`의 값을 전달한다.
  `--build-branch`와 `--build-commit`을 생략하면 빌드하는 저장소의 현재 브랜치와 커밋을 기록한다.
- 기록되는 빌드 식별 정보(`BuildInfo`)의 항목은 버전(`version`), 빌드 번호(`number`), 브랜치(`branch`), 커밋(`commit`), 빌드 타입(`build_type`), 대상(`target`), 빌드 시각(`built_at`)이다.
- 실행 파일은 `adw-desktop --build-info [<파일>]`로 이 정보를 JSON으로 출력하거나 파일에 기록한다.
  `/api/app/status`의 `build`도 같은 정보다(소스에서 실행한 프로그램은 `null`).
- 버전이 같아도 빌드 번호는 워크플로를 실행할 때마다 증가한다.
  그래서 새 빌드의 판정에는 버전이 아니라 빌드 번호를 사용한다.

#### 흐름

| 단계 | 하는 일 |
| --- | --- |
| 확인 | 10분마다(자동 확인) 또는 운영자가 '지금 확인'을 누를 때 GitHub에서 새 빌드를 조회한다. 새 빌드가 있으면 메뉴의 '업데이트' 옆에 '새 빌드'를 표시한다. 조회만 하고 다운로드하지 않는다. |
| 운영자 승인 | 운영자가 업데이트 화면에서 새 빌드의 변경 내용을 확인하고 '업데이트'를 누른다. |
| 다운로드 | 새 빌드의 아티팩트를 `$ADW_HOME/updates/<빌드 번호>/`에 내려받는다. |
| 검증 | 내려받은 파일의 SHA-256을 GitHub API가 알려 준 값과 비교하고, 파일을 `--build-info`로 실행하여 요청한 빌드인지 확인한다. |
| 턴 대기 | 진행 중인 턴이 끝날 때까지 기다린다. 그동안 새 턴을 시작하지 않는다. |
| 전환 | 런타임을 중지하고, 실행 파일을 교체하고, 새 프로세스를 시작한다. 새 프로세스가 준비되면 이전 프로세스가 종료되고 새 프로세스가 같은 포트에서 대시보드를 제공하며 run을 재개한다. |

- 운영자는 다운로드, 검증, 턴 대기 단계에서 '취소'로 업데이트를 취소할 수 있다.
  전환 단계에서는 취소할 수 없다.
- 진행 단계는 `/api/app/status`의 `update.phase`로 보고한다.
  값은 `idle`, `downloading`, `verifying`, `waiting`, `switching`이다.

#### 새 빌드의 판정

- 조회하는 저장소(`MolecularPaper/agent-dynamic-workflow`)와 워크플로(`desktop-build.yml`)는 코드의 상수다.
  페이지나 API 요청으로 다른 저장소를 지정할 수 없다.
- `BuildSource.latest`가 새 빌드로 판정하는 대상은 다음 조건을 모두 충족하는 워크플로 실행 가운데 실행 번호가 가장 큰 것이다: 성공한 실행이다, 프로그램을 빌드한 브랜치와 같은 브랜치의 실행이다, 실행 번호가 프로그램의 빌드 번호보다 크다, 프로그램의 대상과 빌드 타입에 해당하는 아티팩트가 있고 만료되지 않았다.
- 아티팩트의 이름은 `adw-desktop-<대상>`이고 Debug 빌드는 끝에 `-debug`가 붙는다(예: `adw-desktop-windows-x64`, `adw-desktop-linux-arm64-debug`).
- 같은 브랜치의 빌드만 대상으로 하는 이유는 다른 브랜치의 빌드가 다른 작업의 코드이기 때문이다(사용자 결정, 2026-12-31).
- 브랜치의 최근 성공 실행 30개를 조회하고, 그 가운데 실행 번호가 큰 순서로 5개까지 아티팩트 목록을 조회한다.
  5개까지 조회하는 이유는 다른 빌드 타입으로 실행한 워크플로에는 이 프로그램의 아티팩트가 없기 때문이다.
- 새 빌드의 버전은 워크플로 실행의 제목(`build-<브랜치>-<빌드 타입>-<버전>-<빌드 번호>`)에서 읽는다.
- 아티팩트는 GitHub가 보존 기간이 지나면 삭제한다.
  이 저장소의 아티팩트는 생성 90일 뒤에 만료된다(이 저장소의 아티팩트 API 응답의 `expires_at`으로 확인, 2026-12-31).
  만료된 빌드는 새 빌드로 표시하지 않는다.
- 새 빌드 조회에는 GitHub의 워크플로 실행 목록 API를 사용한다(출처: [GitHub REST API, Workflow runs](https://docs.github.com/en/rest/actions/workflow-runs), 2026-12-31 확인).
  아티팩트 목록 조회와 다운로드에는 GitHub의 아티팩트 API를 사용한다(출처: [GitHub REST API, Workflow artifacts](https://docs.github.com/en/rest/actions/artifacts), 2026-12-31 확인).

#### 토큰

- 저장소가 private이므로 빌드 조회와 아티팩트 다운로드에 GitHub 토큰이 필요하다.
- 환경 변수 `ADW_UPDATE_TOKEN`의 값을 사용하고, 없으면 `GITHUB_TOKEN`의 값을 사용한다(사용자 결정, 2026-12-31).
  두 값은 설정 화면의 'API 키·토큰'에서 저장한다.
- `ADW_UPDATE_TOKEN`을 따로 둔 이유는 `GITHUB_TOKEN`이 대상 프로젝트의 PR 생성에 사용하는 토큰이어서 ADW 저장소를 읽는 권한이 없을 수 있기 때문이다.
- 필요한 권한은 fine-grained 토큰의 경우 이 저장소의 Actions 읽기 권한이고, classic 토큰의 경우 `repo` 범위다(출처: [GitHub REST API, Workflow artifacts](https://docs.github.com/en/rest/actions/artifacts), 2026-12-31 확인).
- 토큰은 GitHub API(`https://api.github.com`)에 보내는 요청에만 포함한다.
  아티팩트 다운로드 요청에 GitHub API는 파일이 있는 저장 장소의 주소로 리다이렉트하며, 프로그램은 그 주소에 토큰 없이 요청한다.
- 토큰이 없거나 GitHub가 토큰을 거부하면(HTTP 401, 403, 404) 업데이트 화면에 원인과 조치를 적은 오류 문장을 표시한다.
  오류 문장과 로그에 토큰의 값을 적지 않는다.

#### 다운로드와 검증

- 내려받은 아티팩트의 SHA-256을 GitHub API가 아티팩트 목록에서 알려 준 `digest`와 비교하고, 다르면 업데이트를 중지한다.
- 아티팩트의 크기와 압축을 해제한 실행 파일의 크기가 600 MiB를 초과하면 업데이트를 중지한다(실행 파일은 약 40 MB다).
- 아티팩트는 zip 파일이다.
  Windows는 zip 안의 `.exe` 파일 하나를, 그 밖의 운영체제는 zip 안의 `tar.gz` 파일에서 `adw-desktop` 파일 하나를 추출한다.
  파일이 여러 개이거나 이름이 다르면 업데이트를 중지한다.
- 추출한 파일을 `--build-info <파일>` 옵션으로 실행하여 그 파일이 보고하는 빌드 번호, 대상, 빌드 타입, 브랜치가 요청한 빌드와 같은지 확인한다.
  이 실행으로 파일이 이 PC에서 시작되는지도 함께 확인한다.
  실행 제한 시간은 120초다.
- 확인한 파일을 실행 파일과 같은 폴더에 `<실행 파일 이름>.new`로 옮긴다.
  같은 폴더에 두는 이유는 전환할 때 이름 변경만으로 교체하기 위해서다.
- 검증에 실패하면 실행 중인 프로그램과 실행 파일은 변경되지 않는다.

#### 턴 대기

- 에이전트 실행 방식의 런타임이 실행 중이면 진행 중인 턴이 모두 끝날 때까지 기다린 뒤 전환한다(사용자 결정, 2026-12-31).
- 기다리는 동안 런타임은 새 핸들러를 시작하지 않는다(`Runtime.hold`).
  그동안 도착한 메시지는 ack되지 않은 채 남아 새 프로세스가 처리한다.
- 화면은 진행 중인 턴의 개수를 표시한다(`/api/app/status`의 `update.waiting`).
- '지금 전환'을 누르면 확인 대화상자를 표시한 뒤 턴이 끝나기를 기다리지 않고 전환한다.
  진행 중인 턴은 중단되고, 그 턴의 메시지는 새 프로세스가 처음부터 다시 처리한다.
- '취소'를 누르면 업데이트를 취소하고 런타임이 보류한 메시지의 처리를 다시 시작한다(`Runtime.release`).
- 런타임이 실행 중이 아니거나 관찰 전용 방식이면 기다리지 않고 전환한다.

#### 전환

1. 이전 프로세스가 끝나지 않은 run의 목록을 수집하고(`Runtime.unfinished_runs`) 런타임을 중지한다.
2. 프로젝트, 실행 방식, 화면 언어를 `$ADW_HOME/desktop.json`에 저장한다.
   새 프로세스가 이 파일을 읽는다.
3. 실행 파일의 이름을 `<실행 파일 이름>.old`로 변경하고, `<실행 파일 이름>.new`의 이름을 실행 파일의 이름으로 변경한다(`handover.exchange`).
4. 티켓 파일을 `$ADW_HOME/updates/`에 소유자 전용 권한(0600)으로 기록한다.
   티켓의 항목은 일회용 값, 포트, 실행 방식, 재개할 run의 목록, 메신저에 시작을 알렸는지 여부다.
5. 새 실행 파일을 새 프로세스로 시작한다.
   전달하는 옵션은 이전 프로세스의 표시 방식(창 또는 `--browser --no-open`), `--verbose` 여부, `--port <이전 프로세스의 포트>`, `--handover <티켓 파일>`이다.
   `--handover`는 프로그램이 업데이트할 때만 사용하는 내부 옵션이며 도움말에 표시하지 않는다.
6. 새 프로세스가 티켓 파일을 읽고 삭제한 뒤, 이전 프로세스의 `POST /api/app/update/ready`에 일회용 값을 보낸다(준비 신호).
7. 이전 프로세스는 값이 티켓에 기록한 값과 같으면 대시보드 서버를 닫고 종료한다.
   값이 다르면 403으로 응답하고 계속 실행한다.
   일회용 값은 한 번만 받는다.
8. 새 프로세스가 같은 포트에서 대시보드를 제공한다.
   포트를 사용할 수 있을 때까지 0.02초 간격으로 다시 시도하고, 15초 안에 사용할 수 없으면 빈 포트를 선택한다.
9. 새 프로세스가 티켓의 실행 방식으로 런타임을 시작하고 티켓의 run을 재개한다(`Runtime.start(resume=...)`, 06 문서 3절).
10. 열려 있는 페이지는 `/api/app/status`의 `build`가 변경된 것을 확인하면 페이지를 다시 읽고 "프로그램이 <빌드> 빌드로 업데이트되었습니다."를 표시한다.

- 실행 중인 실행 파일은 지원하는 모든 운영체제에서 이름을 변경할 수 있지만 덮어쓸 수는 없다.
  그래서 교체와 복구를 모두 같은 폴더 안의 이름 변경으로 한다.
- PyInstaller로 만든 실행 파일이 자기 실행 파일을 독립된 프로그램으로 다시 실행하려면 환경 변수 `PYINSTALLER_RESET_ENVIRONMENT=1`을 지정해야 한다(출처: [PyInstaller, Common Issues and Pitfalls](https://pyinstaller.org/en/stable/common-issues-and-pitfalls.html), 2026-12-31 확인).
  새 프로세스는 이 변수와 함께 시작한다.
- 새 프로세스는 자신의 프로세스 그룹으로 시작한다.
  이전 프로세스를 끝내는 터미널의 Ctrl+C나 창 닫기가 새 프로세스를 끝내지 않게 하기 위해서다.
- 창으로 실행한 프로그램은 이전 창이 닫히고 새 프로세스가 새 창을 연다.
  브라우저로 실행한 프로그램은 열려 있는 탭이 같은 주소에서 계속 동작한다.
- `<실행 파일 이름>.old`는 업데이트가 끝난 뒤에도 삭제하지 않는다.
  운영자가 새 빌드에 문제가 있을 때 이 파일의 이름을 변경하여 이전 빌드로 실행할 수 있다.
  다음 업데이트가 이 파일을 대체한다.
- `desktop.json`에 저장하지 않는 실행 옵션 `--debug-port`는 새 프로세스에 전달하지 않는다.

#### 복구

- 새 프로세스가 60초 안에 준비 신호를 보내지 않거나 그 전에 종료되면 이전 프로세스가 업데이트를 되돌린다.
- 되돌리는 순서는 다음과 같다: 새 프로세스와 그 프로세스가 시작한 하위 프로세스를 종료한다, 실행 파일을 `<실행 파일 이름>.old`의 파일로 되돌린다(`handover.restore`), 티켓 파일을 삭제한다, 런타임을 이전의 실행 방식으로 다시 시작하고 run을 재개한다.
- 하위 프로세스까지 종료하는 이유는 단일 실행 파일이 프로그램을 자신의 하위 프로세스에서 실행하므로 부모 프로세스만 종료하면 프로그램이 남기 때문이다.
- Windows는 프로세스가 종료된 직후에 실행 파일을 해제하지 않을 수 있으므로 파일을 되돌리는 작업을 0.25초 간격으로 20회까지 시도한다.
- 업데이트 화면에 "새 빌드가 준비되지 않아 프로그램이 이전 빌드로 되돌아갔습니다."로 시작하는 오류 문장을 표시하고, 로그에 새 프로세스의 종료 코드 또는 시간 초과를 기록한다.
- 이전 프로세스의 대시보드 서버는 준비 신호를 받을 때까지 닫지 않으므로 복구하는 동안에도 대시보드는 응답한다.
- 프로그램을 종료하면(창 닫기, SIGTERM) 진행 중인 업데이트를 취소하고, 전환 단계였으면 실행 파일을 되돌린 뒤 종료한다.

#### Discord 알림

- 에이전트 실행 방식의 런타임이 실행 중일 때 운영자가 '업데이트'를 누르면 메신저에 알림을 게시한다(`Messenger.notify`, 02 문서 5절).
- Discord 메신저는 프로젝트 카테고리의 `#adw-control` 채널에 게시한다.
  `file`과 `memory` 메신저는 게시하지 않는다.
- 알림은 다음 네 가지다.

| 시점 | 문구 |
| --- | --- |
| 업데이트 시작 | ADW를 새 <빌드> 빌드로 업데이트하는 중입니다. |
| 완료(새 프로세스의 런타임이 시작된 뒤 새 프로세스가 게시) | ADW 업데이트가 완료되었습니다. 현재 빌드는 <빌드>입니다. |
| 실패 | ADW 업데이트가 적용되지 않았습니다. ADW는 이전 빌드로 계속 실행됩니다. |
| 취소 | ADW 업데이트가 취소되었습니다. |

- `<빌드>`는 `<버전>-<빌드 번호>` 형식이다(예: `0.9.0-18`).
- 시작 알림은 사용자가 요청한 것이고(사용자 요청, 2026-12-31: "업데이트를 실행할 시 Discord에 업데이트중 이라는 메세지를 보내줘."), 결과(완료, 실패, 취소) 알림은 함께 추가한 것이다(사용자 결정, 2026-12-31).
- 알림의 게시에 실패하면(15초 제한) 로그에 기록하고 업데이트는 계속한다.
  시작 알림을 게시하지 못했으면 결과 알림도 게시하지 않는다.
- 알림의 언어는 프로그램의 화면 언어다.

#### 업데이트 이력

- 업데이트 화면은 모든 버전의 업데이트 이력을 표시한다.
  사이드바에 버전 이름을, 본문에 그 버전의 변경 내용을 표시한다.
  사용자 요청의 원문은 "모든 버전별 업데이트 이력을 표시해줘. 사이드바에 버전명, 본문은 업데이트 내용으로."이다(사용자 요청, 2026-12-31).
- 업데이트 이력은 빌드할 때 git 이력에서 추출한다(사용자 결정, 2026-12-31).
  따로 작성하는 변경 기록 파일은 없다.
- 변경 하나는 `dev`에 병합된 PR 하나이며, 병합 커밋(`Merge pull request #<번호> from <소유자>/<브랜치>`)의 본문 첫 줄에서 PR 번호와 제목을 읽는다.
- 버전의 경계는 `pyproject.toml`의 `version`을 변경한 커밋이다.
  한 버전의 변경은 이전 버전을 지정한 커밋과 그 버전을 지정한 커밋 사이에 병합된 PR이다.
- 마지막으로 버전을 지정한 커밋 뒤에 병합된 PR은 '<버전> 이후' 항목으로 표시한다.
  버전을 올리지 않고 `dev`에서 빌드한 실행 파일에 해당한다.
- 변경의 종류는 PR 제목의 type이고, 제목에 type이 없으면 브랜치 이름의 type이다.
  화면은 `feat`을 '새 기능', `fix`를 '버그 수정', `perf`를 '성능 개선', 그 밖의 type을 '기타'로 묶어 표시한다.
- 0.5.2 이하의 버전은 작업마다 PR을 만들지 않았으므로 git 이력에서 추출할 수 없다.
  이 버전의 변경은 그 버전을 `main`에 병합한 PR의 제목이며 `src/resources/history_legacy.json`에 고정 목록으로 둔다.
- 빌드 스크립트는 추출한 이력을 실행 파일에 포함하고 `dist/adw-desktop-history.json`으로도 기록한다.
  워크플로는 이 파일을 아티팩트 `adw-desktop-history`로 올린다(Linux x64 job에서 한 번).
- 프로그램은 새 빌드를 찾으면 그 실행의 `adw-desktop-history` 아티팩트(크기 한도 1 MiB)를 내려받아, 새 빌드의 이력에는 있고 실행 중인 빌드의 이력에는 없는 PR을 새 빌드의 변경 내용으로 표시한다.
  운영자는 '업데이트'를 누르기 전에 변경 내용을 확인한다.
- 워크플로의 checkout 단계는 git 이력 전체를 가져오도록 `fetch-depth: 0`을 지정한다.
- 소스에서 실행한 프로그램은 실행한 저장소의 git 이력에서 추출한다.
- PR 제목은 작성된 언어 그대로 표시한다.
  화면 언어가 영어여도 한국어 제목은 한국어로 표시된다.

#### 화면

- 업데이트 화면은 메뉴의 '업데이트'로 연다.
  메뉴에서의 위치는 '설정' 다음이다.
  주소는 `#/update`이고 선택한 버전은 `#/update/<버전>`이다.
- 프로젝트를 열기 전의 열기 화면에는 '업데이트' 버튼이 있다.
  이 버튼으로 연 업데이트 화면의 상단 막대에는 '프로젝트'와 '업데이트' 두 항목만 표시한다.
- 화면의 왼쪽(사이드바)의 구성은 위에서 아래로 현재 빌드(`<버전>-<빌드 번호>`, 툴팁에 브랜치·커밋·빌드 타입·빌드 시각), '지금 확인' 버튼, '자동 확인' 체크 상자, 버전 목록이다.
  새 빌드가 있으면 버전 목록의 맨 위에 '새 빌드: <버전>-<빌드 번호>'를 표시한다.
- 화면의 본문은 선택한 버전의 변경 내용을 종류별 제목 아래에 PR 제목과 PR 번호로 표시한다.
- 새 빌드를 선택하면 본문에 '업데이트' 버튼을 표시한다.
  업데이트가 진행 중이면 단계 네 개(다운로드, 검증, 턴 대기, 전환)와 현재 단계, 다운로드 비율, 진행 중인 턴의 개수를 표시하고, 단계에 따라 '취소'와 '지금 전환' 버튼을 표시한다.
- 메뉴의 '업데이트' 옆에는 새 빌드가 있으면 '새 빌드'를, 업데이트가 진행 중이면 현재 단계의 이름을 표시한다.
- '자동 확인'의 선택은 `$ADW_HOME/desktop.json`의 `update_check`에 저장한다.
  기본값은 `true`(자동 확인 사용)다.
  이 키가 없는 이전 버전의 파일을 읽으면 `true`로 처리한다(사용자 결정, 2026-12-31).
- 업데이트가 진행 중인 동안 페이지는 상태를 1초마다 조회한다.
  진행 중이 아닐 때의 조회 주기는 5초다.
- `/api/app/status`의 응답에 `version`(프로그램의 버전), `build`(빌드 식별 정보), `update`(업데이트의 상태: `supported`, `auto`, `phase`, `candidate`, `error`, `checked_at`, `received`, `total`, `waiting`, `interval_seconds`)를 추가했다.
  기존 항목은 변경하지 않았다.

업데이트 화면이 사용하는 API는 다음과 같다.

| 경로 | 메서드 | 설명 |
| --- | --- | --- |
| `/api/app/history` | GET | 업데이트 이력(`versions`)과 새 빌드의 변경 내용(`candidate`)을 반환한다. |
| `/api/app/update/check` | POST | 새 빌드를 지금 조회한다. |
| `/api/app/update/start` | POST | 찾은 새 빌드로 업데이트를 시작한다. |
| `/api/app/update/cancel` | POST | 진행 중인 업데이트를 취소한다. |
| `/api/app/update/switch` | POST | 턴이 끝나기를 기다리지 않고 전환한다. |
| `/api/app/update/auto` | POST | 본문의 `enabled`(`true` 또는 `false`)로 자동 확인을 켜거나 끈다. |
| `/api/app/update/ready` | POST | 새 프로세스의 준비 신호다. 본문의 `token`이 티켓의 일회용 값과 다르면 403으로 응답한다. 페이지는 사용하지 않는다. |

표의 POST 요청은 대시보드의 다른 POST 요청과 같이 루프백 주소의 같은 출처에서 보낸 JSON 요청만 받는다(7절의 요청 검사).

#### 관련 파일

| 파일 | 위치 | 용도 |
| --- | --- | --- |
| `<실행 파일 이름>.new` | 실행 파일과 같은 폴더 | 검증을 마친 새 빌드의 파일이다. 전환할 때 실행 파일의 이름으로 변경된다. 업데이트가 취소되거나 실패하면 삭제한다. |
| `<실행 파일 이름>.old` | 실행 파일과 같은 폴더 | 업데이트 전의 실행 파일이다. 삭제하지 않는다. |
| `$ADW_HOME/updates/` | 사용자 홈 | 내려받은 아티팩트와 티켓 파일을 두는 임시 디렉터리다. 업데이트가 끝나면 그 업데이트의 파일을 삭제하고, 프로그램이 시작할 때 남아 있는 내용을 삭제한다. |
| `$ADW_HOME/desktop.json`의 `update_check` | 사용자 홈 | 자동 확인 여부다. |

### 검증(이 환경, Linux x86_64, 2026-09-27)

- `uv run python scripts/build_desktop.py`(당시 경로. 현재는 `python -m src.desktop.build`)로 `dist/adw-desktop`(약 37 MB)을 생성했다.
- 실행 파일을 `--browser --no-open --project <새 git 저장소>`로 실행: `GET /api/app/status`가 `frozen: true`를 보고하고, 페이지가 제공되며, 번들 안의 `adw.example.yaml`로 `.adw/config.yaml`과 레지스트리가 만들어졌다.
  `POST /api/secrets`가 `~/.adw/secrets.yaml`을 0600으로 만들었고, `POST /api/app/runtime/start`(관찰 전용)는 Discord 로그인 단계까지 진행해 토큰 오류를 앱 패널의 상태로 보고했다(프로세스는 계속 동작).
- 헤드리스 Chromium(playwright) 페이지 테스트 `tests/browser/test_desktop_page.py`: 프로젝트를 열기 전의 열기 화면(상단 막대와 메뉴 없음) → 폴더 탐색기로 저장소 선택·초기화 → 설정 폼 편집(서버 ID 18자리, 예산, 전략, 검증 명령, 프로바이더 추가) 저장과 재조회 일치 → 잘못된 값의 400과 항목별 오류 표시 → 비밀값 저장(응답과 페이지에 값이 없음, 마지막 4자만) → 런타임 시작(InMemory 메신저)과 실행 화면 이동·중지, 모서리 곡률 0과 라이트·다크 배경, 그리고 프로젝트 전환 시 저장하지 않은 편집이 다음 프로젝트로 넘어가지 않는 회귀 테스트.
  run 화면(답변 초안의 run·질문별 보존, 늦게 도착한 상세 응답, 전환 중 답변 폼 부재, 다음 질문의 빈 폼, IEC 60073 상태 색, Markdown 입력란의 자동 높이·미리보기·목록 입력 보조)은 `tests/browser/test_run_page.py`이다.
- 단위 테스트: `tests/unit/test_desktop.py`, `tests/unit/test_secrets.py`.

### 검증(워크플로 빌드와 실행 파일 run, 2026-10-10~11)

2026-10-10 사용자 요청: "Desktop build 워크플로 수동 실행해서 Windows·macOS 빌드 확인", "빌드된 파일을 직접 실행하고 작업 명령을 내려 소요 시간·토큰·모델을 보고".

워크플로 `desktop-build.yml`의 첫 `workflow_dispatch` 실행(run 38094719637, main 9cfc1a1).
세 OS 모두 빌드·스모크 테스트(`frozen: true`)·아티팩트 업로드에 성공했다(출처: 해당 run의 job 로그).

| 러너 | Python | 빌드 단계 | 산출물 | job 소요 | 아티팩트 ID |
|---|---|---|---|---|---|
| ubuntu-22.04 (glibc 2.35) | 3.12.15 x64 | 46초 | `adw-desktop-linux.tar.gz` 43,110,264 B | 61초 | 11685302681 |
| windows-latest | 3.12.10 x64 | 46초 | `adw-desktop.exe` 29,085,226 B(`--windowed`, 콘솔 없음) | 89초 | 11685851504 |
| macos-latest | 3.12.10 arm64 | 24초 | `adw-desktop-macos.tar.gz` 26,439,511 B | 36초 | 11685047958 |

- macOS 산출물은 arm64 전용이다(`macos-latest` 러너가 Apple Silicon).
  Intel Mac용은 별도 러너(`macos-13` 등)가 필요하다.
  PyInstaller는 macOS에서 `--onefile`과 `--windowed`(`.app` 번들)의 조합을 v7.0부터 오류로 바꿀 예정이라고 경고한다(DEPRECATION 로그).
- 이 환경에서는 아티팩트를 내려받을 수 없었다(GitHub가 `*.blob.core.windows.net`으로 리다이렉트하며 프록시가 그 호스트를 403으로 차단).
  대신 같은 커밋·같은 명령으로 로컬 빌드해 비교했다: `desktop`·`build` extra만으로 빌드한 파일(30,196,688 B)은 런타임 시작 시 `provider kind claude_code needs claude-agent-sdk`로 실패했고, `claude-code` extra를 포함한 파일(37,128,736 B)은 런타임이 기동됐다.
  이 차이가 위 "구성" 표와 워크플로의 `--extra claude-code`·`--require claude_agent_sdk`·`optional_sdks` 스모크 검사로 이어졌다.

`claude-code` extra를 포함한 Linux 실행 파일로 데모 저장소(`calc-demo`: 함수 4개·테스트 5개, `messenger.type: memory`(discord.com 차단), `anthropic.kind: claude_code`(API 키 없음, `claude` CLI 로그인), `management_model: claude-opus-5-5`, `budget_usd: 15`, `push: false`)에 `POST /api/runs`로 작업 명령 3건을 순서대로 내렸다.
수치는 `/api/runs/<run>`의 `input_tokens`·`output_tokens`·`cost_usd`(Claude Code가 보고한 정가 추정)·`usage_by_agent`에서 읽었다.

| run | 지시 | 결과 | 소요 | 메시지/LLM 턴 | 토큰(입력/출력) | 비용 | 모델(턴 수) |
|---|---|---|---|---|---|---|---|
| 1 | `power(base, exponent)` 추가, 테스트 작성 | finished, 작업 항목 15/15 승인, 에스컬레이션 2 | 2,583초(43분) | 135 / 71 | 4,629,571 / 233,774 | 5.65 USD | opus-5-5 18, sonnet-5 12, sonnet-4-6 5, haiku-4-5 36 |
| 2 | `divide()`의 0 나누기를 `ValueError`로, 테스트·README 갱신 | finished, 20/20 승인, 에스컬레이션 2 | 2,188초(36분) | 200 / 105 | 3,456,375 / 266,746 | 5.80 USD | opus-5-5 24, sonnet-5 26, sonnet-4-6 4, haiku-4-5 51 |
| 3 | README에 사용 예시 절 추가(코드 변경 금지) | paused_usage_limit(90초 뒤 Claude 사용 한도 도달, 04:00 UTC 재개 예정) | 90초 | 11 / 6 | 63,850 / 8,113 | 0.26 USD | opus-5-5 4, haiku-4-5 1 |

- 모델 배치: Director·HR·Division은 `claude-opus-5-5`, Manager는 `claude-sonnet-5`, Develop·QA Worker는 `claude-sonnet-4-6`, Leader·Planner·Document/QA Worker는 `claude-haiku-4-5`로 라우터가 선택했다(성능 서열 Management > Department > Team 준수).
  비용 상위는 run 1의 Engineering Division 1.19 USD·QA Worker 1.07 USD·QA Manager 1.03 USD, run 2의 Document Manager 0.91 USD·Document Leader 0.88 USD였다.
- 산출물: run 1은 `calc/core.py`에 `power` 추가, `calc/__init__.py` export, 테스트 6건 추가(11 passed), QA 보고서 `reports/W1-verification-report.md`; run 2는 `divide` 예외 변경, 테스트 갱신, README `## Notes` 추가(5 passed).
  Director의 최종 보고는 두 run 모두 코드 요구사항 충족을 확인했다.
- 에스컬레이션 4건은 모두 "검토 한도 도달(피드백 3회) 후 미해결 문제가 남은 채 승인"이다.
  run 1에서는 QA Worker(haiku-4-5)가 보고서에 실제 실행 결과가 아닌 타임스탬프·diff를 적은 것을 Leader와 Division이 적발했고, Director가 최종 보고에 "근거 자료로 쓰면 안 된다"고 명시했다.
  run 2에서는 Document Worker의 `files_changed: []` 허위 보고와 범위 위반을 Leader·Manager가 적발했으나 최종 결과물에는 반영되지 않았다.
  검토 연쇄는 동작했으나 한도 뒤 "미해결 승인"은 해결하지 않은 과제로 남아 있다.
- run 3은 두 run이 소비한 사용량으로 Claude Code 플랜의 5시간 한도에 걸려 멈췄다(`STATUS: Model usage limit reached; the run resumes automatically at 2026-10-11 04:00 UTC`).
  재개 전에 이 환경의 컨테이너가 재시작되어 프로세스가 사라졌고, `memory` 메신저는 프로세스 밖에 이력을 남기지 않으므로 그 run은 재개할 수 없었다(2026-10-16 보강: `messenger.type: file`과 이력 미러, 시작 시 자동 재개로 이 경우 run이 이어진다. 9절).
  Discord 메신저에서는 이력이 서버에 남아 `adw resume`(당시 명령. 현재는 `/adw resume` 또는 실행 화면의 '재전달')으로 이어진다(06 문서).
- 실행 조건의 제약: `memory` 메신저는 테스트 더블이므로 사용자 질의·답변 경로(`/adw answer`)는 이 측정에 포함되지 않았다.
  Windows·macOS 파일은 이 환경에서 실행할 수 없어 스모크 테스트 결과로만 확인했다.

### 검증(빌드 모듈 이동과 패키지 이름 변경 후, Linux x86_64, 2026-12-08)

빌드 스크립트를 `src/desktop/build.py`로 옮기고 패키지 이름을 `src`로 변경한 뒤(`8464e20`) 다시 확인했다.

- `uv run --frozen python -m src.desktop.build --require claude_agent_sdk`로 `dist/adw-desktop`(36,282,704 B)을 생성했다.
  Python 3.11, PyInstaller 6.22.3이며 `desktop` extra는 설치하지 않았다.
- 실행 파일을 `--browser --no-open --port 8799`로 실행했다.
  `GET /api/app/status`가 `frozen: true`와 `optional_sdks`의 `claude_agent_sdk: true`를 보고했고, `GET /`이 번들 안의 `dashboard.html`을 제공했다.
- 빌드 산출물의 모듈 목록(`build/pyinstaller/adw-desktop/PYZ-00.toc`)에 `src.desktop.build`는 있고 `PyInstaller`는 없다.
- Windows·macOS 빌드는 이 변경 뒤에 실행하지 않았다.

### 검증(CLI 삭제 후, Linux x86_64, 2026-12-09)

`src/cli.py`와 `typer` 의존성을 삭제하고(`31cda60`, `29bbab0`) 모델 화면에 점검과 동기화를 추가한 뒤 다시 확인했다.
대상 커밋은 `8e80c04`이다.

- `uv sync --frozen --extra dev --extra browser --extra desktop --extra build --extra claude-code` 뒤에 `uv run --frozen python -m src.desktop.build --require claude_agent_sdk`로 `dist/adw-desktop`(40,506,544 B)을 생성했다.
  Python 3.13.18, PyInstaller 6.22.3이다.
- 빌드 산출물의 모듈 목록(`build/pyinstaller/adw-desktop/PYZ-00.toc`)에 `src.dashboard.routes_models`와 `src.desktop.build`는 있고 `src.cli`와 `typer`는 없다.
- 실행 파일을 `--browser --no-open --port 8799 --verbose`로 실행했다.
  `GET /api/app/status`가 `frozen: true`와 `optional_sdks`의 `claude_agent_sdk: true`를 보고했고, 런타임이 없는 상태에서 `GET /api/models/check`는 409로, `Host: example.com`을 보낸 요청은 421로 응답했다.
- 무인 운영 방식(9절)의 기동을 확인했다.
  `messenger.type: file`로 설정한 새 git 저장소를 `--project <저장소> --browser --no-open --port 8801 --verbose`로 열었고, `ANTHROPIC_API_KEY`에는 유효하지 않은 값을 두었다(run을 시작하지 않아 LLM은 호출하지 않았다).
  `GET /api/app/status`가 `runtime.state: running`, `mode: serve`, `live: true`를 보고했고, `GET /api/models/check`가 `ok: true`와 배정 12건으로 응답했다.
- 위 두 실행은 SIGTERM을 받으면 종료 코드 0으로 끝났다.
  SIGTERM 처리를 추가하기 전(`66bc9d2` 이전)의 실행 파일은 종료 코드 143으로 끝났다.
- 설정 파일에 `dashboard` 섹션을 남긴 저장소로 실행하면 표준 오류에 `unknown setting dashboard is ignored` 경고가 기록되고 런타임은 시작되었으며, `GET /api/settings`의 `warnings`가 같은 항목을 보고했다.
- Windows·macOS 빌드와 pywebview 창은 이 변경 뒤에 실행하지 않았다.
  실제 LLM 호출과 Discord 연결도 실행하지 않았다.

### 검증(빌드 타입, 2026-12-26)

- 2026-12-26에 Linux x86_64에서 워크플로의 빌드, 스모크 테스트, 패키징 단계와 같은 명령으로 두 빌드 타입을 빌드했다.
  환경은 Python 3.12.3, PyInstaller 6.22.3, `debugpy` 1.8.23이다.
- 실행 파일의 크기는 Release 37,578,176 B, Debug 39,687,496 B다.
- Debug 파일에 디버거 클라이언트로 연결하여 중단점 정지, 변수 조회, 식 계산을 확인했고, Release 파일이 `--debug-port` 옵션을 거부하는 것을 확인했다.
- 작업 브랜치에서 워크플로를 빌드 타입마다 한 번 실행하여 job 4개의 빌드, 스모크 테스트, 아티팩트 업로드가 모두 성공한 것을 확인했다(Release run 51897270972, Debug run 51897279449, 커밋 `65c61f3`, 출처: 해당 run의 job 로그).
  job 4개는 `windows-latest`, `macos-latest`, `ubuntu-22.04`, `ubuntu-22.04-arm`이다.
  `/api/app/status`의 `debug` 값이 Release 파일에서 `false`, Debug 파일에서 `true`인 것을 확인했다.
- VS Code에서의 연결과, Windows·macOS·ARM64의 Debug 파일이 중단점에서 정지하는지는 확인하지 않았다.

### 검증(프로그램 업데이트, Linux x86_64, 2026-12-31)

- 2026-12-31에 Linux x86_64에서 같은 소스로 빌드 번호만 17과 18로 다르게 지정한 Debug 실행 파일 2개를 빌드하고, GitHub API를 대신하는 로컬 서버로 업데이트를 실행했다.
  환경은 Python 3.13.18, PyInstaller 6.22.3이다.
- GitHub API를 대신하는 서버의 주소는 환경 변수 `ADW_UPDATE_API`로 지정했다.
  이 변수는 소스에서 실행한 프로그램과 Debug 빌드만 읽고, Release 빌드는 읽지 않는다(`if __debug__:` 블록).
- 빌드 17의 실행 파일을 `--browser --no-open --port 8791`로 실행하고 프로젝트를 열어 `messenger.type: file`, 관찰 전용 방식으로 런타임을 시작한 뒤 `/api/app/update/check`와 `/api/app/update/start`를 호출했다.
- '업데이트' 요청부터 빌드 18이 같은 포트에서 응답하기까지 3.5초가 걸렸다.
  그동안 `/api/app/status`를 0.01초 간격으로 조회했고 실패한 요청은 0건이다.
  응답 사이의 가장 긴 간격은 0.47초이며, 이전 프로세스의 마지막 응답과 새 프로세스의 첫 응답 사이다.
  새 프로세스가 포트를 넘겨받은 직후 런타임을 구성하는 동안 응답이 늦어진 것이다.
- 전환 뒤 확인한 결과는 다음과 같다: 이전 프로세스가 종료 코드 0으로 종료되었다, 실행 파일이 빌드 18의 파일과 같다, `<실행 파일 이름>.old`가 빌드 17의 파일과 같다, `/api/app/status`의 `build.number`가 18이다, 런타임이 관찰 전용 방식으로 `running` 상태다, 같은 프로젝트가 열려 있다, `$ADW_HOME/updates/`가 비어 있다.
- 로컬 서버의 기록에서 API 요청에는 `Authorization` 헤더가 있고 리다이렉트된 다운로드 요청에는 없는 것을 확인했다.
- 복구 확인 1에서는 `--build-info`에는 응답하고 그 밖의 실행은 종료 코드 3으로 끝나는 파일을 빌드 19로 제공했다.
  요청 0.4초 뒤에 업데이트 화면의 오류 문장이 보고되었고, 실행 파일은 빌드 18의 파일 그대로이며, `.new` 파일이 남지 않았고, 런타임이 다시 `running`이 되었다.
  실패한 요청은 0건이다.
- 복구 확인 2에서는 시작한 뒤 하위 프로세스 하나를 실행하고 준비 신호를 보내지 않는 파일을 빌드 20으로 제공했다.
  60.9초 뒤에 복구되었고, 그 하위 프로세스도 종료된 것을 확인했다.
  실패한 요청은 0건이다.
- 자동 테스트는 다음과 같다: `tests/unit/test_build_info.py`(빌드 식별 정보), `tests/unit/test_update_history.py`(임시 git 저장소에서 이력 추출), `tests/unit/test_update_source.py`(GitHub API를 대신하는 서버로 새 빌드 판정, 토큰 전송 범위, SHA-256 불일치, 크기 한도, 압축 해제), `tests/unit/test_handover.py`(티켓, 파일 교체와 복구, 새 프로세스의 시작과 종료), `tests/unit/test_updater.py`(확인, 취소, 턴 대기, 전환, 복구, 알림, API, 이전 버전의 `desktop.json`), `tests/unit/test_runtime_hold.py`(턴 보류와 run 재개), `tests/browser/test_update_page.py`(업데이트 화면).
- `tests/unit/test_updater.py`의 `test_both_ends_of_a_handover_in_one_process`는 컨트롤러 2개로 인계의 양쪽을 한 프로세스에서 실행하여, 에이전트 실행 방식과 `file` 메신저에서 새 쪽이 같은 포트, 같은 프로젝트, 메시지 이력의 잠금, run을 넘겨받는 것을 확인한다.
- 확인하지 않은 항목은 다음과 같다: 에이전트 실행 방식에서의 실행 파일 단위 전환(LLM 키가 필요하다), 실제 GitHub API와 실제 아티팩트로 하는 업데이트, 실제 Discord 서버의 알림 게시, pywebview 창에서의 전환, Windows와 macOS에서의 파일 교체와 인계, 워크플로가 빌드 번호를 기록하고 새 이름의 아티팩트를 올리는지(워크플로를 실행해야 확인된다).

### 검증하지 못한 항목과 제약

- Windows·macOS 빌드와 pywebview 창은 이 환경(Linux, GUI 없음)에서 실행할 수 없어 검증하지 못했다.
  PyInstaller는 실행 중인 OS용 파일만 만들므로 Windows용은 Windows에서, macOS용은 macOS에서 빌드해야 한다(출처: [PyInstaller 사용 설명서](https://pyinstaller.org/en/stable/usage.html)).
  Windows 창은 WebView2 런타임(Windows 11 기본 포함, Windows 10은 Edge와 함께 설치됨)을 쓰고 macOS는 시스템 WebKit을 쓴다(출처: [pywebview 설치 문서](https://pywebview.flowrl.com/guide/installation.html)).
  이 조건이 충족되지 않는 경우의 동작은 모른다.
- Windows·macOS·Linux 실행 파일은 `.github/workflows/desktop-build.yml`이 각 운영체제 러너에서 빌드한다(`workflow_dispatch` 또는 `v*` 태그 push).
  빌드 뒤 먼저 실행 파일을 `--build-info build-info.json`으로 실행해 그 파일이 워크플로의 실행 번호(`GITHUB_RUN_NUMBER`)와 job의 대상을 보고하는지 확인한다.
  그다음 `--browser --no-open`으로 실행해 `/api/app/status`가 `frozen: true`와 `optional_sdks.claude_agent_sdk: true`(실행 파일이 `claude-agent-sdk`를 임포트할 수 있음)를 보고하는지 확인하고(프로세스가 먼저 종료되면 종료 코드와 출력을 로그에 남기고 실패), 워크플로 아티팩트 `adw-desktop-<대상>`으로 올린다.
  대상은 `windows-x64`, `macos-arm64`, `linux-x64`, `linux-arm64`다(사용자 결정, 2026-12-31).
  실행 중인 프로그램이 자신의 대상 이름으로 아티팩트를 찾고, 러너 이미지를 변경해도 아티팩트의 이름이 변경되지 않도록 러너 이미지의 이름을 사용한 이전 이름 `adw-desktop-<os>`(예: `adw-desktop-ubuntu-22.04`)에서 변경했다.
  또한 Linux x64 job은 업데이트 이력 파일을 아티팩트 `adw-desktop-history`로 올린다.
  빌드 타입은 같은 응답의 `debug` 값으로 확인하며, Debug 파일은 `--debug-port`를 지정하여 실행한다.
  Linux·macOS 파일은 실행 권한을 보존하기 위해 `tar.gz`로 묶고(`upload-artifact`는 유닉스 권한을 보존하지 않는다), macOS의 `--windowed` 빌드가 함께 만드는 `.app` 번들은 올리지 않는다.
  Windows·macOS 파일의 빌드와 스모크 테스트가 성공하는 것은 이 워크플로의 실행 결과로 확인했다(run 51897270972, 2026-12-26).
- Linux 실행 파일은 x64와 ARM64 두 아키텍처로 빌드한다(사용자 요청, 2026-12-23).
  실행 파일은 빌드에 사용한 Python 인터프리터를 포함하므로 ARM64 파일은 GitHub의 ARM64 러너 `ubuntu-22.04-arm`에서 빌드한다(출처: [GitHub-hosted runners 문서](https://docs.github.com/en/actions/reference/runners/github-hosted-runners), 2026-12-23 확인).
  이 러너는 private 저장소에서도 사용할 수 있다(출처: [GitHub changelog 2026-01-29](https://github.blog/changelog/2026-01-29-arm64-standard-runners-are-now-available-in-private-repositories)).
  ARM64 파일은 아티팩트 `adw-desktop-linux-arm64`의 `adw-desktop-linux-arm64.tar.gz`이고, x64 파일은 아티팩트 `adw-desktop-linux-x64`의 `adw-desktop-linux.tar.gz`다.
  작업 브랜치에서 워크플로를 실행하여 ARM64 job의 빌드, 스모크 테스트(`frozen: true`, `optional_sdks.claude_agent_sdk: true`), 아티팩트 업로드가 성공하는 것을 확인했다(run 51322671556, 커밋 `8073ad3`, 2026-12-23, 출처: 해당 run의 job 로그).
  ARM64 job의 빌드 환경은 Python 3.12.16, PyInstaller 6.22.3, `Linux-6.8.0-1077-azure-aarch64-with-glibc2.35`이고, `adw-desktop-linux-arm64.tar.gz`는 46,303,149 B이며 job 소요 시간은 59초다.
  같은 run의 x64 job은 `adw-desktop-linux.tar.gz`(47,467,260 B)를 77초에 생성했다.
  ARM64 실행 파일을 러너가 아닌 ARM64 기기에서 실행하지는 않았다.
- 워크플로의 실행 제목은 `run-name`에 따라 `build-<브랜치>-<빌드 타입>-<버전>-<빌드 번호>` 형식으로 표시된다(사용자 요청, 2026-12-26).
  `dev` 브랜치의 Release 빌드를 예로 들면 `build-dev-Release-0.6.0-14`다.
  태그로 실행하면 브랜치 자리에 태그 이름을 표시한다.
  빌드 번호는 워크플로의 실행 번호(`github.run_number`)이며, 같은 실행을 다시 실행해도 바뀌지 않는다(출처: [GitHub Actions Contexts 문서](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts)).
  `run-name`은 job이 시작되기 전에 계산되고 `github`, `inputs`, `vars` 컨텍스트만 참조하므로 `pyproject.toml`의 버전을 읽을 수 없다(출처: [GitHub Actions Contexts 문서](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts)).
  그래서 버전을 `desktop-build.yml`에 직접 적으며, `tests/unit/test_desktop_build.py`의 `test_release_workflow_run_title_carries_the_project_version`이 `pyproject.toml`의 `version`과 같은지 검사한다(사용자 결정, 2026-12-16).
  버전을 올릴 때 `run-name`의 버전도 함께 변경한다(CLAUDE.md '버전 번호').
  작업 브랜치에서 실행하여 실행 목록에 제목이 `build-feat/desktop-build-type-Release-0.6.0-14`로 표시되는 것을 확인했다(run 51897270972, 2026-12-26).
- Linux 실행 파일은 빌드 기기의 glibc에 링크되므로 그 glibc 이상에서만 실행된다.
  워크플로는 GitHub가 제공하는 가장 오래된 이미지 `ubuntu-22.04`와 `ubuntu-22.04-arm`(두 이미지 모두 glibc 2.35)에서 빌드하며, 더 오래된 배포판에서는 소스 설치(1절)를 쓴다.
  두 아키텍처의 glibc 기준이 같도록 같은 Ubuntu 버전의 이미지를 사용하며, `tests/unit/test_desktop_build.py`의 `test_release_workflow_builds_linux_for_x64_and_arm64_on_one_ubuntu_release`가 이를 검사한다.
  GitHub는 두 이미지를 2027-04-17에 종료하고, 그 전의 2027-03-23, 03-30, 04-06, 04-13에는 14:00 UTC부터 10시간 동안 두 이미지의 job을 실패시킨다(출처: [actions/runner-images 이슈 14254](https://github.com/actions/runner-images/issues/14254), 2026-12-23 확인).
  2027-03-23 전에 두 Linux 빌드의 이미지를 함께 변경해야 하며, 변경하면 실행 파일이 요구하는 glibc 버전이 높아진다(`ubuntu-24.04`는 glibc 2.39).
- 실행 파일에 코드 서명이 없다.
  Windows SmartScreen과 macOS Gatekeeper가 경고를 표시할 수 있다.
- Linux 실행 파일은 GTK 또는 Qt Python 바인딩이 없는 기기에서 시스템 브라우저를 연다(대시보드 기능은 같다).
- `claude_code` 프로바이더(구독 로그인)는 실행 파일 안의 `claude-agent-sdk`(빌드 시 `claude-code` extra)와 실행 파일 밖의 `claude` CLI가 모두 필요하다.
  2026-10-10 첫 워크플로 실행에서 전자가 빠져 있었고, 워크플로는 이제 이 extra를 설치하고 `--require claude_agent_sdk`로 빌드 환경을, 스모크 테스트의 `optional_sdks.claude_agent_sdk: true`로 실행 파일 자체를 검사한다(실패하면 임포트 오류가 담긴 `app.log`를 출력)(`tests/unit/test_desktop_build.py`).
  Windows에서는 SDK가 npm 설치본의 `claude.cmd` 심을 실행 거부하므로(SDK `_reject_windows_batch_cli`, 출처: [Claude Agent SDK Python 레퍼런스](https://code.claude.com/docs/en/agent-sdk/python)) 네이티브 설치본(`irm https://claude.ai/install.ps1 | iex`)을 쓰거나 `models.providers.<name>.cli_path`에 `claude.exe` 경로를 지정해야 한다.
  소스 설치에서는 wheel의 `_bundled/claude.exe`가 먼저 잡혀 이 제약이 드러나지 않는다.
  Docker 샌드박스도 마찬가지로 Docker 설치가 필요하다.
- 비밀값 파일은 평문이다(08 문서 4절).
- Windows와 macOS에서는 프로그램 업데이트를 실행하지 않았다.
  실행 중인 실행 파일의 이름 변경, 새 프로세스의 시작, 창의 교체가 그 운영체제에서 동작하는지 모른다.
- 프로세스 감시자(systemd 같은 서비스 관리자, 컨테이너의 주 프로세스)가 프로그램을 실행하는 구성은 프로그램 업데이트의 대상이 아니다.
  업데이트하면 감시자가 시작한 프로세스가 종료되고 프로그램은 새 프로세스로 계속 실행되기 때문이다.
  이 구성에서는 실행 파일을 교체한 뒤 감시자로 다시 시작한다.
- 터미널에서 실행한 프로그램을 업데이트하면 새 프로세스는 그 터미널의 Ctrl+C로 종료되지 않는다.
  새 프로세스는 종료할 프로세스 ID를 출력한다.
- `v*` 태그로 빌드한 실행 파일은 프로그램 업데이트에서 새 빌드를 찾지 못한다.
  실행 파일에 브랜치 대신 태그 이름이 기록되고, 같은 태그로 워크플로가 다시 실행되지 않기 때문이다.
- `memory` 메신저의 메시지 이력은 프로세스의 메모리에만 있으므로 프로그램 업데이트를 실행하면 사라진다.
- 프로그램 업데이트가 실패하여 복구한 뒤에는 `<실행 파일 이름>.old`가 남지 않는다.
  전환할 때 이 이름의 이전 파일을 대체하고, 복구할 때 이 파일을 실행 파일로 되돌리기 때문이다.
- 프로그램을 2개 실행한 상태에서(다른 포트) 한 프로그램이 시작하면 `$ADW_HOME/updates/`를 비우므로, 다른 프로그램이 진행 중이던 업데이트 다운로드가 실패할 수 있다.
  실패하면 업데이트를 다시 실행한다.

## 9. 무인 운영 점검표(서버·컨테이너, Discord 없이)

2026-10-16에 추가된 장치(메시지 이력 파일, 이력 미러, 자동 재개, 프로바이더별 정지, 트레이스)를 쓰는 구성이다.
근거는 1차 테스트 run 3(8절)이 컨테이너 재시작으로 유실된 사례다.

1. 설정(`.adw/config.yaml`): `messenger.type: file`, `messenger.file.mirror.enabled: true`(디스크가 사라질 수 있는 기기), `workflow.auto_resume: true`, `workflow.retry_backoff_minutes`(기본값 유지), `logging.trace_dir`·`logging.file`(저장소 밖 경로, 예 `~/.adw/traces/<project>`·`~/.adw/logs/<project>.log`).
2. 기동: `adw-desktop --project <저장소> --browser --no-open --verbose`(또는 단일 실행 파일에 같은 옵션)를 프로세스 감시자(systemd, 컨테이너 재시작 정책, cron 기반 watchdog) 아래 띄운다.
   이 옵션에서는 창과 브라우저를 열지 않고 대시보드 서버와 런타임만 실행한다.
   실행 방식은 `$ADW_HOME/desktop.json`의 `mode`를 따르며 기본값은 에이전트 실행(`serve`)이다.
   자동 재개는 에이전트 실행 방식의 런타임이 시작될 때 일어난다.
   프로세스 감시자가 SIGTERM으로 종료하면 Ctrl+C와 동일하게 런타임을 정지하고 이력 미러를 한 번 더 동기화한 뒤 종료한다(Windows에서는 SIGTERM 핸들러가 없어 즉시 종료된다).
   시작 로그(`--verbose`의 표준 오류 또는 `logging.file`)에서 `ledger mirror: restored N run file(s)`(교체된 기기) 또는 `auto-resume: N pending message(s)`(재시작)를 확인한다.
3. run 시작·질문 응답·취소는 대시보드 API(`POST /api/runs`, `/api/runs/<run>/answer`, `/api/runs/<run>/cancel`, 7절)로 한다.
   메시지 이력 파일에는 slash command가 없다.
   예산 질문(`QUESTION(kind=budget)`)은 `answer`의 `budget_usd`로 늘린다.
4. 감시 항목(`GET /api/overview`의 `health`): `pauses`(프로바이더·종류·해제 시각·대기 run), `paused_runs`, `errors`, `ledger_mirror.last_sync_at`·`last_error`, `mailboxes`.
   정지는 저절로 풀리므로 조치 대상은 `errors`와 `ledger_mirror.last_error`(push 실패: 자격 증명·네트워크), 그리고 `retryable: false`인 `ERROR` 메시지다.
5. 재시작·교체 테스트(운영 전 1회): 서빙 프로세스를 강제 종료한 뒤 다시 띄워 수동 재개 없이 run이 이어지는지, 이력 디렉터리를 비운 뒤 띄워 원격 `adw/ledger`에서 복원되는지 확인한다(`tests/integration/test_unattended.py`가 같은 시나리오를 자동으로 검증한다).
6. 자료 수집: 메시지 이력(`$ADW_HOME/ledger/<project>/*.jsonl`, 모든 봉투와 ack), 트레이스(`logging.trace_dir`, 턴·도구 호출·재시도), 로그 파일, `git log --all`, run별 `GET /api/runs/<run>`(에이전트별 사용량).
   메시지 이력과 트레이스에는 비밀값 치환이 적용되지만 저장소 밖에 두고 공유 전에 다시 검사한다.
7. 알려진 한계: Windows에는 이력 디렉터리 락이 없다(`fcntl` 없음).
   마지막 미러 동기화 이후의 메시지는 기기 교체 시 잃을 수 있다(기본 5분).
   Worker worktree는 미러하지 않는다.
   프로바이더 정지 중에도 다른 프로바이더의 에이전트가 같은 run의 뒤 단계로 나아가므로, 정지가 길면 한 run 안에서 Department 간 진행 차이가 커진다(설계상 허용).

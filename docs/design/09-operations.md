# 09. 운영

## 1. 설치
```bash
uv sync                      # 또는 pip install -e .
uv sync --extra gemini       # Gemini 사용 시
```

## 2. Discord 준비
1. Developer Portal에서 애플리케이션과 봇을 만든다.
2. Bot 설정에서 **MESSAGE_CONTENT intent**를 켠다(출처 R5, R6).
3. 봇을 서버에 초대한다. 필요한 scope와 권한은 다음과 같다.
   - scope: `bot`, `applications.commands`
   - 권한: Manage Channels, Manage Webhooks, Create Public Threads, Send Messages in Threads, Read Message History, Add Reactions, Attach Files
4. `DISCORD_BOT_TOKEN`을 설정하고, 서버 id를 `.adw/config.yaml`의 `messenger.discord.guild_id`에 기록한다.
5. 채널(`adw-control`, `adw-org`, `adw-runs` 포럼, `adw-dept-*`)이 없으면 봇이 자동으로 생성한다.

## 3. 대상 프로젝트 준비
```bash
cd <project>
adw init                     # .adw/config.yaml, .adw/org/registry.yaml 생성
git add .adw && git commit -m "chore: add ADW configuration"
adw models check             # 모델 배정과 성능 서열 확인
```

### 실연동 사전 점검(권장)
- 실제 API 키로 짧은 지시 1건을 로컬에서 실행한다: `adw run "README에 한 줄 소개 추가" --local --timeout 900`
- 목적: Anthropic 요청 형태(top-level `cache_control`, fallbacks 베타, effort)가 실제 API에서 수락되는지 확인한다. 단위 테스트는 설치된 SDK의 메서드 시그니처로만 검증한다.

## 4. 실행
| 방법 | 명령 |
|---|---|
| 상시 대기 | `adw serve`로 실행한 뒤, Discord `#adw-control`에서 `/adw run base:main instruction:<지시>` |
| CLI에서 시작 | `adw run "<지시>" --base main`(지시도 Discord에 게시됨) |
| 로컬 개발 | `adw run "<지시>" --local`(콘솔 메신저, 개발용. 운영 경로에서는 사용하지 않는다) |
| 질문 응답 | `/adw answer text:<답변> [budget_usd:<추가 예산>] [run:<run id>]` (run을 생략하면 가장 최근 run의 열린 질문에 답한다. 재기동 후 이전 run에 답하려면 run을 지정한다.) |
| 현황 | `/adw status` 또는 `adw status <run> --export STATUS.md` |
| 취소 | `/adw cancel run:<run>` 또는 `adw cancel <run>` |
| 재개 | `adw serve` 실행 중: Discord `/adw resume run:<run id>`. `adw serve`가 실행 중이 아닐 때만 CLI `adw resume <run>`을 쓴다. 두 프로세스가 같은 run을 동시에 처리하면 메시지가 중복 처리된다. |
| 조직 조회 | `adw org show --ref adw/<run>/_base` |
| 모델 | `adw models list`, `adw models sync`, `adw models check` |
| 관리자 대시보드 | `adw dashboard`(관찰 전용, `adw serve`와 병행) 또는 `adw serve --dashboard` / `dashboard.enabled: true`(런타임 상태 포함). 7절 참고 |

## 5. 검증 방법과 결과
| 항목 | 명령 | 결과(2026-09-26) |
|---|---|---|
| 정적 검사 | `uv run ruff check src tests` | 통과 |
| 타입 검사 | `uv run pyright src` | 오류 2건, 모두 선택 extra `google-genai` 미설치(`gemini_provider.py`)에 의한 것 |
| 단위·통합 테스트 | `uv run pytest` | 122개 통과, 1개 skip(Claude Agent SDK 미설치 환경의 실호출 테스트) |
| E2E 시나리오 | `tests/integration/test_e2e_run.py` | 통과 |
| 성능 회귀 | `tests/unit/test_perf_regressions.py` | 타임아웃 뒤에도 출력하는 명령의 반환, 출력 상한, 단일 패스 상태 맵, 규칙 캐시, 스레드 파일 탐색 |
| 페이지(브라우저) 테스트 | `uv sync --extra browser && uv run playwright install chromium && uv run pytest tests/browser` | 6개 통과(2026-09-28). `playwright`가 없거나 브라우저를 열 수 없으면 skip. `ADW_TEST_CHROMIUM`으로 기존 Chromium 지정 가능 |

- CI: `.github/workflows/ci.yml`이 `dev`/`main` push와 PR마다 Python 3.11·3.12에서 위 정적 검사와 테스트를 실행한다. 의존성은 `uv.lock`으로 고정한다(`uv sync --frozen --extra dev`).

E2E 시나리오는 스크립트 모델, InMemory 메신저, 실제 git 저장소, bare 원격 저장소, PR 모의 객체를 사용하며 다음을 검증한다.
- HR의 Department 생성 제안에 대해 Director가 FEEDBACK 후 APPROVE하고, 레지스트리가 커밋되는지
- 계획 FEEDBACK, Worker FEEDBACK과 REJECT, 충돌 해결 과제
- 병합 순서(Worker → Team → Department → 작업용)와 QA가 Develop 병합 이후에 시작하는지
- Director FEEDBACK의 하향 전파
- 파일 쓰기를 Worker만 했는지
- 모든 메시지가 메신저를 경유하고 ack되었는지
- push와 PR 생성
- 중단 후 새 Runtime의 재개, 예산 정지와 재개

## 6. 이 환경에서 검증하지 못한 항목
- 실제 LLM 호출: 이 개발 환경에는 LLM API 키가 없다. Anthropic 어댑터는 요청 형태(fallbacks 베타, effort, 강제 tool_choice 미사용, refusal 처리)를 모의 클라이언트로 검증했다.
- 실제 Discord 연동: 이 개발 환경에서는 discord.com으로 나가는 연결이 차단되어 있다. 채널 라우팅 규칙과 봉투 인코딩은 단위 테스트로 검증했다. 실연동은 위 2~4절 절차로 확인해야 한다.
- Gemini 어댑터: 실 API로 검증하지 않았다.

## 7. 관리자 대시보드
로컬 웹 페이지 한 장으로 run·조직·모델·설정·런타임 상태를 확인하고, slash command와 같은 조치(run 시작, 질문 답변, 취소, 재전달)를 한다. 구현은 `src/adw/dashboard/`(aiohttp; discord.py의 의존성이라 추가 설치가 없다)와 `src/adw/resources/dashboard.html`(외부 자원 없는 단일 파일)이다.

| 실행 방법 | 데이터 원천 | 용도 |
|---|---|---|
| `adw dashboard [--host] [--port]` | Discord 이력(관찰 전용 연결) + git | `adw serve`가 다른 프로세스나 다른 기기에서 실행 중일 때. LLM 키가 필요 없다. 에이전트는 실행하지 않으므로 "미처리 메시지 재전달"은 불가하다(`/adw resume` 사용). 관찰 전용 연결은 `/adw` slash command를 등록하지 않으므로(같은 봇 토큰의 두 게이트웨이 세션이 같은 인터랙션을 받는다) 명령은 `adw serve`만 응답한다 |
| `adw serve --dashboard` 또는 `dashboard.enabled: true` | 위와 같음 + 이 프로세스의 메일박스·처리 중 메시지·오류·사용량 한도 정지 상태 | 상시 운영 |
| `adw run "<지시>" --dashboard [--local]` | run이 끝날 때까지 | 개발·시연 |

기본 주소는 `http://127.0.0.1:8765/`이다. 화면은 개요(run 통계, 런타임 상태, 새 run 시작, run 목록), 실행(작업 항목 트리, 에이전트별 사용량, 열린 질문과 답변 폼, 에스컬레이션·오류, 메시지 타임라인, 브랜치·worktree, 상태 문서, run의 조직), 조직(레지스트리 트리와 변경 이력), 모델(카탈로그와 키 유무), 설정(비밀값 제외)으로 구성되며 5초마다 갱신된다.

동작 원리: 대시보드는 run 목록의 짧은 캐시와 개요 행 캐시(메시지 수·마지막 메시지 id가 같으면 재계산하지 않음) 외에 자체 상태를 갖지 않는다. 작업 항목 상태는 이력을 한 번 훑어 계산하므로(`RunView.latest_states`) 5,000개 메시지의 run 5개에서 개요 응답이 약 1.8초에서 0.16초로 줄었다(성능 감사 2026-09-30). run 목록(`list_runs`, Discord에서는 runs 포럼의 아카이브 스레드까지 읽는 REST 호출)은 30초 동안 캐시하고 "목록 새로고침" 버튼(`POST /api/runs/refresh`, JSON 본문 필요)으로 강제 갱신하되 5초에 한 번을 넘지 않는다. run 목록은 GET 요청으로 강제 갱신할 수 없고, 존재하지 않는 run id는 길드 전체 스캔(`load_run`) 전에 404로 거부한다. 다만 이 프로세스가 아직 적재하지 않은 실제 run의 상세 조회(`GET /api/runs/<run>`)는 그 run의 이력을 처음 한 번 내려받으므로, 브라우저가 다른 사이트에서 보낸 요청임을 표시한 `/api/` 요청(`Sec-Fetch-Site: cross-site`·`same-site`. `no-cors` GET에는 `Origin` 헤더가 없어 이 값으로만 구분할 수 있다)은 403으로 거부한다. 대시보드 페이지 자신의 요청은 `same-origin`이고, curl처럼 이 헤더가 없는 클라이언트는 그대로 동작한다(출처: https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Sec-Fetch-Site ). 모든 화면은 요청 시점에 메신저 이력(`RunView`)·레지스트리·카탈로그에서 도출하고, 조치는 `Runtime.start_run/answer/cancel`을 호출해 메신저에 게시한다. 따라서 Discord의 `/adw` 명령과 결과가 같고, 이력에도 같은 형태로 남는다(요청자는 `dashboard`로 기록된다). Discord에서는 `adw dashboard`가 열지 않은 run의 상태를 알 수 없으므로 run 목록에 "미로드"로 표시되고, 상세를 열면 그때 이력을 내려받는다.

보안: 인증이 없다. 기본값인 루프백 주소에서만 쓴다. `Host` 헤더가 루프백 이름·바인드 주소·`dashboard.allowed_hosts` 중 어느 것도 아닌 요청(DNS rebinding)은 421로 거부하고, 조치 요청은 JSON 본문을 요구해 다른 사이트의 폼 전송(CSRF)을 막는다. 네트워크에 노출하려면 `host: 0.0.0.0`과 함께 브라우저가 접속에 쓰는 주소를 `allowed_hosts`에 적어야 하며(없으면 시작을 거부), 이때 시작 로그에 경고가 남는다. 네트워크에 노출된 대시보드는 조회 전용이다: run 시작·답변·취소·재전달·목록 새로고침은 `dashboard.token_env`(기본 `ADW_DASHBOARD_TOKEN`) 변수의 값을 `X-ADW-Token` 헤더로 보내야 받고(변수가 없으면 403), 페이지는 처음 거부될 때 토큰을 한 번 묻는다. 설정·비밀값 쓰기는 토큰이 있어도 거부한다(08 문서 4절). 응답에는 API 키·토큰이 포함되지 않는다(환경 변수 이름과 유무만 표시).

## 8. 데스크톱 프로그램(단일 실행 파일)
2026-09-27 사용자 요청: "GUI 프로그램 형태로 실행 가능하게 빌드, 한 파일만 실행하면 모든 구동 절차가 진행되고 추가 설치가 없을 것", "모든 설정값(API KEY 포함)을 프로그램 대시보드에서 관리할 것".

### 구성
| 구성 요소 | 파일 | 역할 |
|---|---|---|
| 진입점 | `src/adw/desktop/app.py`(`adw desktop`, `adw-desktop`, 실행 파일) | 루프백 주소에 대시보드 서버를 띄우고 pywebview 창(`desktop` extra, 출처 R16)을 연다. 창을 열 수 없으면(extra 미설치, Linux에 GTK/Qt 바인딩 없음, `--browser`) 시스템 브라우저를 연다. asyncio 루프(HTTP 서버, Discord 클라이언트, 에이전트)는 백그라운드 스레드에서 돌고 GUI는 메인 스레드를 쓴다. 창을 닫으면 런타임과 서버를 정지한다 |
| 앱 컨트롤러 | `src/adw/desktop/controller.py` | 프로젝트 선택(`git` 저장소 루트 검증, `.adw/config.yaml`·레지스트리가 없으면 `adw init`과 같은 초기화), 런타임 시작·중지·재시작(프로세스 안에서 `build_runtime`), 폴더 탐색, 상태 보고. 마지막 프로젝트와 실행 방식은 `$ADW_HOME/desktop.json`에 남겨 다음 실행 때 자동으로 시작한다 |
| 앱 패널·설정 화면 | `src/adw/resources/dashboard.html`, `dashboard/server.py`의 `/api/app/*`, `/api/settings`, `/api/secrets` | 개요 화면 상단의 '프로그램' 패널(프로젝트 폴더, 실행 방식, 시작/중지/재시작, 오류)과 설정 화면(설정 폼, API 키·토큰). 런타임이 없는 동안 run·조직·모델 API는 409를 돌려주고 페이지는 패널만 보여 준다 |
| 빌드 | `scripts/build_desktop.py`, `scripts/adw_desktop_entry.py` | PyInstaller one-file 빌드(출처 R15). ADW 전체 모듈(`--collect-submodules adw`: 프로바이더와 처리기는 지연 임포트)과 패키지 데이터(`--collect-data adw`: `resources/*.yaml`, `dashboard.html`, `agents/prompts/*.md`), pywebview가 설치되어 있으면 그 라이브러리(`--collect-all webview`)를 담는다. Windows·macOS에서 pywebview가 있으면 콘솔 창 없이(`--windowed`) 만든다 |

### 실행 방식
| 방식 | 명령 | 조건 |
|---|---|---|
| 개발 환경 | `uv sync --extra desktop && uv run adw desktop [--project <repo>] [--port 8765] [--browser]` | Python 3.11+, uv |
| 단일 실행 파일 | `uv sync --extra desktop --extra build && uv run python scripts/build_desktop.py` → `dist/adw-desktop`(Windows: `adw-desktop.exe`) 실행 | 빌드한 운영체제·아키텍처에서만 실행된다. Python 설치가 필요 없다 |

첫 실행 절차(모두 화면에서): ① 프로젝트 폴더 선택(창에서는 OS 폴더 대화상자, 브라우저에서는 페이지의 폴더 탐색기) → `.adw/config.yaml`과 조직 레지스트리 생성 ② 설정 화면에서 Discord 서버 id·채널 이름·프로바이더 입력 후 저장 ③ 같은 화면의 'API 키·토큰'에 봇 토큰과 LLM 키 저장 ④ 앱 패널에서 런타임 시작(에이전트 실행 또는 관찰 전용). 이후 실행부터는 마지막 프로젝트로 자동 시작한다. 포트 8765가 사용 중이면 빈 포트를 고른다.

### 검증(이 환경, Linux x86_64, 2026-09-27)
- `uv run python scripts/build_desktop.py`로 `dist/adw-desktop`(약 37 MB) 생성.
- 실행 파일을 `--browser --no-open --project <새 git 저장소>`로 실행: `GET /api/app/status`가 `frozen: true`를 보고하고, 페이지가 제공되며, 번들 안의 `adw.example.yaml`로 `.adw/config.yaml`과 레지스트리가 만들어졌다. `POST /api/secrets`가 `~/.adw/secrets.yaml`을 0600으로 만들었고, `POST /api/app/runtime/start`(관찰 전용)는 Discord 로그인 단계까지 진행해 토큰 오류를 앱 패널의 상태로 보고했다(프로세스는 계속 동작).
- 헤드리스 Chromium(playwright) 페이지 테스트 `tests/browser/test_desktop_page.py`: 프로젝트 미선택 화면 → 폴더 탐색기로 저장소 선택·초기화 → 설정 폼 편집(서버 id 18자리, 예산, 전략, 검증 명령, 프로바이더 추가) 저장과 재조회 일치 → 잘못된 값의 400과 항목별 오류 표시 → 비밀값 저장(응답과 페이지에 값이 없음, 마지막 4자만) → 런타임 시작(InMemory 메신저)·중지, 그리고 프로젝트 전환 시 저장하지 않은 편집이 다음 프로젝트로 넘어가지 않는 회귀 테스트. run 화면(답변 초안의 run·질문별 보존, 늦게 도착한 상세 응답, 전환 중 답변 폼 부재, 다음 질문의 빈 폼)은 `tests/browser/test_run_page.py`.
- 단위 테스트: `tests/unit/test_desktop.py`, `tests/unit/test_secrets.py`.

### 검증하지 못한 항목과 제약
- Windows·macOS 빌드와 pywebview 창은 이 환경(Linux, GUI 없음)에서 실행할 수 없어 검증하지 못했다. PyInstaller는 실행 중인 OS용 파일만 만들므로 Windows용은 Windows에서, macOS용은 macOS에서 빌드해야 한다(출처 R15). Windows 창은 WebView2 런타임(Windows 11 기본 포함, Windows 10은 Edge와 함께 설치됨)을 쓰고 macOS는 시스템 WebKit을 쓴다(출처 R16). 이 조건이 충족되지 않는 경우의 동작은 모릅니다.
- 실행 파일에 코드 서명이 없다. Windows SmartScreen과 macOS Gatekeeper가 경고를 표시할 수 있다.
- Linux 실행 파일은 GTK 또는 Qt Python 바인딩이 없는 기기에서 시스템 브라우저를 연다(대시보드 기능은 같다).
- `claude_code` 프로바이더(구독 로그인)는 실행 파일 밖의 `claude` CLI가 필요하다. Docker 샌드박스도 마찬가지로 Docker 설치가 필요하다.
- 비밀값 파일은 평문이다(08 문서 4절).

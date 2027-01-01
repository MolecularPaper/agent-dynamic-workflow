# Agent Dynamic Workflow (ADW)

AI 에이전트 조직(Director → Division → Department → Team)이 대상 git 저장소에서 작업을 동적으로 계획·수행·검증하고, 결과를 Pull Request로 제출하는 시스템이다.
기획서는 [`docs/spec/requirements.md`](docs/spec/requirements.md)에 있다.

## 특징

- 메신저 단일 통신: 모든 에이전트는 메신저 메시지(Discord 또는 메시지 이력 파일)로만 소통한다.
  별도 DB 없이 메신저 이력과 git에서 상태를 도출하고, 중단된 run은 이력만으로 재개한다(재시작 시 자동).
- 무인 운영: `messenger.type: file`은 run별 JSONL 이력 파일을 남기고 git 원격에 미러링하여 컨테이너가 교체되어도 run이 이어진다.
  사용량 한도와 일시 오류는 프로바이더별로 정지·자동 재개되어 한 프로바이더의 한도가 전체를 멈추지 않으며, 모든 턴과 도구 호출은 트레이스 파일로 남는다([복구 문서](docs/design/06-recovery.md), [운영 문서 9절](docs/design/09-operations.md)).
- 동적 조직
  - HR이 Department와 Division을 생성하거나 통폐합하고, Director가 이를 승인한다.
  - Manager와 Leader가 Team과 Worker 생성을 제안하고, HR이 승인한다.
- 모델 정책
  - Management(Director, Division, HR)는 Claude로만 실행한다.
  - 하위 계층은 요구사항에 따라 가용 프로바이더(Anthropic, OpenAI 호환, Gemini)의 모델을 자동으로 선택한다.
  - 성능 서열 Management > Department > Team을 강제한다.
  - 기본 카탈로그는 Anthropic, OpenAI, Gemini, Antigravity 모델의 가격, 종합 점수, 분야 점수(코딩, 문서 작성, 창의성, 응답 속도)를 등록한다.
    코드와 문서 작업에 배정할 모델을 선택할 때는 해당 분야 점수로 후보의 순위를 정한다.
- Git 계층 브랜치
  - 브랜치 구조: 작업용 → Department → Team → Worker
  - 통합 브랜치는 `git merge-tree` 기반으로 worktree 없이 병합한다.
  - 충돌은 Worker가 해결한다.
- 데스크톱 프로그램: ADW는 데스크톱 프로그램 `adw-desktop`(또는 PyInstaller로 만든 단일 실행 파일)으로만 실행한다.
  프로그램은 관리자 대시보드를 창으로 띄우고, 프로젝트 선택·설정·API 키 입력·런타임 시작을 모두 화면에서 처리한다.
  명령줄 인터페이스(`adw` 명령)는 삭제했으며, 명령별 대체 방법은 [운영 문서 4절](docs/design/09-operations.md)에 있다.
  실행 파일은 Python 설치를 요구하지 않는다(호스트의 `git`은 필요하며, Claude Code 로그인과 Docker 샌드박스는 각각 `claude` CLI(실행 파일은 `claude-code` extra를 포함해 빌드한 것이어야 한다)와 Docker가 필요하다. [운영 문서 1절·8절](docs/design/09-operations.md)).
- 관리자 대시보드: 데스크톱 프로그램이 제공하는 로컬 웹 페이지(기본 `http://127.0.0.1:8765/`)에서 run 현황·진행도·작업 항목·비용·조직·모델을 보고, run 시작·질문 답변·취소와 run 목록 숨기기·삭제를 할 수 있다.
  run 시작·질문 답변·취소는 slash command와 같은 메신저 메시지로 게시된다.
  지시사항과 답변은 Markdown으로 작성하며, 입력란의 '미리보기' 탭과 run 상세의 '지시사항' 탭에서 서식이 적용된 모양을 확인한다.
  모델 화면에서는 모델 배정 점검과 프로바이더 모델 동기화를 실행한다.
  원인이 ADW 밖에 있는 문제(Claude Code의 버전과 로그인, Discord 설정, 커밋이 없는 저장소)로 런타임이 시작하지 못하거나 run이 멈추면 화면에 원인과 조치 버튼을 표시한다.
  운영자가 조치를 선택하면 프로그램이 `claude update` 실행, Discord 봇의 권한 켜기, 첫 커밋 생성, 멈춘 작업의 재시도를 대신 수행한다([운영 문서 7절](docs/design/09-operations.md), [복구 문서 6절](docs/design/06-recovery.md)).
  설정(`.adw/config.yaml`)과 API 키·토큰도 같은 화면에서 관리한다.
  설정 화면은 왼쪽 메뉴로 항목을 나누어 표시하며, 검색란에서 레이블이나 설정 경로로 항목을 찾을 수 있다.
  화면은 한국어와 영어로 표시하며, 설정 화면의 '언어'에서 선택한 언어가 바로 적용된다.
  언어를 선택한 적이 없으면 컴퓨터의 로케일에 따라 언어를 선택하고, 로케일의 언어가 한국어나 영어가 아니면 영어로 표시한다.
  실행, 조직, 모델 메뉴는 런타임이 실행 중일 때만 표시한다([운영 문서 7절](docs/design/09-operations.md)).
  업데이트 화면은 모든 버전의 업데이트 이력을 표시한다.
  사이드바에 버전을, 본문에 그 버전의 변경 내용을 표시한다.
  GitHub의 Desktop build 워크플로가 실행 중인 프로그램보다 새 빌드를 만들면 메뉴의 '업데이트' 옆에 '새 빌드'를 표시한다.
  운영자가 업데이트 화면에서 '업데이트'를 누르면 프로그램을 종료하지 않고 새 빌드로 교체한다.
  대시보드의 주소는 그대로이고, 끝나지 않은 run은 새 프로세스가 재개한다.
  에이전트 실행 방식의 런타임이 실행 중이면 업데이트의 시작과 결과를 Discord의 `#adw-control` 채널에 알린다.
  새 빌드의 조회와 다운로드에는 GitHub 토큰이 필요하다.
  'API 키·토큰'의 `ADW_UPDATE_TOKEN`을 사용하고, 없으면 `GITHUB_TOKEN`을 사용한다.
  프로그램 업데이트는 워크플로가 만든 실행 파일에서만 동작한다.
  소스에서 실행한 프로그램은 업데이트 이력만 표시한다.
  자세한 내용은 [운영 문서 8절](docs/design/09-operations.md)의 '프로그램 업데이트'에 있다.
  대시보드는 인증이 없으므로 루프백 주소(`127.0.0.1`)에서만 제공한다.
- 안전장치
  - 파일 쓰기는 Worker만 할 수 있고, 자기 worktree 샌드박스로 제한된다.
  - 명령은 허용 목록 방식으로만 실행된다.
  - 검토 루프에 한도를 두고, 초과하면 에스컬레이션한다(한도를 0으로 지정하면 적용하지 않는다).
  - 모든 작업지시가 승인되면 Director가 정한 테스트·린트 명령으로 결과를 검증하고, 실패하면 수정을 지시한다([워크플로 문서 7절](docs/design/03-workflow.md)).
  - 예산에 도달하면 run을 일시정지한다(Claude Code 로그인, Codex 로그인, Antigravity 로그인으로 사용한 비용은 예산에 집계하지 않는다).

## 빠른 시작

1. 사전 요구사항: Python 3.11 이상, git 2.38 이상, [uv](https://docs.astral.sh/uv/).
   선택: Docker(샌드박스), `claude` CLI(Claude Code 로그인), `codex` CLI(Codex 로그인), `agy` CLI(Antigravity 로그인).
   자세한 표는 [운영 문서 1절](docs/design/09-operations.md)에 있다.
2. Discord 봇 준비: 애플리케이션·봇 생성, MESSAGE_CONTENT intent, 서버 초대, 서버 ID 확인.
   절차는 [운영 문서 2절](docs/design/09-operations.md)을 따른다.
   Discord 서버 하나에서 여러 프로젝트를 실행할 수 있으며, 채널은 프로젝트마다 하나씩 두는 카테고리 안에 만든다.
3. 설치와 실행
   ```bash
   cd <adw-repo> && uv sync --extra desktop            # 창 표시(pywebview). 없으면 시스템 브라우저를 연다
   uv run adw-desktop --project <target-project>       # --project를 생략하면 화면에서 폴더를 선택한다
   ```
   프로젝트를 열면 프로그램이 `.adw/config.yaml`과 `.adw/org/registry.yaml`을 생성한다(이미 있으면 그대로 둔다).
   run이 진행되는 동안 에이전트의 작업 폴더(worktree)는 프로젝트 폴더의 `.adw/worktree`에 생성되며, git 추적에서 제외된다([Git 전략 문서 2절](docs/design/05-git-strategy.md)).
   설정 화면의 '메신저' 메뉴에서 `messenger.discord.guild_id`에 서버 ID를 입력하고 저장한다.
4. API 키·토큰: 환경 변수(`ANTHROPIC_API_KEY`, `DISCORD_BOT_TOKEN`, `GITHUB_TOKEN` 또는 `GITLAB_TOKEN`)로 두거나, 설정 화면의 'API 키·토큰'에 저장한다([설정 문서 3절·4절](docs/design/08-configuration.md)).
   키는 채팅이나 설정 파일에 쓰지 않는다.
5. 런타임 시작과 run 시작: 화면 상단 막대에서 실행 방식을 선택하고 '시작'을 눌러 런타임을 시작한다.
   모델 화면의 '모델 배정 점검'으로 모델 배정과 성능 서열을 확인한다.
   run은 Discord에서 프로젝트 카테고리의 `#adw-control`에 입력하는 `/adw run base:main instruction:"..."` 또는 실행 화면의 '새 run'으로 시작한다.
   '새 run' 팝업에서는 기준 브랜치를 저장소의 브랜치 목록에서 선택한다.
6. 재개·취소·예산: [운영 문서 4절·7절](docs/design/09-operations.md).

### 실행 옵션과 단일 실행 파일

```bash
uv run adw-desktop --port 9000 --browser --no-open   # 포트 지정, 창 대신 브라우저 사용, 브라우저를 열지 않고 URL만 출력
uv sync --extra desktop --extra build && uv run python -m src.desktop.build   # dist/adw-desktop 단일 실행 파일
```
실행 파일은 빌드한 운영체제와 CPU 아키텍처에서만 동작한다(Windows용은 Windows에서, macOS용은 macOS에서, ARM64용은 ARM64 기기에서 빌드).
옵션의 설명과 빌드 절차는 [운영 문서 8절](docs/design/09-operations.md)에 있다.

Claude를 API 키 대신 Claude Code 로그인(Pro/Max 구독)으로 실행하려면 `uv sync --extra claude-code`로 설치하고(extras 목록은 [운영 문서 1절](docs/design/09-operations.md)), 대상 프로젝트의 `.adw/config.yaml`에 `models.providers.anthropic.kind: claude_code`를 설정한다.
이 경우 `ANTHROPIC_API_KEY`는 필요 없다.
자세한 내용은 [설정 문서 5절](docs/design/08-configuration.md)을 본다.

Codex CLI의 모델을 API 키 대신 Codex 로그인(ChatGPT 요금제)으로 실행할 수 있다.
Codex CLI를 설치하고 `codex login`으로 로그인한다.
대상 프로젝트의 `.adw/config.yaml`에서 `models.providers`에 `kind: codex`인 프로바이더를 추가한다.
추가로 설치할 extra는 없다.
모델은 설정의 모델 화면에서 '프로바이더 모델 동기화'로 카탈로그에 추가한다.
기본 카탈로그에 있는 OpenAI 모델은 가격과 점수를 입력하지 않아도 배정된다.
기본 카탈로그에 없는 모델은 카탈로그에 점수와 가격을 입력해야 배정된다.
Codex의 모델은 Department 계층과 Team 계층에만 배정된다.
관리 역할은 Claude만 사용하기 때문이다.
자세한 내용은 [설정 문서 6절](docs/design/08-configuration.md)에 있다.

Antigravity CLI의 모델을 API 키 대신 Antigravity 로그인(Google 계정의 요금제)으로 실행할 수 있다.
Antigravity CLI를 설치하고 `agy login`으로 로그인한다.
대상 프로젝트의 `.adw/config.yaml`에서 `models.providers`에 `kind: antigravity`인 프로바이더를 추가한다.
추가로 설치할 extra는 없다.
프로바이더 이름을 `antigravity`로 정하면 기본 카탈로그에 있는 Antigravity 모델 8개가 동기화를 실행하지 않아도 배정된다.
프로바이더 이름이 다르거나 기본 카탈로그에 없는 모델을 사용하려면 설정의 모델 화면에서 '프로바이더 모델 동기화'로 카탈로그에 추가한다.
기본 카탈로그에 없는 모델은 카탈로그에 점수와 가격을 입력해야 배정된다.
Antigravity의 모델은 Department 계층과 Team 계층에만 배정된다.
관리 역할은 Claude만 사용하기 때문이다.
사용량은 요금제의 주간 한도에서 차감되며 run 하나가 주간 한도를 모두 사용할 수 있다.
자세한 내용은 [설정 문서 7절](docs/design/08-configuration.md)에 있다.

## 문서

- [설계 개요](docs/design/00-overview.md): 조직, 메신저 프로토콜, 워크플로, 런타임, Git, 재개, 보안·비용, 설정, 운영
- [기획서](docs/spec/requirements.md): ADW의 최초 요구사항

## 개발

```bash
uv sync --extra dev
uv run ruff check src tests
uv run pytest
```

대시보드 페이지의 JavaScript는 `tests/browser`가 실제 Chromium으로 검사한다(`playwright` 미설치 시 skip).
```bash
uv sync --extra dev --extra browser
uv run playwright install chromium
uv run pytest tests/browser
```
이미 설치된 Chromium을 쓰려면 `ADW_TEST_CHROMIUM=/path/to/chrome`을 지정한다.
린트와 테스트를 실행하는 CI 워크플로는 없으므로 위 명령은 로컬에서 실행한다.
`.github/workflows/desktop-build.yml`이 Windows·macOS·Linux(x64, ARM64) 실행 파일을 빌드한다(수동 실행 또는 `v*` 태그).
수동으로 실행할 때는 빌드 타입을 사용자 배포용인 Release와 디버거를 포함하는 Debug 중에서 선택한다([운영 문서 8절](docs/design/09-operations.md)).
워크플로는 실행 파일에 빌드 번호(워크플로의 실행 번호), 브랜치, 커밋, 업데이트 이력을 기록한다.
워크플로는 실행 파일을 아티팩트 `adw-desktop-<대상>`으로 올린다.
대상은 `windows-x64`, `macos-arm64`, `linux-x64`, `linux-arm64`이고 Debug 빌드는 이름 끝에 `-debug`가 붙는다.
실행 중인 프로그램이 이 이름으로 새 빌드를 찾으므로, 아티팩트의 이름을 변경하면 이미 사용 중인 프로그램이 새 빌드를 찾지 못한다.

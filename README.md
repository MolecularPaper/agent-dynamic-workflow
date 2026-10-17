# Agent Dynamic Workflow (ADW)

AI 에이전트 조직(Director → Division → Department → Team)이 대상 git 저장소에서 작업을 **동적으로 계획·수행·검증**하고, 결과를 Pull Request로 제출하는 시스템이다. 기획서는 [`docs/Agent_Workflow.md`](docs/Agent_Workflow.md)에 있다.

## 특징
- **메신저 단일 통신**: 모든 에이전트는 메신저 메시지(Discord 또는 파일 원장)로만 소통한다. 별도 DB 없이 메신저 이력과 git에서 상태를 도출하고, 중단된 run은 이력만으로 재개한다(재시작 시 자동).
- **무인 운영**: `messenger.type: file`은 run별 JSONL 원장을 남기고 git 원격에 미러링하여 컨테이너가 교체되어도 run이 이어진다. 사용량 한도와 일시 오류는 프로바이더별로 정지·자동 재개되어 한 프로바이더의 한도가 전체를 멈추지 않으며, 모든 턴과 도구 호출은 트레이스 파일로 남는다([복구 문서](docs/design/06-recovery.md), [운영 문서 9절](docs/design/09-operations.md)).
- **동적 조직**
  - HR이 Department와 Division을 생성하거나 통폐합하고, Director가 이를 승인한다.
  - Manager와 Leader가 Team과 Worker 생성을 제안하고, HR이 승인한다.
- **모델 정책**
  - Management(Director, Division, HR)는 Claude로만 실행한다.
  - 하위 계층은 요구사항에 따라 가용 프로바이더(Anthropic, OpenAI 호환, Gemini)의 모델을 자동으로 선택한다.
  - 성능 서열 Management > Department > Team을 강제한다.
- **Git 계층 브랜치**
  - 브랜치 구조: 작업용 → Department → Team → Worker
  - 통합 브랜치는 `git merge-tree` 기반으로 worktree 없이 병합한다.
  - 충돌은 Worker가 해결한다.
- **관리자 대시보드**: `adw dashboard`로 로컬 웹 페이지(기본 `http://127.0.0.1:8765/`)에서 run 현황·작업 항목·비용·조직·모델을 보고, run 시작·질문 답변·취소를 할 수 있다. 조치는 slash command와 같은 메신저 메시지로 게시된다. 설정(`.adw/config.yaml`)과 API 키·토큰도 같은 화면에서 관리한다.
- **데스크톱 프로그램**: `adw desktop`(또는 PyInstaller로 만든 단일 실행 파일)은 대시보드를 창으로 띄우고, 프로젝트 선택·설정·API 키 입력·런타임 시작을 모두 화면에서 처리한다. 실행 파일은 Python 설치를 요구하지 않는다(호스트의 `git`은 필요하며, Claude Code 로그인과 Docker 샌드박스는 각각 `claude` CLI(실행 파일은 `claude-code` extra를 포함해 빌드한 것이어야 한다)와 Docker가 필요하다. [운영 문서 1절·8절](docs/design/09-operations.md)).
- **안전장치**
  - 파일 쓰기는 Worker만 할 수 있고, 자기 worktree 샌드박스로 제한된다.
  - 명령은 허용목록 방식으로만 실행된다.
  - 검토 루프에 한도를 두고, 초과하면 에스컬레이션한다.
  - 예산에 도달하면 run을 일시정지한다.

## 빠른 시작
1. **사전 요구사항**: Python 3.11 이상, git 2.38 이상, [uv](https://docs.astral.sh/uv/). 선택: Docker(샌드박스), `claude` CLI(Claude Code 로그인). 자세한 표는 [운영 문서 1절](docs/design/09-operations.md)에 있다.
2. **Discord 봇 준비**: 애플리케이션·봇 생성, MESSAGE_CONTENT intent, 서버 초대, 서버 id 확인. 절차는 [운영 문서 2절](docs/design/09-operations.md)을 따른다. Discord 서버 하나에는 ADW 프로젝트 하나만 둔다.
3. **설치와 초기화**
   ```bash
   cd <adw-repo> && uv sync && uv tool install -e .     # 이후 어느 디렉터리에서나 `adw` 사용
   cd <target-project> && adw init                       # .adw/config.yaml, .adw/org/registry.yaml 생성
   ```
   `.adw/config.yaml`의 `messenger.discord.guild_id`에 서버 id를 적는다(데스크톱 앱의 설정 화면에서도 가능).
4. **API 키·토큰**: 환경 변수(`ANTHROPIC_API_KEY`, `DISCORD_BOT_TOKEN`, `GITHUB_TOKEN` 또는 `GITLAB_TOKEN`)로 두거나, 데스크톱 앱·대시보드의 'API 키·토큰' 화면에 저장한다([설정 문서 3절·4절](docs/design/08-configuration.md)). 키는 채팅이나 설정 파일에 쓰지 않는다.
5. **실행**
   ```bash
   adw models check   # 모델 배정과 성능 서열 확인
   adw serve          # Discord #adw-control 에서 /adw run base:main instruction:"..."
   adw dashboard      # 다른 터미널에서: 관리자 대시보드 http://127.0.0.1:8765/
   ```
6. **재개·취소·예산·대시보드 토큰**: [운영 문서 4절·7절](docs/design/09-operations.md).

### 데스크톱 프로그램
```bash
uv sync --extra desktop            # 창 표시(pywebview). 없으면 시스템 브라우저를 연다
uv run adw desktop                 # 프로젝트 폴더 선택 → 설정·API 키 입력 → 런타임 시작, 모두 화면에서
uv sync --extra desktop --extra build && uv run python scripts/build_desktop.py   # dist/adw-desktop 단일 실행 파일
```
실행 파일은 빌드한 운영체제에서만 동작한다(Windows용은 Windows에서, macOS용은 macOS에서 빌드). 자세한 내용은 [운영 문서 8절](docs/design/09-operations.md)을 본다.

Claude를 API 키 대신 Claude Code 로그인(Pro/Max 구독)으로 실행하려면 `uv sync --extra claude-code`로 설치하고(extras 목록은 [운영 문서 1절](docs/design/09-operations.md)), 대상 프로젝트의 `.adw/config.yaml`에 `models.providers.anthropic.kind: claude_code`를 설정한다. 이 경우 `ANTHROPIC_API_KEY`는 필요 없다. 자세한 내용은 [설정 문서 4절](docs/design/08-configuration.md)을 본다.

## 문서
- [설계 개요](docs/design/00-overview.md): 조직, 메신저 프로토콜, 워크플로우, 런타임, Git, 재개, 보안·비용, 설정, 운영
- [기능 완성도 점검표](docs/design/10-completeness.md)(4절: 후속 과제), [출처](docs/design/references.md), [확인 필요 항목과 결정 기록](docs/design/open-questions.md)
- `docs/ops/`는 개발 세션의 운영 기록(응답 가능 시간대, 예약 점검)이며 ADW 운영 문서가 아니다. 운영 절차는 [09-operations](docs/design/09-operations.md)에 있다.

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
이미 설치된 Chromium을 쓰려면 `ADW_TEST_CHROMIUM=/path/to/chrome`을 지정한다. CI(`.github/workflows/ci.yml`의 `browser` job)도 같은 테스트를 실행하고, `desktop-build.yml`이 Windows·macOS·Linux 실행 파일을 빌드한다(수동 실행 또는 `v*` 태그).

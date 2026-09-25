# Agent Dynamic Workflow (ADW)

AI 에이전트 조직(Director → Division → Department → Team)이 대상 git 저장소에서 작업을 **동적으로 계획·수행·검증**하고, 결과를 Pull Request로 제출하는 시스템이다. 기획서는 [`docs/Agent_Workflow.md`](docs/Agent_Workflow.md)에 있다.

## 특징
- **메신저 단일 통신**: 모든 에이전트는 Discord 메시지로만 소통한다. 별도 DB 없이 메신저 이력과 git에서 상태를 도출하고, 중단된 run은 이력만으로 재개한다.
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
- **안전장치**
  - 파일 쓰기는 Worker만 할 수 있고, 자기 worktree 샌드박스로 제한된다.
  - 명령은 허용목록 방식으로만 실행된다.
  - 검토 루프에 한도를 두고, 초과하면 에스컬레이션한다.
  - 예산에 도달하면 run을 일시정지한다.

## 빠른 시작
```bash
uv sync
cd <target-project> && uv run --project <adw-repo> adw init
export ANTHROPIC_API_KEY=... DISCORD_BOT_TOKEN=... GITHUB_TOKEN=...   # GitLab: GITLAB_TOKEN=...
adw models check
adw serve        # Discord #adw-control 에서 /adw run base:main instruction:"..."
```

Claude를 API 키 대신 Claude Code 로그인(Pro/Max 구독)으로 실행하려면 `uv sync --extra claude-code`로 설치하고, 대상 프로젝트의 `.adw/config.yaml`에 `models.providers.anthropic.kind: claude_code`를 설정한다. 이 경우 `ANTHROPIC_API_KEY`는 필요 없다. 자세한 내용은 [설정 문서 4절](docs/design/08-configuration.md)을 본다.

## 문서
- [설계 개요](docs/design/00-overview.md): 조직, 메신저 프로토콜, 워크플로우, 런타임, Git, 재개, 보안·비용, 설정, 운영
- [출처](docs/design/references.md), [확인 필요 항목](docs/design/open-questions.md)

## 개발
```bash
uv sync --extra dev
uv run ruff check src tests
uv run pytest
```

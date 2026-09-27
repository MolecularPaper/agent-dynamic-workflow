# 08. 설정

## 1. 파일
| 파일 | 위치 | 용도 |
|---|---|---|
| `.adw/config.yaml` | 대상 프로젝트(커밋) | 프로젝트 설정. 예시: `src/adw/resources/adw.example.yaml`(`adw init`이 복사) |
| `.adw/org/registry.yaml` | 대상 프로젝트(커밋) | 조직 레지스트리 |
| `.adw/models.yaml` | 대상 프로젝트(선택) | 추가 모델 카탈로그(`adw models sync` 결과 + 운영자 점수) |
| `AGENTS.md`, `.adw/rules/` | 대상 프로젝트(선택) | 프로젝트 규칙. 모든 에이전트 프롬프트에 주입(`rules.paths`) |

## 2. 주요 항목(`src/adw/config.py`)
| 키 | 기본값 | 설명 |
|---|---|---|
| `messenger.discord.guild_id` | 없음(필수) | Discord 서버 id |
| `messenger.discord.token_env` | `DISCORD_BOT_TOKEN` | 봇 토큰 환경 변수 |
| `models.management_model` | `claude-opus-5-5` | Management 모델(Anthropic 모델만 허용) |
| `models.management_effort` | `high` | Management effort |
| `models.strategy` | `balanced` | 하위 계층 선택 전략 |
| `models.providers.<name>` | anthropic, openai, gemini | `kind`(`anthropic`·`claude_code`·`openai_compat`·`gemini`), `api_key_env`, `base_url`, `max_tokens_param`, `cli_path` |
| `models.providers.anthropic.kind: claude_code` | 사용 안 함 | Claude를 API 키 대신 Claude Code 로그인(구독)으로 실행한다. `claude` CLI가 설치·로그인되어 있어야 한다 |
| `workflow.max_feedback_rounds` / `max_rejects` | 3 / 2 | 검토 루프 한도 |
| `workflow.max_agent_turns` | 40 | 에이전트 턴당 도구 루프 상한 |
| `workflow.budget_usd` | 20 | run 예산 |
| `git.push` / `git.create_pr` | true / true | 완료 시 push와 PR(MR) 생성 |
| `git.hosting` / `git.gitlab_url` | `auto` / 없음 | PR을 만들 호스팅(`auto`·`github`·`gitlab`)과 자체 호스팅 GitLab 주소 |
| `tools.allowed_commands` | pytest, ruff 등 | Worker 허용 명령 접두어 |
| `tools.sandbox.kind` | `none` (도구를 담은 이미지를 준비한 뒤 `docker`로 전환) | `docker`이면 Worker 명령과 최종 검증을 컨테이너에서 실행한다(07 문서 참고) |
| `tools.sandbox.image` / `network` | `python:3.12-slim` / `none` | 컨테이너 이미지와 `docker --network` 값 |
| `tools.sandbox.memory` / `cpus` / `pids_limit` | `4g` / 2 / 512 | 컨테이너 자원 제한 |
| `tools.sandbox.extra_args` | 없음 | `docker run` 추가 인자(예: `["--tmpfs", "/tmp"]`) |
| `checks.commands` | 없음 | 최종 보고 전에 작업용 브랜치에서 실행할 검증 명령 |
| `dashboard.enabled` | false | true이면 `adw serve`가 관리자 대시보드도 함께 띄운다(`adw serve --dashboard`와 같음) |
| `dashboard.host` / `port` | `127.0.0.1` / 8765 | 대시보드 바인드 주소. 인증이 없으므로 루프백 주소를 유지한다(09 문서 7절) |
| `dashboard.allowed_hosts` | 없음 | 루프백 이름과 `host` 외에 허용할 `Host` 헤더 값(호스트 이름 또는 IP). 포트·스킴이 붙어 있어도 호스트만 취하고, IPv6는 `fd00::1`과 `[fd00::1]:8765` 표기를 모두 받는다. `0.0.0.0`·`::` 같은 와일드카드 바인드에는 필수이며, 없으면 시작을 거부한다 |

- Management 기본 모델은 `claude-opus-5-5`이다. 2026-09-25 사용자 결정에 따른 것이다(`open-questions.md` 1번). `claude-opus-5`(입력 $5, 출력 $25/MTok)보다 저렴하다(입력 $4, 출력 $20/MTok, 출처 R1). `claude-opus-5`나 `claude-fable-5-1`로 바꿀 수 있다.

## 3. 환경 변수
| 변수 | 용도 |
|---|---|
| `ANTHROPIC_API_KEY` | Claude(Management 필수). `claude_code`를 쓰면 필요 없다 |
| `OPENAI_API_KEY`, `GEMINI_API_KEY`, 사용자 정의(`DEEPSEEK_API_KEY` 등) | 하위 계층 프로바이더 |
| `DISCORD_BOT_TOKEN` | Discord 봇 |
| `GITHUB_TOKEN` | GitHub PR 생성 |
| `GITLAB_TOKEN` | GitLab MR 생성(`api` 범위) |
| `ADW_HOME` | worktree 루트 기본 경로(기본값 `~/.adw`) |

## 4. Claude Code 구독으로 실행
```yaml
# .adw/config.yaml
models:
  providers:
    anthropic:
      kind: claude_code      # API 키 대신 `claude` CLI 로그인 사용
      # cli_path: /usr/local/bin/claude   # PATH에 없을 때만
```
- 설치: `pip install agent-dynamic-workflow[claude-code]` 또는 `uv sync --extra claude-code`, 그리고 `claude` CLI 로그인.
- 사용량은 Claude·Claude Code 전체 사용과 한도를 공유한다. 한도에 도달하면 run은 실패하지 않고 재설정 시각까지 멈춘 뒤 자동으로 이어진다.
- `workflow.budget_usd`는 Claude Code가 보고하는 정가 추정 비용으로 계산된다(구독에서는 실제 청구액이 아니다).
- 이용 정책: Agent SDK 문서는 "제3자 개발자가 자신의 제품에 claude.ai 로그인을 제공하는 것"을 사전 승인 없이 허용하지 않는다고 명시한다(출처 R12). 본인 구독으로 본인이 실행하는 경우의 허용 여부는 확인하지 못했다(`open-questions.md`).

# 사용자 확인이 필요한 항목과 결정 기록

## 1. 미결 항목
미결 항목은 응답 가능 시간대(`docs/ops/availability.yaml`)에 일괄 질의한다. 그 전까지는 "현재 적용"대로 진행한다.

### 1.1 Claude Code 구독 사용의 이용 정책(2026-09-24 추가)
- 배경: 사용자 요청으로 `ClaudeCodeProvider`(구독 로그인 사용)를 구현했다.
- 확인 필요: Agent SDK 문서의 "Unless previously approved, Anthropic does not allow third party developers to offer claude.ai login or rate limits for their products"가 본인 구독으로 본인이 ADW를 실행하는 경우에도 적용되는지. 문서만으로는 판단할 수 없어 Anthropic 지원팀 확인을 권장한다.

## 2. 결정 기록(답변 완료)
| # | 질문 | 적용 내용 | 답변 |
|---|---|---|---|
| 1 | Management 기본 모델을 `claude-opus-5`로 둘지, `claude-opus-5-5`(더 저렴하고 최신)나 `claude-fable-5-1`(최고 성능, 고가)로 둘지 | `claude-opus-5-5`로 변경(`00448f1`). `models.management_model`로 바꿀 수 있다. | 답변(2026-09-25): `claude-opus-5-5` |
| 2 | 타사 모델(OpenAI, Gemini 등)의 `performance_score`를 누가 어떤 기준으로 정할지 | 운영자가 입력한다. 모델 동기화(당시 `adw models sync`, 현재는 대시보드 모델 화면의 '프로바이더 모델 동기화')가 모델 id를 `performance_score: null`로 추가하면 운영자가 `.adw/models.yaml`에 점수와 가격을 입력한다. 점수가 없는 모델은 라우터가 선택하지 않는다. | 답변(2026-09-26): 운영자 수동 입력(현행 유지) |
| 3 | PR 대상이 GitHub가 아닌 경우(GitLab 등)의 지원 필요 여부 | GitLab MR 생성 지원 추가(`git.hosting`, `git.gitlab_url`, `GITLAB_TOKEN`). 그 외 호스팅은 push까지만 수행한다. | 답변(2026-09-25): GitLab도 지원 |
| 4 | Worker 명령 실행에 컨테이너 격리가 필요한지 | Docker 격리 추가(`tools.sandbox.kind: docker`, `054981c`). 프로젝트 도구를 담은 이미지를 준비한 뒤 켜도록 프로젝트를 열 때 생성되는 설정(`src/resources/adw.example.yaml`)에는 주석으로 안내한다(07 문서). | 답변(2026-09-25): Docker 격리 추가 |
| 5 | 저장소에 lint·test CI 워크플로를 추가할지 | `.github/workflows/ci.yml` 추가(`866d820`). Python 3.11·3.12에서 ruff와 pytest를 실행한다. | 답변(2026-09-25): 이 PR에 추가 |
| 6 | 운영 테스트(2차, 3차)용 코드와 문서를 저장소에 둘지 | `scripts/test2`, `scripts/test3`, `docs/test2`, `docs/test3`과 그 스크립트의 테스트를 삭제했다(`4d2fe8a`, `c74411a`, `d3e08b8`, `52246f8`). 이후에도 추가하지 않는다(CLAUDE.md '저장소 구성'). | 답변(2026-12-08): 저장소에서 제거하고 이후에도 추가하지 않음 |
| 7 | `src/adw` 폴더를 어떤 구조로 정리할지(저장소 루트의 `adw/`, `src` 바로 아래, 현행 유지) | 패키지 내용을 `src/` 바로 아래에 두고 import 이름을 `src`로 변경했다(`8464e20`). CLI 명령 이름 `adw`는 유지했다가 8번 결정으로 CLI를 삭제했다. 이전 이름 `adw`의 re-export는 두지 않는다. `scripts/` 폴더는 삭제하고 빌드 스크립트를 `src/desktop/build.py`로 옮겼다(`bebf0d2`). | 답변(2026-12-08): `src` 바로 아래에 배치, re-export 금지 |
| 8 | CLI(`adw` 명령)를 유지할지, 삭제한다면 대시보드에 대응 기능이 없는 명령을 어떻게 처리할지 | CLI 본체(`src/cli.py`, 명령 12개), `adw` 스크립트, `typer` 의존성을 삭제했다(`31cda60`, `29bbab0`). `adw models check`와 `adw models sync`는 대시보드 모델 화면으로 옮겼다(`routes_models.py`). 설정의 `dashboard` 섹션과 네트워크 노출용 접근 제어(`host`, `allowed_hosts`, `token_env`, `X-ADW-Token`)를 삭제하여 대시보드는 `127.0.0.1`에서만 제공한다(`62df605`). `adw run --local`(콘솔 메신저), `adw status --export`, `adw dashboard --host`는 대체 기능 없이 삭제했다. 명령별 대체 방법은 09 문서 4절에 있다. | 답변(2026-12-09): CLI를 제거하고 GUI만 유지. 계획의 B안(모델 점검과 동기화를 대시보드로 이전)으로 진행 |


- 2번은 2026-09-25 질의(한 번에 4개까지 질의 가능)에서 제외했다가 2026-09-26에 질의했다.

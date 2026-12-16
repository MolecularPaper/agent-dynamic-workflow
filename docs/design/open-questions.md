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
| 5 | 저장소에 lint·test CI 워크플로를 추가할지 | `.github/workflows/ci.yml` 추가(`866d820`). Python 3.11·3.12에서 ruff와 pytest를 실행한다. 2026-12-12에 삭제했다(14번). | 답변(2026-09-25): 이 PR에 추가 |
| 6 | 운영 테스트(2차, 3차)용 코드와 문서를 저장소에 둘지 | `scripts/test2`, `scripts/test3`, `docs/test2`, `docs/test3`과 그 스크립트의 테스트를 삭제했다(`4d2fe8a`, `c74411a`, `d3e08b8`, `52246f8`). 이후에도 추가하지 않는다(CLAUDE.md '저장소 구성'). | 답변(2026-12-08): 저장소에서 제거하고 이후에도 추가하지 않음 |
| 7 | `src/adw` 폴더를 어떤 구조로 정리할지(저장소 루트의 `adw/`, `src` 바로 아래, 현행 유지) | 패키지 내용을 `src/` 바로 아래에 두고 import 이름을 `src`로 변경했다(`8464e20`). CLI 명령 이름 `adw`는 유지했다가 8번 결정으로 CLI를 삭제했다. 이전 이름 `adw`의 re-export는 두지 않는다. `scripts/` 폴더는 삭제하고 빌드 스크립트를 `src/desktop/build.py`로 옮겼다(`bebf0d2`). | 답변(2026-12-08): `src` 바로 아래에 배치, re-export 금지 |
| 8 | CLI(`adw` 명령)를 유지할지, 삭제한다면 대시보드에 대응 기능이 없는 명령을 어떻게 처리할지 | CLI 본체(`src/cli.py`, 명령 12개), `adw` 스크립트, `typer` 의존성을 삭제했다(`31cda60`, `29bbab0`). `adw models check`와 `adw models sync`는 대시보드 모델 화면으로 옮겼다(`routes_models.py`). 설정의 `dashboard` 섹션과 네트워크 노출용 접근 제어(`host`, `allowed_hosts`, `token_env`, `X-ADW-Token`)를 삭제하여 대시보드는 `127.0.0.1`에서만 제공한다(`62df605`). `adw run --local`(콘솔 메신저), `adw status --export`, `adw dashboard --host`는 대체 기능 없이 삭제했다. 명령별 대체 방법은 09 문서 4절에 있다. | 답변(2026-12-09): CLI를 제거하고 GUI만 유지. 계획의 B안(모델 점검과 동기화를 대시보드로 이전)으로 진행 |
| 9 | 대시보드 화면의 설명문과, 런타임이 실행 중이 아닐 때 실행·조직·모델 화면의 안내문을 어떻게 처리할지 | 화면 본문의 설명문을 삭제하고 조작에 필요한 설명만 툴팁(`data-tip` 속성)으로 옮겼다(`d977e2c`, `f4e94db`). 런타임이 실행 중이 아니면 실행, 조직, 모델 메뉴를 표시하지 않는다(`7683e6c`). 화면 구성의 규칙은 09 문서 7절에 있다. | 답변(2026-12-10): 과도한 설명문을 모두 제거하고 꼭 필요한 것만 툴팁으로 유지. 안내문을 표시하지 말고 해당 메뉴 버튼을 표시하지 않음 |
| 10 | 화면과 문서의 '원장', 설정 화면의 '원격 이름'을 어떤 용어로 적을지 | '원장'을 '이력'으로 변경했다(화면 `a461e2e`, `2a82494`, 문서는 '메시지 이력 파일', '이력 디렉터리', '이력 미러'). 식별자와 경로의 `ledger`는 변경하지 않았다. `git.remote`의 레이블은 '원격 저장소 이름'으로 변경했다. 이 값은 `git push`와 `git remote get-url`에 전달하는 원격 저장소의 이름이며 브랜치 이름이 아니다(`src/gitops/service.py`의 `GitService.push`, `remote_url`). | 답변(2026-12-10): '원장'은 사용하지 않는 단어이므로 다른 단어로 대체. '원격 이름'은 계획에 제시한 '원격 저장소 이름'으로 승인 |
| 11 | 최종 검증 명령(`checks.commands`)을 운영자가 설정할지, 에이전트가 정할지 | Director가 작업 분배 계획(`DispatchPlan.check_commands`)에서 정하고, 명령은 `tools.allowed_commands` 검사를 통과해야 한다(`1146602`). 검증이 실패하면 수정 작업지시를 최대 2회 발행한다. 설정의 `checks` 섹션(`commands`, `gate`, `max_fix_rounds`)은 삭제했다(`e5934d4`). 동작은 03 문서 7절에 있다. | 답변(2026-12-10): 사용자가 설정할 항목이 아니라 에이전트가 판단할 항목. 계획의 방안 A(Director가 계획에서 결정)로 진행 |
| 12 | `workflow.max_feedback_rounds`와 `workflow.max_rejects`가 0일 때의 동작 | 0이면 그 한도를 적용하지 않는다(`54fb324`, `0c23c14`, `a0b01d6`). 변경 전에는 0이면 첫 FEEDBACK이나 REJECT부터 한도 초과로 처리했다. 동작은 03 문서 5절에 있다. | 답변(2026-12-10): 0으로 지정하면 제한 없이 동작 |
| 13 | 설정 화면의 구성 | 왼쪽 메뉴로 최상위 섹션을 나누고 검색을 추가했다(`c984bc1`, `82f29e8`). GUI를 변경하는 계획에는 변경 전후 화면 그림을 첨부한다. | 답변(2026-12-10): 설정에 검색 기능을 추가하고 왼쪽 사이드바에 메뉴별로 분리. GUI 변경은 그림으로 제시 |
| 14 | lint·test CI 워크플로(`ci.yml`)를 유지할지 | `.github/workflows/ci.yml`을 삭제했다(`deab480`). 린트와 테스트는 로컬에서 실행한다(CLAUDE.md '검증'). 코드 리뷰 워크플로(`claude-code-review.yml`, `claude-review-retry.yml`)와 빌드 워크플로(`desktop-build.yml`)는 유지한다. | 답변(2026-12-12): GitHub Actions 워크플로에서 CI를 제거하고 테스트는 로컬에서 실행 |
| 15 | 대시보드 화면의 구성과 색 | 개요 화면을 삭제하고 프로젝트를 연 뒤에만 메뉴를 표시하며, 세부 정보는 툴팁·팝업·탭으로 옮기고, 모서리 곡률 0, 상자 중첩 3단 이하, 팔레트 5색, 라이트(흰색)·다크(검은색) 배경, IEC 60073 상태 색을 적용했다(`4c1c0d7`). 규칙과 색 값은 09 문서 7절에 있다. 팔레트는 상태를 나타내지 않는 요소에 사용하며, 상태 색의 파랑(필수 조치)은 팔레트의 `#0049FF`와 같은 값이다. IEC 60073은 출처 R22다. | 답변(2026-12-12): 개요 메뉴 삭제, 프로젝트를 열었을 때만 메뉴 표시, 보이는 정보량 최소화(추가 정보는 툴팁, 팝업, 색, 애니메이션, 그림자), 필요하고 사용자가 선택한 UI만 표시, 비슷한 UI 군집화, 자식 계층 3계층 이하, 모서리 곡률 없음, UI 요소는 첨부 팔레트(`#0049FF` `#2957CC` `#3D5799` `#3D4966` `#292C33`, 배경 별개), 라이트는 흰색 배경, 다크는 검은색 배경. 상태별 표시 색상은 IEC 60073을 따름 |
| 16 | Desktop build 워크플로의 실행 제목에 버전을 표시하는 방식 | `desktop-build.yml`의 `run-name`에 버전을 직접 적고(`ee6e8a0`), `tests/unit/test_desktop_build.py`가 `pyproject.toml`의 `version`과 같은지 검사한다(`b6cd0df`). `run-name`은 저장소의 파일을 읽을 수 없고 실행이 시작된 뒤 제목을 수정하는 REST API가 없어(출처 R23) 버전을 자동으로 표시하지 못한다. 버전을 올릴 때 `run-name`의 버전도 함께 변경한다(CLAUDE.md '버전 번호'). | 답변(2026-12-16): 워크플로에 버전 기재. 태그 이름으로 표시하는 방식과 실행용 워크플로를 추가하는 방식은 선택하지 않음 |


- 2번은 2026-09-25 질의(한 번에 4개까지 질의 가능)에서 제외했다가 2026-09-26에 질의했다.

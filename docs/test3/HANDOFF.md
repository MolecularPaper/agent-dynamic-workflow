# 3차 테스트 인계: 서버의 Claude Code 세션이 이어받는다

작성 2026-11-16. 클라우드 세션에서 하던 준비 작업을, 테스트 호스트(OCI 서버)에서 실행되는 Claude Code 세션이
이어받기 위한 문서다. 대화를 `claude --teleport` 로 가져왔다면 이 문서는 확인용이고, 새 세션으로 시작했다면
이 문서가 출발점이다. `docs/test3/progress/0001-adw-fixes-and-restart-prep.md` 7절은 "사용자가 설치 명령을
실행한다"는 이전 전제로 쓰였다. 설치 절차가 다르면 이 문서를 따른다.

## 지금 상태

- `main` 은 PR #14 병합 커밋 `9f36718`, `dev` 는 그 위의 문서·스크립트 커밋이다. 작업 브랜치는 `dev` 하나다.
- ADW 런타임 결함 수정과 3차 테스트 도구(`scripts/test3/`)는 끝났다. `pytest -q --ignore=tests/browser` 350 passed.
- 아직 실행해 보지 않은 것: 실제 호스트에서 `host_setup.sh` 전체, `seed_repo.py` 의 third_party 내려받기
  (GitHub 릴리스), systemd 유닛, 실제 모델로 구동한 런타임. 여기서 처음 실행된다. 실패하면 고쳐서 `dev` 에 올린다.

## 사용자 지시(유효한 것)

- ADW 는 클라우드 세션이 아니라 이 서버에서 구동한다. 서버 작업은 Claude 가 직접 한다.
- 게임(`MolecularPaper/adw-autofactory`)은 처음부터 다시 만든다. C++ 와 Vulkan. 최종 빌드는 Linux, Windows,
  macOS 세 플랫폼이다.
- 게임 저장소에서 GitHub 는 코드 저장과 동기화에만 쓴다. PR, Actions, Release 를 쓰지 않는다.
- 변경이 있으면 화면 캡처를 넣은 md 보고서로 알린다(게임 저장소 `t3/progress` 브랜치, watchdog 이 만든다).
- ADW 저장소의 GitHub Actions 는 비용이 드니 최대한 적게 쓴다. CI 와 리뷰는 PR 이 열려 있을 때 push 마다
  한 번씩 실행된다. PR 없이 `dev` 에 push 하면 실행되지 않는다. PR 이 열려 있으면 수정을 모아 한 번에
  push 하고, 중간 커밋은 메시지에 `[skip ci]` 를 넣는다.
- 프로바이더: Claude 는 Max 구독으로 쓴다. OpenAI 와 xAI 는 잔액이 없어 꺼 두었다. Gemini 는 무료 등급이다.
- 테스트이므로 결함은 드러나야 한다. 운영자가 결함을 가려 주는 조치를 하지 않는다. 개입은 기록한다.

## 지켜야 하는 것

- 비밀 값(토큰, 키)은 `$T3_HOME/env`(권한 600)에만 둔다. 대화, 저장소, 로그, 보고서에 적지 않는다. 사용자에게
  대화창에 붙여 넣으라고 하지 않는다.
- 사용자의 개인 정보를 외부 서비스에 보내지 않는다.
- ADW 저장소는 `dev` 에만 push 한다. `.github/workflows/claude-code-review.yml` 은 리뷰가 필요한 PR 안에서
  바꾸지 않는다(바꾸면 그 PR 의 리뷰가 실행되지 않는다).
- 게임 저장소의 `main` 과 2차 테스트 브랜치(`adw/*`, `ops/*`)는 건드리지 않는다. 3차 테스트는 `t3/main`,
  `t3/progress`, `t3/builds`, `adw/ledger-t3` 를 쓴다.

## 서버에서 할 일

1. 호스트 확인: `uname -m`, 메모리와 디스크, `sudo -n true`, 게임 저장소에 push 할 수 있는지
   (`git ls-remote <게임 저장소 URL>` 와 쓰기 권한). 쓰기 권한이 없으면 사용자가 인증을 한 번 해 주어야 한다
   (`gh auth login` 또는 deploy key). 이것은 Claude 가 대신할 수 없다.
2. 설치: `GAME_REPO_URL=<게임 저장소 URL> bash scripts/test3/host_setup.sh`. 패키지, ADW, 툴체인 자체 점검
   (네 대상 빌드), 게임 저장소 clone 과 `t3/main` 시드, systemd 유닛까지 한다. arm64 호스트에서는 Wine 을
   설치하지 않고, Linux·Windows x86_64 묶음은 실행하지 않고 형식만 검사한다(`verify_build.py` 가 그렇게 기록한다).
3. 모델 호출 확인: 런타임은 `claude-agent-sdk` 에 들어 있는 CLI 로 Claude 를 호출한다. 이 서버의 Claude Code
   로그인을 그 CLI 가 그대로 쓰는지는 확인되지 않았다. 먼저 `$T3_HOME/env` 에 토큰 없이 호출이 되는지 시험하고,
   안 되면 사용자가 `claude setup-token` 으로 만든 값을 `$T3_HOME/env` 에 `CLAUDE_CODE_OAUTH_TOKEN=` 으로 적는다.
4. 시작: `systemctl --user enable --now adw-serve.service adw-watchdog.timer`. 첫 tick 이 M1 run 을 투입하고
   그 시각부터 14일을 센다. 시작하기 전에 아래 "정해지지 않은 것"을 사용자에게 확인한다.
5. 확인: 대시보드(`serve.sh status`), `$T3_HOME/watchdog/watchdog.log`, 게임 저장소 `t3/progress` 의 첫 보고서.

## 정해지지 않은 것

- 게임의 기준 브랜치는 `t3/main` 으로 두었다. 저장소 기본 브랜치 `main` 에는 2차 테스트의 pygame 코드가 남는다.
- 기간은 14일(`scripts/test3/milestones.yaml` 의 `days`).

## 알아 둘 것

- 운영자 세션과 ADW 의 에이전트는 같은 Max 한도를 쓴다. 2차 테스트에서 한도 정지가 105.5시간이었다. watchdog 은
  모델을 호출하지 않는 스크립트이므로, 테스트가 도는 동안 운영자 세션을 계속 켜 둘 필요가 없다.
- PR #14 리뷰가 결함이 아니라고 밝히며 남긴 메모 2건이 `scripts/test3/watchdog.py` 에 남아 있다. 런타임이
  내려간 상태의 보고서에서 1절과 2절의 run 상태가 어긋나고, 같은 상태에서 정보가 늘지 않는 빌드와 캡처를 한다.
- 2차 테스트의 결과와 결함 목록은 `docs/test2/REPORT.md`, 수정 내용은 진행 보고 0001 의 2절에 있다.

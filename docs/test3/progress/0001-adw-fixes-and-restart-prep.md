# 진행 보고 0001: ADW 결함 수정과 3차 테스트 재시작 준비

- 작성 시각(UTC): 2026-11-11T10:00
- 대상 저장소: `MolecularPaper/agent-dynamic-workflow` 브랜치 `dev` (커밋 `4ace47b`, `576f168`, `a3e0bd3` 및 이 보고서 커밋)
- 근거 자료: `docs/test2/REPORT.md`(2차 테스트 결과), `docs/test2/IMPROVEMENTS.md`(개선안), 이 세션에서 실행한 명령의 출력

## 0. 요약

| 요청 | 상태 | 비고 |
|---|---|---|
| 문제점 파악·목록화·수정 | 완료 | 2차 테스트의 결함 관찰 21건을 수정 항목 16개(A-1~A-16)와 운영 문제 7개(B-1~B-7)로 정리하고 수정. 테스트 344건 통과, 1건 건너뜀. 테스트 수는 수정 전 285건에서 345건으로 60건 증가 |
| 처음부터 다시 시작 | 준비 완료, **시작은 하지 않음** | 이 세션에서 ADW 를 호스팅하지 말라는 지시에 따라 외부 호스트가 필요함. 7절의 사용자 조치 3가지가 선행되어야 함 |
| 게임: GitHub 는 저장·동기화만 | 완료(도구) | PR·Actions·Release 를 쓰지 않는 로컬 병합 게이트로 교체 |
| 무료 호스팅 서버 검색 | 완료 | 6절. 권고안과 출처 포함 |
| 게임: 최종 빌드 Linux·Windows·macOS | 방식 검증 완료 | 한 대의 Linux 에서 세 플랫폼 빌드. Linux·Windows 는 실행 확인, macOS 는 실행 미확인(4절) |
| 게임: C++, DirectX 12 또는 Vulkan | 반영 | Vulkan 을 선택. 사유는 4.1절 |
| 변경 시 화면 캡처 포함 md 보고 | 이 문서가 첫 보고 | 3차 테스트 중에는 호스트가 자동으로 보고서를 만든다(8절) |

이 보고서에 적은 수치는 이 세션에서 실행한 명령의 출력이거나 2차 테스트 보고서의 값이다. 확인하지 못한 항목은 9절에 따로 적었다.

## 1. 지시 해석

- "다시 처음부터 시작" 이후의 지시(GitHub 사용 범위, 3개 플랫폼 빌드, 화면 캡처 보고, C++·Vulkan)는 게임에 적용했다. ADW 저장소의 PR·CI 흐름은 그대로 두었다.
- ADW 저장소의 PR #14(dev→main)는 열려 있다. GitHub Actions 작업이 단계를 실행하지 못하고 종료되는 상태가 계속되고 있어 CI 결과가 없다. 커밋 `a3e0bd3` 에 대한 2026-11-11 09:52Z 실행분은 작업 7개(test 3.11, test 3.12, browser, review)가 모두 시작 2초 뒤 `failure` 로 끝났다. 앞선 커밋 `576f168` 의 실행분에서는 작업에 runner 가 배정되지 않았다(`runner_id 0`). 2차 테스트 때의 계정 결제 차단과 같은 양상이지만 이번 원인은 확인하지 못했다. 로컬에서는 전체 테스트와 린트가 통과한다(2.3절).

## 2. 문제점 목록과 수정 내용

"관찰 #n"은 `docs/test2/REPORT.md` 6절의 결함 관찰 번호다.

### 2.1 ADW 런타임 결함

| ID | 문제(2차 테스트에서 관찰된 사실) | 수정 | 확인 |
|---|---|---|---|
| A-1 | 핸들러가 실패하면 ERROR 를 남기고 메시지를 ack 했다. 보낸 쪽은 오지 않을 답을 기다렸고 run 은 대기 메시지 없이 멈췄다. M2 run 에서 유실 4건을 운영자가 원장에 다시 추가해 복구했다(개입 #13~#16). 관찰 #4, #7, #9 | 실패한 메시지를 ack 하지 않는다. 사유별로 처리한다: 재시도(기본 3회), 모델 대체, Worker 미완성 작업을 Leader 에게 인계, 그래도 안 되면 "배달 실패 메시지"로 남겨 운영자가 재전달 | `tests/unit/test_failure_policy.py` 23건 |
| A-2 | OpenAI 429 `insufficient_quota`, xAI 403 을 일시 오류처럼 다루거나 즉시 포기. 대체 모델 없음(관찰 #1, #4). 운영자 개입 #2, #3 | 인증·권한·잔액·모델 없음을 영구 오류(`ProviderExhausted`)로 분류. 해당 프로바이더·모델을 배정에서 빼고 부서·팀 에이전트를 다음 적격 모델로 옮긴 뒤 같은 메시지를 다시 처리 | 같은 파일. OpenAI·Gemini 어댑터 분류 테스트 포함 |
| A-3 | Gemini 429 의 `retryDelay`(11초, 3.4시간, 9.7시간)를 무시하고 2·4·8·16초 재시도 후 1·2·4분 대기를 반복(관찰 #5). 운영자 개입 #4, #6 | 프로바이더가 알려 준 대기 시간을 따른다. 60초를 넘으면 턴 안에서 재시도하지 않고, 15분 이상이면 그 모델을 그때까지 차단하고 에이전트를 옮긴다. 무료 등급 한도 0(`limit: 0`)은 모델 영구 제외 | 같은 파일 |
| A-4 | 기본 프로바이더는 설정에서 지워도 다시 합쳐져 끌 수 없었다(관찰 #3) | `models.providers.<이름>.enabled: false` | 같은 파일 |
| A-5 | Claude CLI 가 모델 밖에서 끊긴 경우(SIGTERM 143, `Control request timeout: initialize`, 로그인 거부)를 비일시 오류로 처리(관찰 #9) | 일시 오류로 분류. 메시지는 대기 상태로 남고 cooldown 뒤 재시도 | 같은 파일 |
| A-6 | 같은 도구 호출 반복(`list_files` 39단계 중 35회)을 막지 못해 턴을 소진(관찰 #8) | 파일 변경 없이 같은 호출을 3회 넘게 반복하면 오류로 응답하고, 계속되면 턴을 끝낸다. Worker 가 변경 없이 30회 호출하면 경고 | 같은 파일 |
| A-7 | 취소된 run 의 핸들러가 계속 실행. 취소된 run 의 cooldown 을 새 run 이 물려받음(관찰 #2, #6) | 취소 시 진행 중인 모델 턴을 중단하고, 그 run 만 기다리던 cooldown 을 없앤다. 종료 시 핸들러 대기를 20초로 제한 | 같은 파일 |
| A-8 | 예산 질문이 같은 초에 2건 발행되어 한 건이 답변 뒤에도 run 을 세워 둠(관찰 #13, 2회) | run 단위 락 아래에서 한 번만 질문. 승인 한 번이 열린 예산 질문을 모두 닫음 | 같은 파일 |
| A-9 | 검토 한도 자동 수락 277건. "Do not merge" 판정도 APPROVE 로 상위에 전달되어 반려와 재발행이 반복(관찰 #15, #18) | 한도에 닿으면 상위자가 한 턴으로 수락·수정 지시·재작업 중 하나를 결정(`ARBITRATION` 기록). 수락은 `forced` 로 표시. 신규 팀·작업자 제안과 조직 변경은 승인 없이는 적용하지 않음. 피드백 횟수는 시도 단위로 계산 | `tests/unit/test_review_and_ownership.py` 17건 |
| A-10 | 병합 충돌 재작업 TASK 가 M1 85/315(27%), M2 96/534(18%). 같은 파일을 여러 작업자가 병렬로 수정(관찰 #12, #17) | 계획의 각 부분이 바꿀 경로를 선언하고, 겹치면 선후 관계를 둔다. 뒤 작업은 앞 작업이 병합된 결과에서 시작. Worker 는 자기 경로 밖 변경을 제출할 수 없다. 계획은 공유 인터페이스(contracts)를 적어 모든 하위 작업에 전달 | 같은 파일 |
| A-11 | 충돌 해소 뒤 재검토 턴(수 분) 동안 다른 병합이 먼저 들어와 충돌이 재발(K29 2회). 팀 단계 충돌 해소는 횟수 제한이 없었음 | 승인 뒤 충돌만 해소한 재제출은 검토 턴 없이 바로 병합. 팀 단계도 횟수 제한 후 현재 브랜치에서 재시작. 충돌로 검토 메시지가 나가지 않을 때 검토 비용을 기록 | 같은 파일, `tests/integration/test_review_followups.py` |
| A-12 | Director 가 진행 중인 W4 와 같은 결함 수정을 W6·W7 로 중복 발행(관찰 #19) | 검토 프롬프트에 모든 지시서의 목적·상태·경로를 넣는다. 진행 중 지시서와 경로가 겹치는 지시서는 앞 지시서 승인 뒤에 발행 | 같은 파일 |
| A-13 | 최종 검증 명령이 실패해도 보고서에 인용만 했다. PR #2 는 pytest 2건 실패 상태로 보고됨 | `checks.gate`: 실패하면 수정 지시서를 발행(기본 2회). 그래도 실패하면 `checks_passed: false` 로 보고. Director 가 한도에서 닫은 지시서는 `unresolved_work_orders` 에 기록 | 같은 파일 |
| A-14 | 원장 미러의 `push --force adw/*` 가 운영자 병합 커밋을 46초 뒤 되돌림(관찰 #16) | 마지막으로 push 한 값을 기록하고 원격이 그 값일 때만 덮어쓴다. 다른 쪽이 옮긴 브랜치는 fast-forward 로 받아들이거나 양쪽을 그대로 두고 보고 | `tests/unit/test_ledger_mirror.py` 5건 |
| A-15 | 대시보드가 멈춘 run 을 "진행 중"으로 표시. 정지 해제 시각이 API 에 없음(개선안 P0-4) | 상태 `blocked`(배달 실패만 남음), `stalled`(대기 메시지 없음) 추가. `paused_until`, 배달 실패 목록과 재전달 버튼, 중재 기록 표시 | `tests/unit/test_dashboard.py`, 3절 화면 캡처 |
| A-16 | 범위 밖 파일 삭제를 막지 못함(QA 기록 4건 삭제), QA 문서 중복 18개(관찰 #15, 개선안 P2-3) | 경로 밖 변경은 제출 거부(A-10). Worker 프롬프트에 "기존 문서를 고치고 범위 밖 파일을 지우지 않는다" 추가. 게임 저장소 규칙(`AGENTS.md`)에 문서 규칙 명시 | `test_review_and_ownership.py` |

2차 테스트 보고서의 결함 관찰 21건 가운데 위 표에 없는 번호는 다음과 같다. 관찰 #10(사용량 한도 정지 뒤 손실 없이 재개)과 #11(예산 정지, 질문, 승인, 재개)은 정상 동작으로 기록된 항목이다. 관찰 #14(대시보드 기동 확인 창 10초)는 PR #13 에서 이미 수정되었다. 관찰 #20 과 #21 은 아래 B-6 과 B-2 다.

### 2.2 운영·환경 문제

| ID | 문제 | 조치 |
|---|---|---|
| B-1 | 세션 VM 이 유휴 시 정지·재생성되어 336시간 중 201.1시간 공백. 감시 tick 은 81/336회만 실행 | ADW 를 이 세션이 아닌 외부 호스트에서 구동(6절). 감시는 그 호스트의 타이머가 실행 |
| B-2 | 운영자 세션과 런타임이 같은 Claude Max 한도를 공유. 한도 정지 105.5시간 | 감시 도구(`watchdog.py`)는 모델을 호출하지 않는 스크립트다. 한도는 런타임만 사용. 한도 정지 자체는 구독 용량의 문제이며 코드로 없앨 수 없다 |
| B-3 | 병합 조건이 GitHub PR 과 Actions 였고, 계정 결제 문제로 11일간 CI 미실행 | 호스트의 병합 게이트로 교체(`gate.py`). GitHub 기능을 쓰지 않음 |
| B-4 | 실행 파일 미제출. Windows·macOS 빌드 수단이 없었음 | 한 Linux 호스트에서 세 플랫폼을 빌드하는 방식 검증(4절). 묶음 생성과 검사가 모든 마일스톤의 병합 조건 |
| B-5 | 진행 상황을 사용자가 알기 어려움 | 변경이 있을 때마다 화면 캡처 포함 보고서 자동 생성(8절) |
| B-6 | 창 종료 뒤에도 watchdog 이 run 을 계속 운영하려 함(관찰 #20) | 창 종료 시 run 취소, 마지막 보고, 런타임 중지 |
| B-7 | 보고서 지표 2개가 수집기 오류: "제출의 60%가 쓰지 않은 파일을 주장", 구독 명목 비용과 실제 과금의 합산 | 파일명 주석 정규화, `cost_billed_usd` 와 `cost_subscription_nominal_usd` 분리 |

### 2.3 테스트 결과

```
$ .venv/bin/python -m pytest -q tests/unit tests/integration
344 passed, 1 skipped in 77.67s (0:01:17)
$ .venv/bin/ruff check src tests scripts
All checks passed!
```

같은 두 디렉터리의 테스트 수는 수정 전 커밋 `1556621` 에서 285건, 현재 345건이다(`pytest --collect-only` 기준, 60건 증가). 새 파일별 건수는 `test_failure_policy.py` 23건, `test_review_and_ownership.py` 17건, `test_test3_scripts.py` 16건이다. `test_ledger_mirror.py` 와 `test_dashboard.py` 에 각 2건을 추가했다.

## 3. 화면 캡처: ADW 대시보드 변경

두 장 모두 이 세션에서 실제 대시보드 서버를 띄우고 헤드리스 Chromium 으로 캡처했다. 표시된 run 은 새 상태를 보이기 위해 만든 예시 원장이며 실제 테스트 run 이 아니다.

### 3.1 run 목록

![run 목록](img/0001-dashboard-runs.png)

- 첫 행: 상태 "배달 실패로 정지"와 "배달 실패 1" 표시. 이전에는 같은 상황이 "진행 중"으로 보였다.
- 둘째 행: "사용량 한도 정지"와 재개 예정 시각("재개 2026-11-11 12:53:32Z"). 이전에는 재개 시각이 표시되지 않았다.

### 3.2 run 상세

![run 상세](img/0001-dashboard-run-detail.png)

- "배달 실패 메시지" 패널: 모든 시도가 실패한 메시지의 수신자, 작업 항목, 시도 횟수, 마지막 오류와 "재전달" 버튼.
- "검토 한도 중재": 검토가 한도에 닿았을 때 상위자(`mgr:develop`)가 내린 결정(`revise`)과 지시 내용. 이전에는 이 시점에 자동으로 APPROVE 가 되었다.

## 4. 게임 빌드: C++, Vulkan, 세 플랫폼

### 4.1 Vulkan 을 선택한 이유

DirectX 12 는 Windows 와 Xbox 에서만 동작한다. 최종 빌드가 Linux, Windows, macOS 세 플랫폼이어야 하므로 한 API 로 셋을 충족하는 것은 Vulkan 이다. macOS 에는 Vulkan 드라이버가 없어 MoltenVK(Vulkan 을 Metal 로 변환하는 Khronos 의 라이브러리)를 앱 번들에 함께 넣는다.

### 4.2 GitHub Actions 없이 세 플랫폼을 빌드하는 방법

- 교차 컴파일러: Zig 0.13 (`pip install ziglang`). `zig c++` 는 모든 대상의 libc 와 libc++ 를 내장한 clang 이어서 Linux 한 대에서 Windows 와 macOS 실행 파일을 만든다. Apple SDK 가 필요 없다.
- Vulkan 은 링크하지 않고 실행 중에 로드한다(volk). 창과 입력은 GLFW.
- macOS 의 GLFW 는 Objective-C 소스라 SDK 없이 빌드할 수 없으므로 공식 배포 `libglfw.3.dylib` 에 링크하고 번들에 포함한다.
- PyInstaller 공식 FAQ 가 밝히듯 PyInstaller 는 교차 컴파일을 지원하지 않는다. 2차 테스트의 Python·PyInstaller 구성에서는 이 방식이 불가능했다.

### 4.3 이 세션에서 검증한 결과

`scripts/test3/toolchain_check/check.sh` 와 `scripts/test3/rehearsal/run.sh` 를 실행한 결과다.

| 대상 | 빌드 | 파일 형식 | 실행 확인 |
|---|---|---|---|
| Linux x86_64 (glibc 2.28) | 성공 | ELF x86_64 | 실행함. 소프트웨어 Vulkan(lavapipe, llvmpipe LLVM 20.1.2, Vulkan 1.4.318)으로 오프스크린 렌더링 |
| Windows x86_64 | 성공 | PE32+ x86_64 | Wine 9.0 에서 실행함. Windows 실기기에서 실행한 것은 아니다. Linux 빌드와 바이트 단위로 같은 그림 출력(`cmp` 일치) |
| macOS arm64 | 성공 | Mach-O arm64 | **실행하지 못함.** Linux 에서 macOS 프로그램을 실행할 수 없다 |
| macOS x86_64 | 성공 | Mach-O x86_64 | **실행하지 못함.** 위와 같음 |

리허설에서 병합 게이트의 수락 명령 7개를 실행한 결과(`gate.json`, 전부 종료 코드 0):

| 명령 | 종료 코드 | 소요(초) |
|---|---|---|
| `cmake --preset linux` | 0 | 0.9 |
| `cmake --build --preset linux` | 0 | 2.9 |
| `ctest --preset linux` | 0 | 0.4 |
| `./build/linux/autofactory --headless --ticks 2000 --seed 1 --demo` | 0 | 0.0 |
| `./build/linux/autofactory --screenshot build/gate.ppm --ticks 600 --seed 1 --demo` | 0 | 0.0 |
| `python3 tools/package.py --all` | 0 | 56.8 |
| `python3 scripts/test3/verify_build.py --dist dist --json build/verify.json` | 0 | 8.2 |

묶음 검사 결과(`verify.json`):

| 묶음 | 크기 | 형식 | 통과 | 실행 | 실행 출력 |
|---|---|---|---|---|---|
| `autofactory-0.0.1-linux-x86_64.tar.gz` | 1.7 MB | ELF x86_64 | 예 | 예 | `ticks: 300 mined: 10 delivered: 10`, `state-hash: 6ef0b0de36482fb8` |
| `autofactory-0.0.1-windows-x86_64.zip` | 0.9 MB | PE x86_64 | 예 | 예(Wine) | `ticks: 300 mined: 10 delivered: 10`, `state-hash: 6ef0b0de36482fb8` |
| `autofactory-0.0.1-macos-arm64.zip` | 1.9 MB | Mach-O arm64 | 예 | 아니오 | 없음 |
| `autofactory-0.0.1-macos-x86_64.zip` | 2.1 MB | Mach-O x86_64 | 예 | 아니오 | 없음 |

Linux 묶음과 Windows 묶음은 같은 시드에서 같은 상태 해시(`6ef0b0de36482fb8`)를 출력했다.

리허설에 쓴 프로그램은 빌드 계약의 명령줄만 구현한 점검용 프로그램(357줄)이며 게임이 아니다. 게임 코드는 3차 테스트에서 에이전트 조직이 작성한다.

### 4.4 화면 캡처

Linux 빌드가 소프트웨어 Vulkan 으로 그린 화면:

![Linux 빌드 렌더링](img/0001-toolchain-linux.png)

같은 소스의 Windows 빌드를 Wine 에서 실행해 그린 화면(위 그림과 바이트 단위로 동일):

![Windows 빌드 렌더링(Wine)](img/0001-toolchain-windows-wine.png)

진행 보고 방식 리허설: 점검용 프로그램을 `--demo` 로 0틱, 600틱, 6000틱 진행한 화면. 틱이 늘면 벨트 위 아이템과 하단 막대(채굴량, 전달량)가 달라진다. 3차 테스트의 보고서는 같은 방식으로 게임 화면을 싣는다.

| 0틱 | 600틱 | 6000틱 |
|---|---|---|
| ![0틱](img/0001-rehearsal-start.png) | ![600틱](img/0001-rehearsal-t600.png) | ![6000틱](img/0001-rehearsal-t6000.png) |

## 5. 게임 저장소에서 GitHub 를 쓰는 범위

| 2차 테스트 | 3차 테스트 |
|---|---|
| run 종료 시 PR 생성 | PR 없음(`git.create_pr: false`). run 브랜치 push 만 |
| 병합 조건: GitHub Actions CI 성공 | 호스트의 `gate.py` 가 깨끗한 체크아웃에서 수락 명령 실행 |
| 병합: PR 병합 API | 호스트에서 `git merge` 후 `git push` |
| 릴리스 빌드: Actions `release.yml` | 호스트에서 교차 빌드. 묶음은 브랜치 `t3/builds` 에 파일로 저장 |
| 진행 확인: 운영자 세션에 질문 | 브랜치 `t3/progress` 의 보고서 |

게임 저장소에는 워크플로 파일을 두지 않는다. 사용하는 GitHub 기능은 git push·fetch 뿐이다.

## 6. 무료 호스팅 서버 검색 결과

### 6.1 필요한 사양

- x86_64 Linux. arm64 에서는 Linux·Windows 묶음(x86_64)을 실행해 볼 수 없어 형식 검사만 된다(검증 도구가 그렇게 표시한다).
- 메모리: Claude Code CLI 프로세스 하나가 이 세션에서 319 MB 를 사용했다(`ps` 실측). 동시 4개(`max_parallel_llm: 4`)와 C++ 빌드, Wine 을 합치면 4 GB 이상이 필요하고 8 GB 가 안전하다.
- 상시 구동(유휴 정지 없음), 외부 HTTPS 접속, 디스크 20 GB 이상.

### 6.2 후보

| 후보 | 무료 조건 | 사양 | 적합성 |
|---|---|---|---|
| 보유 중인 PC·미니 PC (Linux 또는 Windows 의 WSL2) | 비용 없음, 기간 제한 없음 | 보유 기기 사양 | **가장 적합.** x86_64 이고 정책 변경·회수 위험이 없다. 2주간 켜 두어야 한다 |
| Google Cloud 신규 가입 크레딧 | 300 USD, 90일 | 크레딧으로 x86_64 2 vCPU·8 GB 급 사용 | 적합. 2주 사용 요금은 가격 계산기로 확인이 필요하다(이 세션에서 요금을 확인하지 못했다) |
| AWS 신규 계정 Free plan | 가입 시 100 USD, 활동으로 최대 100 USD 추가. 6개월 또는 크레딧 소진 시 종료 | 크레딧으로 x86_64 인스턴스 사용 | 적합. 2025-07-15 이후 생성 계정 기준. Free plan 에서 쓸 수 없는 서비스가 있다고 하며 EC2 세부 제한은 확인하지 못했다 |
| Azure 무료 계정 | 200 USD 30일, 12개월간 B1s·B2pts v2(Arm)·B2ats v2(AMD) 각 750시간 | B2ats v2 는 x86_64 | 조건부. 2026-03 Microsoft Q&A 에 무료 구독에서 B1s 생성 불가 보고가 있고 B2ats·B2pts 가 안내되었다 |
| Oracle Cloud Always Free (Ampere A1) | 기간 제한 없는 무료 | 공식 문서 기존 표기 4 OCPU·24 GB. 2026-06 전후 2 OCPU·12 GB 로 축소되었다는 보도가 다수 | 조건부. **arm64** 라서 x86_64 묶음을 실행 확인할 수 없다. 7일간 CPU·네트워크·메모리 사용률이 낮으면 회수될 수 있다. 용량 부족으로 생성이 안 되는 경우가 보고된다 |
| Google Cloud Always Free e2-micro | 기간 제한 없음. us-west1·us-central1·us-east1 한정 | 공유 vCPU, 1 GB | 부적합. 메모리가 부족하다 |

GitHub Codespaces 는 GitHub 기능이므로 제외했다. 유휴 시 정지되는 PaaS 무료 등급도 상시 구동 조건에 맞지 않아 제외했다.

### 6.3 권고

1. 켜 둘 수 있는 x86_64 PC 가 있으면 그것을 쓴다.
2. 없으면 Google Cloud 또는 AWS 의 신규 가입 크레딧으로 x86_64 2 vCPU·8 GB VM 을 2주간 쓴다. 테스트가 끝나면 VM 을 삭제해 과금을 막는다.
3. 기간 제한 없는 무료가 필요하면 Oracle A1 을 쓰되, Linux·Windows 묶음의 실행 확인이 빠진다는 점을 감수해야 한다.

Oracle·Azure·Google 의 공식 문서는 이 세션의 네트워크 정책 때문에 직접 열지 못했다. 위 내용은 검색 결과에 나타난 공식 페이지 요약과 제3자 기사에 근거한다. 가입 전에 각 공식 페이지에서 현재 조건을 확인해야 한다.

## 7. 3차 테스트 재시작 절차

### 7.1 준비된 것

- `scripts/test3/host_setup.sh`: 호스트 설치(패키지, ADW, 툴체인 자체 점검, 게임 저장소 clone 과 시드, systemd 유닛)
- `scripts/test3/seed_repo.py`: 게임 저장소에 기록 없는 기준 브랜치 `t3/main` 생성. 2차 테스트의 `main` 과 `adw/*` 브랜치는 건드리지 않는다
- `scripts/test3/milestones.yaml`: M1~M6 (C++·Vulkan 기준), 수락 명령 7개
- `scripts/test3/watchdog.py`: 30분마다 실행. 런타임 감시, 예산 승인, 재전달, run 투입, 게이트와 병합, 창 종료, 진행 보고

### 7.2 사용자가 해야 하는 일

1. **호스트 결정과 준비.** 6.3절에서 고른 기기에 Ubuntu 22.04 또는 24.04 를 준비한다.
2. **게임 저장소 쓰기 권한.** 호스트에서 SSH 키를 만들고 공개 키를 `MolecularPaper/adw-autofactory` 의 배포 키(쓰기 허용)로 등록한다.
3. **Claude 로그인 토큰.** 호스트에서 `claude setup-token` 을 실행해 나온 토큰을 `~/adw-test3/env` 파일에 적는다. Gemini 키를 쓰려면 같은 파일에 적는다. 토큰과 키를 채팅에 붙여 넣지 않는다.

호스트에서 실행할 명령:

```bash
git clone -b dev https://github.com/MolecularPaper/agent-dynamic-workflow.git
cd agent-dynamic-workflow
export GAME_REPO_URL=git@github.com:MolecularPaper/adw-autofactory.git
bash scripts/test3/host_setup.sh
# ~/adw-test3/env 에 CLAUDE_CODE_OAUTH_TOKEN=... 를 적은 뒤
systemctl --user enable --now adw-serve.service adw-watchdog.timer
```

첫 tick 이 M1 run 을 투입하고 그 시각부터 14일을 센다.

### 7.3 결정이 필요한 사항

- 기준 브랜치를 `t3/main` 으로 두었다. 저장소 기본 브랜치 `main` 에는 2차 테스트의 pygame 코드가 남는다. `main` 을 새 게임으로 바꾸려면 강제 push 가 필요하므로 임의로 하지 않았다.
- 테스트 기간은 2차와 같은 14일로 두었다(`milestones.yaml` 의 `days`).

## 8. 3차 테스트 중 진행 보고 방식

- 호스트의 watchdog 이 변경을 감지하면(작업 지시서 승인, run 브랜치 새 커밋, 마일스톤 병합, 정지·배달 실패) 보고서를 만든다.
- 보고서에는 그 시점의 run 브랜치를 빌드해 게임이 직접 그린 화면(`--screenshot`, 0·600·6000틱)과 대시보드 캡처가 들어간다. 빌드가 안 되면 실패한 명령과 출력이 대신 들어간다.
- 위치: 게임 저장소 브랜치 `t3/progress` 의 `reports/NNNN-시각.md` 와 `README.md` 목차. 실행 파일 묶음은 브랜치 `t3/builds`.
- 이 세션에 요청하면 그 브랜치의 보고서를 받아 md 파일로 제출한다.
- 리허설로 만든 보고서 예시는 함께 제출한 `rehearsal-report.md` 다.

## 9. 확인하지 못한 것과 한계

- macOS 묶음은 실행해 보지 못했다. 형식과 번들 구성만 확인했다. Mac 에서 한 번 열어 보아야 검증된다. 서명되지 않은 앱이므로 처음 열 때 Finder 에서 우클릭 후 "열기"가 필요하다.
- `seed_repo.py` 의 third_party 내려받기(GLFW, Vulkan-Headers, volk, stb, MoltenVK 의 GitHub 릴리스 URL)는 이 세션에서 실행하지 못했다. 이 세션의 네트워크 정책이 해당 GitHub 주소를 차단한다. URL 은 `scripts/test3/seed/third_party.json` 에 있고 호스트에서 처음 실행된다. 리허설에서는 PyPI 의 `glfw` 패키지와 conda-forge 의 `moltenvk 1.4.2` 를 대신 썼다.
- `host_setup.sh` 전체와 systemd 유닛은 실제 외부 호스트에서 실행해 보지 못했다. 스크립트 문법 검사와 구성 단계별 실행(툴체인 점검, 시드, 설정 로드)만 했다.
- 수정된 ADW 를 실제 모델로 구동해 보지 않았다. 검증은 단위·통합 테스트(스크립트된 모델)까지다. 실제 동작은 3차 테스트에서 확인된다.
- Claude 구독 한도로 인한 정지(2차 테스트 105.5시간)는 코드로 줄일 수 없다. 낭비된 턴(자동 수락 뒤 반려, 충돌 재작업, 중복 지시)을 줄이는 수정이 간접 효과를 낼 것으로 예상하지만 측정값은 없다.
- 에이전트 조직이 C++·Vulkan 게임을 2주 안에 완성할 수 있는지는 모른다. 2차 테스트(Python)는 2주에 M1 만 병합했다.
- 클라우드 VM 의 시간당 요금은 확인하지 못했다.

## 10. 출처

- Zig 교차 컴파일, 네 대상 빌드, Wine 실행: 이 세션에서 실행한 `scripts/test3/toolchain_check/check.sh`, `scripts/test3/rehearsal/run.sh` 의 출력
- PyInstaller 교차 컴파일 미지원: [PyInstaller FAQ](https://github.com/pyinstaller/pyinstaller/wiki/FAQ)
- python-build-standalone 과 교차 패키징 배경: [Astral 문서](https://docs.astral.sh/python-build-standalone/building/)
- Claude Code 헤드리스 인증(`claude setup-token`, `CLAUDE_CODE_OAUTH_TOKEN`, 1년 토큰): [Claude Code 인증 문서](https://code.claude.com/docs/en/authentication)
- Oracle Always Free 사양과 축소 보도: [Oracle Always Free Resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm), [InfoQ](https://www.infoq.com/news/2026/07/oracle-cloud-free-tier-limits/), [Linuxiac](https://linuxiac.com/oracle-quietly-cuts-free-tier-ampere-a1-resources-in-half/), [terminalbytes](https://terminalbytes.com/oracle-cloud-free-tier-changes-2026/)
- Oracle 유휴 회수 기준: [oracommit 정리](https://oracommit.blogspot.com/2026/02/understanding-oci-always-free-compute.html)
- Oracle 용량 부족 사례: [oci-arm-host-capacity](https://github.com/oeufmeister/oci-arm-host-capacity)
- Google Cloud 무료 등급과 크레딧: [cloud.google.com/free](https://cloud.google.com/free?hl=lt), [GCP Free Tier 2026 정리](https://agentdeals.dev/gcp-free-tier-2026), [bestusavps 정리](https://bestusavps.pages.dev/deals/google-cloud-free)
- AWS Free plan(2025-07-15 이후): [AWS 발표](https://aws.amazon.com/about-aws/whats-new/2025/07/aws-free-tier-credits-month-free-plan), [AWS News Blog](https://aws.amazon.com/blogs/aws/aws-free-tier-update-new-customers-can-get-started-and-explore-aws-with-up-to-200-in-credits)
- Azure 무료 계정: [Azure 무료 계정 안내](https://azure.microsoft.com/en-us/pricing/purchase-options/azure-account), [Microsoft Q&A: B1s 생성 불가](https://learn.microsoft.com/en-us/answers/questions/5809104/unable-to-create-vms-in-any-region-for-this-size-u)
- 무료 VPS 비교: [klymentiev 정리](https://klymentiev.com/blog/free-vps), [freetier.co](https://freetier.co/articles/cloud-provider-free-tiers-2026)
- macOS 무료 CI 분(Mac 실행 확인의 대안): [Codemagic 무료 등급 정리](https://agentdeals.dev/vendor/codemagic)
- GLFW 의 MoltenVK 지원: [GLFW 커밋](https://github.com/glfw/glfw/commit/6c29667df27495e3d179e41b57dd334315af2f8d)
- 2차 테스트 수치: `docs/test2/REPORT.md`, `docs/test2/report/summary.json`

# AutoFactory 프로젝트 규칙

이 문서는 모든 에이전트가 따르는 규칙이다. 빌드에 관한 세부 사항은 `.adw/rules/build.md` 에 있다.

## 제품

- 2D 자동화·건설 게임(자원 채굴, 컨베이어 물류, 가공·조립, 연구, 목표 달성).
- 언어는 C++20, 그래픽스 API 는 Vulkan 하나다. OpenGL, DirectX, Metal 을 직접 호출하는 코드를 넣지 않는다.
  macOS 에서는 MoltenVK 를 통해 같은 Vulkan 코드가 실행된다.
- 창과 입력은 GLFW, Vulkan 함수 로딩은 volk 를 쓴다. 그 밖의 외부 라이브러리는 `third_party/` 에 이미 있는 것만 쓴다.
- 최종 산출물은 Linux x86_64, Windows x86_64, macOS(arm64 와 x86_64) 실행 파일 묶음이다.

## 디렉터리

| 경로 | 내용 |
|---|---|
| `src/sim/` | 시뮬레이션 코어. Vulkan·GLFW 를 포함하지 않는다. 결정적이며 단위 테스트 대상이다 |
| `src/render/` | Vulkan 렌더러. 창(swapchain)과 오프스크린 두 대상을 지원한다 |
| `src/platform/` | 창과 입력(GLFW) |
| `src/app/` | `main` 과 실행 모드(`--headless`, `--screenshot`, `--demo`) |
| `shaders/` | GLSL 소스. 빌드 때 `glslangValidator` 로 SPIR-V 로 컴파일한다 |
| `assets/` | 데이터 파일(레시피, 밸런스)과 그림 |
| `tests/` | `ctest` 로 실행하는 테스트 |
| `tools/` | `package.py` 등 스크립트 |
| `docs/` | 설계 문서와 사용 설명서(한국어) |

다음 경로는 고치지 않는다: `third_party/`, `cmake/toolchains/`, `tools/zig/`, `tools/verify_build.py`, `.adw/`.

## 코드

- 시뮬레이션은 고정 틱(초당 60틱)이며 같은 시드와 같은 입력이면 같은 상태가 된다. 부동소수점 누적, 순서가
  정해지지 않은 컨테이너 순회, 시계·난수 장치에 의존하지 않는다.
- `src/sim/` 의 공개 인터페이스는 헤더에 선언하고, 다른 작업이 의존하는 이름과 시그니처는 계약(contracts)에 적힌
  그대로 구현한다.
- 경고는 오류로 취급한다(`-Wall -Wextra -Werror`, 외부 라이브러리 헤더는 SYSTEM 포함).
- 기능을 추가하면 테스트를 함께 추가한다. 테스트를 지우거나 건너뛰게 해서 통과시키지 않는다.
- 값(레시피, 속도, 비용)은 코드에 박지 않고 `assets/` 의 데이터 파일에서 읽는다.

## 문서

- 한 주제에 문서 하나를 둔다. 같은 주제의 새 파일을 만들지 않고 기존 파일을 고친다.
- 검증 기록은 `docs/qa/REPORT.md` 한 파일에 최신 상태로 유지한다. 날짜나 회차를 붙인 사본을 만들지 않는다.
- 작업 범위 밖의 파일을 지우거나 다시 쓰지 않는다.
- 문서에 적는 수치(테스트 개수, 틱 수, 성능)는 그 작업에서 실제로 실행한 명령의 출력에서 가져온다.

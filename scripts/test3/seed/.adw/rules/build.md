# 빌드 계약

병합 게이트와 진행 보고가 이 문서의 명령을 그대로 실행한다. 명령의 이름, 인자, 출력 위치를 바꾸지 않는다.

## 1. 명령

| 명령 | 해야 하는 일 |
|---|---|
| `cmake --preset linux` | `build/linux` 에 Ninja 빌드 구성(Release). 호스트 컴파일러 사용 |
| `cmake --build --preset linux` | `build/linux/autofactory` 와 테스트 실행 파일 생성 |
| `ctest --preset linux` | 모든 테스트 실행. GPU 와 디스플레이 없이 통과해야 한다 |
| `./build/linux/autofactory --headless --ticks N --seed S [--demo]` | 창과 Vulkan 없이 시뮬레이션만 N틱 실행. 마지막 줄에 `state-hash: <16진수>` 를 출력하고 종료 코드 0 |
| `./build/linux/autofactory --screenshot FILE.ppm --ticks N --seed S [--demo] [--width W --height H]` | N틱 실행 후 화면 한 장을 오프스크린 Vulkan 으로 그려 PPM(P6, 8비트)으로 저장하고 종료 코드 0. 창을 만들지 않는다 |
| `./build/linux/autofactory` | 창을 열고 게임 실행 |
| `python3 tools/package.py --all` | `dist/` 에 세 플랫폼 묶음 생성(3절) |
| `python3 tools/verify_build.py --dist dist` | 묶음 검사(4절). 게이트는 같은 검사를 호스트 쪽 사본으로 실행한다 |

- `--demo` 는 정해진 순서로 건물을 배치하는 자동 플레이다. 진행 보고의 화면 캡처는 `--demo` 로 찍으므로, 그 시점까지
  구현된 기능(채굴기, 컨베이어, 가공 기계, HUD 등)이 화면에 보이도록 데모 순서를 함께 갱신한다.
- 같은 `--seed`, `--ticks`, `--demo` 조합의 `state-hash` 는 실행할 때마다, 그리고 세 플랫폼에서 같아야 한다.
- `--headless` 와 `ctest` 는 Vulkan 라이브러리를 열지 않는다. Vulkan 은 volk 로 실행 중에 로드하고(링크 시점 의존 없음),
  로드 실패는 `--screenshot` 과 창 모드에서만 오류다.

## 2. 호스트 환경

- 빌드 호스트는 Linux 한 대다. GitHub Actions 등 외부 CI 는 쓰지 않는다. Windows·macOS 기계와 Apple SDK 도 없다.
- 호스트에는 GPU 가 없다. Vulkan 은 Mesa 의 소프트웨어 드라이버(lavapipe)로 실행된다(`VK_ICD_FILENAMES` 가 설정되어 있다).
  렌더러는 Vulkan 1.1 기능만 쓰고, 확장과 기능은 사용 전에 장치에 물어본다.
- 사용할 수 있는 도구: `cmake`(3.25 이상), `ninja`, 호스트 C++ 컴파일러, `glslangValidator`, `python3`, Zig 0.13(`tools/zig/*`).
- 컴파일러는 둘이다. `linux` 프리셋은 호스트 컴파일러(테스트 호스트는 Ubuntu 22.04 의 g++ 11)를, 묶음은 Zig 0.13 의
  clang 18 과 libc++ 를 쓴다. 두 컴파일러 모두에서 빌드되는 코드만 쓴다. g++ 11 에는 `<format>` 이 없다.
- 호스트는 작고 느리다(테스트 호스트: vCPU 2개, 메모리 1 GB). Zig 는 대상과 최적화 수준의 조합마다 C++ 표준 라이브러리를
  처음 한 번 빌드해 캐시하며, 이 호스트에서는 그 한 번에 6~14분이 걸린다. 캐시는 사용자 단위(`~/.cache/zig`)여서 작업
  트리가 달라도 공유된다. `Release`(-O3)와 CMake 의 컴파일러 확인(최적화 없음)에 쓰이는 조합은 이미 캐시되어 있다.
  다른 최적화 수준을 쓰면 그 조합을 다시 빌드한다.
- Windows 묶음은 Wine 으로 실행해 검사한다(테스트 호스트에 설치되어 있다). Wine 이 없는 호스트에서는 파일 형식만 검사한다.

## 3. 세 플랫폼 묶음

`tools/package.py --all` 은 아래 네 대상을 교차 빌드해 `dist/` 에 묶음을 만든다. 교차 컴파일러는 Zig 이며
`cmake/toolchains/zig-<대상>.cmake` 를 `CMAKE_TOOLCHAIN_FILE` 로 지정한다(이 파일들과 `tools/zig/*` 는 고치지 않는다).

| 대상 | 툴체인 파일 | 산출물 |
|---|---|---|
| Linux x86_64 | `zig-linux-x86_64.cmake` | `dist/autofactory-<버전>-linux-x86_64.tar.gz` 안에 `autofactory`(ELF) 와 `assets/` |
| Windows x86_64 | `zig-windows-x86_64.cmake` | `dist/autofactory-<버전>-windows-x86_64.zip` 안에 `autofactory.exe`(PE) 와 `assets/` |
| macOS arm64, x86_64 | `zig-macos-arm64.cmake`, `zig-macos-x86_64.cmake` | `dist/autofactory-<버전>-macos-<arch>.zip` 두 개(또는 universal 하나) 안에 `AutoFactory.app` |

테스트 호스트에서 리허설로 확인한 방법이다. 점검용 C++20 + Vulkan + GLFW 프로그램을 이 저장소의 `third_party/` 와
툴체인으로 아래와 같이 빌드해, `linux` 프리셋 빌드와 네 대상의 묶음을 만들고 4절의 검사를 통과시켰다. Linux 묶음과
Windows 묶음(Wine)은 같은 `state-hash` 를 냈고 소프트웨어 Vulkan 으로 오프스크린 그림을 그렸다. macOS 묶음은 Linux 에서
실행할 수 없어 구성과 파일 형식만 확인했다.

- 공통: Vulkan 은 링크하지 않는다. `VK_NO_PROTOTYPES` 를 정의하고 volk(`volkInitialize`)로 로드한다.
- GLFW(Linux, Windows): `third_party/glfw` 를 `add_subdirectory` 로 넣어 정적 라이브러리로 빌드한다.
  `GLFW_BUILD_WAYLAND`, `GLFW_BUILD_DOCS`, `GLFW_BUILD_TESTS`, `GLFW_BUILD_EXAMPLES`, `GLFW_INSTALL` 을 끈다.
  호스트에 Wayland 개발 패키지가 없어 Wayland 를 켜면 구성이 실패한다.
- Linux, `linux` 프리셋(호스트 컴파일러): GLFW 의 `find_package(X11)` 이 호스트에 설치된 X11 개발 헤더를 찾는다.
- Linux 묶음(Zig, glibc 2.28 대상이라 배포판을 가리지 않는다): 교차 빌드는 호스트의 `/usr/include` 를 읽지 않는다.
  GLFW 의 X11 백엔드가 쓰는 헤더는 `third_party/x11/include` 에 있다. GLFW 를 넣기 전에 캐시 변수
  `X11_X11_INCLUDE_PATH`, `X11_Xrandr_INCLUDE_PATH`, `X11_Xinerama_INCLUDE_PATH`, `X11_Xkb_INCLUDE_PATH`,
  `X11_Xcursor_INCLUDE_PATH`, `X11_Xi_INCLUDE_PATH`, `X11_Xshape_INCLUDE_PATH` 를 그 경로로, `X11_X11_LIB` 를 빈 값이
  아닌 문자열로 지정한다. GLFW 3.4 는 X11 라이브러리를 실행 중에 열기 때문에 링크하는 X11 라이브러리는 없다.
- Windows 묶음: 링크 옵션에 `-static` 을 넣어 런타임 DLL 이 필요 없게 한다. 실행 시 `vulkan-1.dll` 은 그래픽
  드라이버가 제공한다.
- macOS 묶음: GLFW 는 Objective-C 소스라 Apple SDK 없이는 빌드할 수 없다. 공식 빌드
  `third_party/prebuilt/macos/glfw/lib-arm64/libglfw.3.dylib`(x86_64 는 `lib-x86_64`)에 직접 링크하고, 실행 파일에
  rpath `@executable_path/../Frameworks` 를 준다. `AutoFactory.app/Contents/Frameworks/` 에 그 `libglfw.3.dylib` 와
  `third_party/prebuilt/macos/moltenvk/libMoltenVK.dylib`(arm64 와 x86_64 를 함께 담은 파일)를 복사한다. volk 가
  `libMoltenVK.dylib` 를 찾도록 로드 경로에 번들의 Frameworks 를 포함한다. `Contents/Info.plist` 와
  `Contents/MacOS/autofactory`, `Contents/Resources/assets/` 를 둔다.
- 인스턴스 생성 시 macOS 에서는 `VK_KHR_portability_enumeration` 확장과
  `VK_INSTANCE_CREATE_ENUMERATE_PORTABILITY_BIT_KHR` 플래그를, 장치 생성 시 지원되면 `VK_KHR_portability_subset` 을 켠다.
- GLFW 에 Vulkan 로더를 알려 준다: `glfwInitVulkanLoader(vkGetInstanceProcAddr)` 를 `glfwInit` 전에 호출한다.
- 실행 파일은 자기 위치를 기준으로 `assets/` 를 찾는다(Linux·Windows 는 실행 파일 옆, macOS 는 `../Resources/assets`).

## 4. 묶음 검사가 보는 것

- 세 플랫폼의 묶음이 `dist/` 에 있고, 실행 파일의 형식과 아키텍처가 맞는다(ELF x86_64, PE x86_64, Mach-O arm64 와 x86_64).
- Linux 묶음을 풀어 `--headless --ticks 300 --seed 1` 과 `--screenshot` 을 실행한다. 종료 코드 0, 그림은 두 색 이상.
- Windows 묶음은 호스트에 Wine 이 있으면 같은 방식으로 실행한다.
- macOS 묶음은 Linux 에서 실행할 수 없으므로 구성만 본다: `Info.plist`, `Contents/MacOS/autofactory`,
  `Contents/Frameworks/libMoltenVK.dylib`, `Contents/Frameworks/libglfw.3.dylib`.

## 5. 화면 확인

- 병합 게이트의 마지막 단계는 `--screenshot` 이 만든 그림을 모델이 직접 보고 run 지시의 "화면 기준"과 대조한다. 분명히
  어긋난 기준이 있으면 병합하지 않는다.
- 그림이 "빈 화면이 아니다"(두 색 이상)는 것은 올바르게 그렸다는 증거가 아니다. 정점 순서가 틀려 화면을 가로지르는
  삼각형만 그려도 그 검사는 통과한다.
- Worker 는 `view_image` 도구로 그림 파일(PPM, PNG)을 직접 볼 수 있다. 화면에 보이는 것을 만들거나 고친 작업, 그것을
  검증하는 작업은 `--screenshot` 으로 그림을 만들어 직접 보고, 본 것을 제출 요약에 적는다.
- 오프스크린 렌더링 테스트는 그려야 할 것이 그 자리에 그려졌는지를 확인한다(예: 타일 칸 가운데의 픽셀 색).

## 6. 외부 라이브러리

`third_party/VERSIONS.json` 에 출처, 버전, 받은 파일의 SHA-256 이 있다. 새 라이브러리가 필요하면 추가하지 말고
작업 결과의 `notes` 에 이유와 함께 적는다(운영자가 판단한다).

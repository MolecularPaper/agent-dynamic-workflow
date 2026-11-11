# 진행 보고 0001

- 작성 시각(UTC): 2026-11-11T09:47:20+00:00

## 1. 마일스톤

| 마일스톤 | 제목 | 상태 | run |
|---|---|---|---|
| M1 | 뼈대와 세 플랫폼 빌드 파이프라인 | 진행 중 | `r20260101-000000-0000` |
| M2 | 생산 체인, 물류, 저장과 불러오기 | 대기 | `-` |
| M3 | 화면, 조작, HUD | 대기 | `-` |
| M4 | 연구, 목표, 튜토리얼, 밸런스 | 대기 | `-` |
| M5 | QA, 성능, 릴리스 v0.1 | 대기 | `-` |
| M6 | 보완과 v1.0 | 대기 | `-` |

## 2. 현재 run

- run: `r20260101-000000-0000`, 상태: 완료
- 작업 항목: 승인 0 / 전체 0
- 메시지 0건, 비용(명목) $0.00, 오류 0건, 에스컬레이션 0건
- 검토 한도 중재 0건, 한도에서 수락된 검토 0건, 배달 실패 메시지 0건

### 확인이 필요한 사항

- 리허설: ADW 런타임과 모델 호출 없이 점검용 프로그램으로 실행한 결과입니다. 게임이 아닙니다.

## 3. 이번 보고의 변경 사항

직전 보고 이후 run 브랜치에 커밋 1건이 추가되었습니다(최근 1건 표시).

```
cd8b629 rehearsal project
```

변경된 파일:

```
CMakeLists.txt                                                  |    25 +
 CMakePresets.json                                               |     9 +
 assets/README.txt                                               |     1 +
 src/main.cpp                                                    |   357 +
 third_party/include/GLFW/glfw3.h                                |  5936 +++++++
 third_party/include/GLFW/glfw3native.h                          |   634 +
 third_party/include/vk_video/vulkan_video_codec_h264std.h       |   312 +
 .../include/vk_video/vulkan_video_codec_h264std_decode.h        |    77 +
 .../include/vk_video/vulkan_video_codec_h264std_encode.h        |   147 +
 third_party/include/vk_video/vulkan_video_codec_h265std.h       |   446 +
 .../include/vk_video/vulkan_video_codec_h265std_decode.h        |    67 +
 .../include/vk_video/vulkan_video_codec_h265std_encode.h        |   157 +
 third_party/include/vk_video/vulkan_video_codecs_common.h       |    36 +
 third_party/include/vulkan/vk_icd.h                             |   244 +
 third_party/include/vulkan/vk_layer.h                           |   189 +
 third_party/include/vulkan/vk_platform.h                        |    84 +
 third_party/include/vulkan/vulkan.cppm                          |  4741 +++++
 third_party/include/vulkan/vulkan.h                             |    99 +
 third_party/include/vulkan/vulkan.hpp                           | 19955 ++++++++++++++++++++++
 third_party/include/vulkan/vulkan_android.h                     |   153 +
 third_party/include/vulkan/vulkan_beta.h                        |   216 +
 third_party/include/vulkan/vulkan_core.h                        | 19371 +++++++++++++++++++++
 third_party/include/vulkan/vulkan_directfb.h                    |    55 +
 third_party/include/vulkan/vulkan_enums.hpp                     |  7330 ++++++++
 third_party/include/vulkan/vulkan_extension_inspection.hpp      |  2911 ++++
 third_party/include/vulkan/vulkan_format_traits.hpp             |  7669 +++++++++
 third_party/include/vulkan/vulkan_fuchsia.h                     |   262 +
 third_party/include/vulkan/vulkan_funcs.hpp                     | 23721 ++++++++++++++++++++++++++
 third_party/include/vulkan/vulkan_ggp.h                         |    60 +
 third_party/include/vulkan/vulkan_handles.hpp                   | 16191 ++++++++++++++++++
 ...
 56 files changed, 295891 insertions(+)
```

## 4. 화면 캡처

### 시작 화면(0틱)

![시작 화면(0틱)](img/0001-rehearsal-start.png)

캡처 명령: `./build/linux/autofactory --screenshot build/report-start.ppm --ticks 0 --seed 1 --demo` (커밋 `cd8b6296ee33`, 호스트의 소프트웨어 Vulkan 드라이버로 렌더링)

### 데모 600틱(10초) 진행 후

![데모 600틱(10초) 진행 후](img/0001-rehearsal-t600.png)

캡처 명령: `./build/linux/autofactory --screenshot build/report-600.ppm --ticks 600 --seed 1 --demo` (커밋 `cd8b6296ee33`, 호스트의 소프트웨어 Vulkan 드라이버로 렌더링)

### 데모 6000틱(100초) 진행 후

![데모 6000틱(100초) 진행 후](img/0001-rehearsal-t6000.png)

캡처 명령: `./build/linux/autofactory --screenshot build/report-6000.ppm --ticks 6000 --seed 1 --demo` (커밋 `cd8b6296ee33`, 호스트의 소프트웨어 Vulkan 드라이버로 렌더링)

## 5. 병합 게이트 결과

- 대상: `adw/r20260101-000000-0000/_base` @ `cd8b6296ee33`, 결과: 통과

| 명령 | 종료 코드 | 소요(초) |
|---|---|---|
| `cmake --preset linux` | 0 | 0.9 |
| `cmake --build --preset linux` | 0 | 2.9 |
| `ctest --preset linux` | 0 | 0.4 |
| `./build/linux/autofactory --headless --ticks 2000 --seed 1 --demo` | 0 | 0.0 |
| `./build/linux/autofactory --screenshot build/gate.ppm --ticks 600 --seed 1 --demo` | 0 | 0.0 |
| `python3 tools/package.py --all` | 0 | 56.8 |
| `python3 <adw>/scripts/test3/verify_build.py --dist dist --json build/verify.json` | 0 | 8.2 |

# The rehearsal project: the toolchain check program under the game's name, built the way the build contract
# asks (seed/.adw/rules/build.md), so the gate, the archive verification and the progress report run on real
# binaries for the three platforms. It is not the game and nothing of it is given to the organization.
cmake_minimum_required(VERSION 3.25)
project(autofactory CXX)
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_executable(autofactory src/main.cpp)
target_include_directories(autofactory SYSTEM PRIVATE third_party/include)
if(WIN32)
  target_link_libraries(autofactory PRIVATE "${CMAKE_SOURCE_DIR}/third_party/prebuilt/windows/libglfw3dll.a")
  target_link_options(autofactory PRIVATE -static)
elseif(APPLE)
  target_link_libraries(autofactory PRIVATE "${CMAKE_SOURCE_DIR}/third_party/prebuilt/macos/${CMAKE_SYSTEM_PROCESSOR}/libglfw.3.dylib")
  set_target_properties(autofactory PROPERTIES BUILD_RPATH "@executable_path/../Frameworks")
else()
  target_link_libraries(autofactory PRIVATE /usr/lib/x86_64-linux-gnu/libglfw.so.3 dl)
endif()

enable_testing()
add_test(NAME headless_is_deterministic COMMAND autofactory --headless --ticks 500 --seed 7 --demo)
set_tests_properties(headless_is_deterministic PROPERTIES PASS_REGULAR_EXPRESSION "state-hash: [0-9a-f]+")
add_test(NAME offscreen_picture COMMAND autofactory --screenshot ctest.ppm --ticks 60 --seed 7 --demo)

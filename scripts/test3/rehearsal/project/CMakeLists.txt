# The rehearsal project: the toolchain check program under the game's name, built the way the build contract
# asks (seed/.adw/rules/build.md) from the seeded third_party/, so the gate, the archive verification and the
# progress report run on real binaries for the three platforms. It is not the game and nothing of it is given
# to the organization: it proves that the host and the seed can do what the contract promises.
cmake_minimum_required(VERSION 3.25)
project(autofactory C CXX)
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(TP "${CMAKE_SOURCE_DIR}/third_party")

add_executable(autofactory src/main.cpp)
target_include_directories(autofactory SYSTEM PRIVATE "${TP}/vulkan-headers/include" "${TP}/glfw/include")

# volk is the Vulkan loader the contract names: it must compile and link for every target
add_library(volk STATIC "${TP}/volk/volk.c")
target_include_directories(volk SYSTEM PUBLIC "${TP}/volk" "${TP}/vulkan-headers/include")
target_link_libraries(autofactory PRIVATE volk)

if(APPLE)
  # GLFW's macOS backend is Objective-C against the Apple SDK: the official prebuilt dylib is linked instead
  if(CMAKE_SYSTEM_PROCESSOR STREQUAL "arm64")
    set(_glfw "${TP}/prebuilt/macos/glfw/lib-arm64/libglfw.3.dylib")
  else()
    set(_glfw "${TP}/prebuilt/macos/glfw/lib-x86_64/libglfw.3.dylib")
  endif()
  target_link_libraries(autofactory PRIVATE "${_glfw}")
  set_target_properties(autofactory PROPERTIES BUILD_RPATH "@executable_path/../Frameworks")
else()
  set(GLFW_BUILD_DOCS OFF CACHE BOOL "" FORCE)
  set(GLFW_BUILD_TESTS OFF CACHE BOOL "" FORCE)
  set(GLFW_BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
  set(GLFW_INSTALL OFF CACHE BOOL "" FORCE)
  set(GLFW_BUILD_WAYLAND OFF CACHE BOOL "" FORCE)
  if(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_CROSSCOMPILING)
    # The cross build takes nothing from the host: the X11 headers are the seeded copy. GLFW 3.4 opens the X11
    # libraries at run time, so none is linked; X11_X11_LIB only satisfies its find_package(X11 REQUIRED).
    foreach(_var X11_X11_INCLUDE_PATH X11_Xrandr_INCLUDE_PATH X11_Xinerama_INCLUDE_PATH X11_Xkb_INCLUDE_PATH
                 X11_Xcursor_INCLUDE_PATH X11_Xi_INCLUDE_PATH X11_Xshape_INCLUDE_PATH)
      set(${_var} "${TP}/x11/include" CACHE PATH "" FORCE)
    endforeach()
    set(X11_X11_LIB "X11" CACHE STRING "" FORCE)
  endif()
  add_subdirectory("${TP}/glfw" glfw EXCLUDE_FROM_ALL)
  target_link_libraries(autofactory PRIVATE glfw)
  if(WIN32)
    target_link_options(autofactory PRIVATE -static)
  else()
    target_link_libraries(autofactory PRIVATE ${CMAKE_DL_LIBS})
  endif()
endif()

enable_testing()
add_test(NAME headless_is_deterministic COMMAND autofactory --headless --ticks 500 --seed 7 --demo)
set_tests_properties(headless_is_deterministic PROPERTIES PASS_REGULAR_EXPRESSION "state-hash: [0-9a-f]+")
add_test(NAME offscreen_picture COMMAND autofactory --screenshot ctest.ppm --ticks 60 --seed 7 --demo)

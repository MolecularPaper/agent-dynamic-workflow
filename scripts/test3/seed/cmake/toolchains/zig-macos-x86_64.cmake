# macOS x86_64, macOS 11 or later. No Apple SDK is used: the program links against libSystem (built into Zig) and
# the prebuilt dylibs in third_party/ (GLFW, MoltenVK), which are copied into the .app bundle.
set(CMAKE_SYSTEM_NAME Darwin)
set(CMAKE_SYSTEM_PROCESSOR x86_64)
set(ZIG_TARGET x86_64-macos.11.0)
set(CMAKE_OSX_SYSROOT "" CACHE STRING "" FORCE)
set(CMAKE_OSX_DEPLOYMENT_TARGET "" CACHE STRING "" FORCE)
set(CMAKE_OSX_ARCHITECTURES "" CACHE STRING "" FORCE)
include("${CMAKE_CURRENT_LIST_DIR}/zig-common.cmake")

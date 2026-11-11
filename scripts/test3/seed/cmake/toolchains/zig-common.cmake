# Shared part of the Zig cross toolchains (included by zig-<target>.cmake, which sets ZIG_TARGET first).
#
# `zig cc` is clang with the libc and libc++ of every target built in, so one Linux host builds the Linux,
# Windows and macOS binaries without a Windows or macOS machine, a sysroot or an Apple SDK. Zig comes from the
# `ziglang` Python package (pip install ziglang==0.13.0); tools/zig/* are one-line wrappers around it because
# CMake wants a single executable per tool.
get_filename_component(_ZIG_TOOLS "${CMAKE_CURRENT_LIST_DIR}/../../tools/zig" ABSOLUTE)
set(CMAKE_C_COMPILER "${_ZIG_TOOLS}/cc")
set(CMAKE_CXX_COMPILER "${_ZIG_TOOLS}/c++")
set(CMAKE_C_COMPILER_TARGET "${ZIG_TARGET}")
set(CMAKE_CXX_COMPILER_TARGET "${ZIG_TARGET}")
set(CMAKE_AR "${_ZIG_TOOLS}/ar" CACHE FILEPATH "" FORCE)
set(CMAKE_RANLIB "${_ZIG_TOOLS}/ranlib" CACHE FILEPATH "" FORCE)
# Nothing of the build host belongs in a cross build: headers and libraries come from third_party/ only.
set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)

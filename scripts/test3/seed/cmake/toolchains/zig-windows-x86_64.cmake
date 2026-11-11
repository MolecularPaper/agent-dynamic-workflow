# Windows x86_64 (MinGW-w64 ABI, the runtime is linked statically: the .exe needs no redistributable).
set(CMAKE_SYSTEM_NAME Windows)
set(CMAKE_SYSTEM_PROCESSOR x86_64)
set(ZIG_TARGET x86_64-windows-gnu)
include("${CMAKE_CURRENT_LIST_DIR}/zig-common.cmake")

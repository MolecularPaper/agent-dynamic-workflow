"""Print a .def file for a PE DLL: the names it exports. `zig dlltool` turns it into the import library that
a MinGW-ABI link needs (the DLL of a prebuilt GLFW ships without one).

    pe_exports.py glfw3.dll glfw3.dll > glfw3.def
"""

from __future__ import annotations

import struct
import sys


def exports(path: str) -> list[str]:
    data = open(path, "rb").read()
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError(f"{path} is not a PE file")
    sections_count = struct.unpack_from("<H", data, pe + 6)[0]
    optional_size = struct.unpack_from("<H", data, pe + 20)[0]
    optional = pe + 24
    directories = optional + (112 if struct.unpack_from("<H", data, optional)[0] == 0x20B else 96)
    export_rva = struct.unpack_from("<I", data, directories)[0]
    sections = [struct.unpack_from("<8sIIII", data, optional + optional_size + i * 40) for i in range(sections_count)]

    def offset(rva: int) -> int:
        for _, virtual_size, virtual_address, raw_size, raw in sections:
            if virtual_address <= rva < virtual_address + max(virtual_size, raw_size):
                return rva - virtual_address + raw
        raise ValueError(f"RVA {rva:#x} is in no section")

    table = offset(export_rva)
    count = struct.unpack_from("<I", data, table + 24)[0]
    names = offset(struct.unpack_from("<I", data, table + 32)[0])
    found = []
    for i in range(count):
        start = offset(struct.unpack_from("<I", data, names + 4 * i)[0])
        found.append(data[start:data.index(b"\0", start)].decode())
    return found


if __name__ == "__main__":
    print("LIBRARY " + sys.argv[2])
    print("EXPORTS")
    print("\n".join(exports(sys.argv[1])))

#!/usr/bin/env python3
"""Cross-build the four targets with the seeded Zig toolchains and pack the three platform archives into dist/
(the rehearsal project's implementation of `python3 tools/package.py --all` from the build contract)."""

from __future__ import annotations

import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.0.1"
TARGETS = {"linux-x86_64": "x86_64", "windows-x86_64": "x86_64", "macos-arm64": "arm64", "macos-x86_64": "x86_64"}
PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>AutoFactory</string>
<key>CFBundleIdentifier</key><string>dev.adw.autofactory</string>
<key>CFBundleExecutable</key><string>autofactory</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>{version}</string>
<key>LSMinimumSystemVersion</key><string>11.0</string>
<key>NSHighResolutionCapable</key><true/>
</dict></plist>
"""


def build(target: str) -> Path:
    out = ROOT / "build" / f"pkg-{target}"
    for argv in (["cmake", "-S", str(ROOT), "-B", str(out), "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release",
                  f"-DCMAKE_TOOLCHAIN_FILE={ROOT / 'cmake' / 'toolchains' / f'zig-{target}.cmake'}"],
                 ["cmake", "--build", str(out)]):
        subprocess.run(argv, check=True, stdout=subprocess.DEVNULL)
    return out


def zip_tree(root: Path, archive: Path) -> None:
    """A zip that keeps the executable bits (a macOS bundle whose program is not executable does not start)."""
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(root.rglob("*")):
            if path.is_dir():
                continue
            info = zipfile.ZipInfo.from_file(path, path.relative_to(root.parent).as_posix())
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IMODE(path.stat().st_mode) | stat.S_IFREG) << 16
            z.writestr(info, path.read_bytes())


def main() -> int:
    if "--all" not in sys.argv:
        print("usage: package.py --all")
        return 2
    dist, stage = ROOT / "dist", ROOT / "build" / "stage"
    shutil.rmtree(dist, ignore_errors=True)
    shutil.rmtree(stage, ignore_errors=True)
    dist.mkdir(parents=True)
    prebuilt = ROOT / "third_party" / "prebuilt"
    for target, arch in TARGETS.items():
        out = build(target)
        name = f"autofactory-{VERSION}-{target}"
        if target.startswith("linux"):
            root = stage / name
            root.mkdir(parents=True)
            shutil.copy2(out / "autofactory", root / "autofactory")
            shutil.copytree(ROOT / "assets", root / "assets")
            with tarfile.open(dist / f"{name}.tar.gz", "w:gz") as t:
                t.add(root, arcname=name)
        elif target.startswith("windows"):
            root = stage / name
            root.mkdir(parents=True)
            shutil.copy2(out / "autofactory.exe", root / "autofactory.exe")  # GLFW and the runtime are linked in
            shutil.copytree(ROOT / "assets", root / "assets")
            zip_tree(root, dist / f"{name}.zip")
        else:
            contents = stage / name / "AutoFactory.app" / "Contents"
            (contents / "MacOS").mkdir(parents=True)
            (contents / "Frameworks").mkdir()
            shutil.copy2(out / "autofactory", contents / "MacOS" / "autofactory")
            (contents / "MacOS" / "autofactory").chmod(0o755)
            shutil.copy2(prebuilt / "macos" / "glfw" / f"lib-{arch}" / "libglfw.3.dylib", contents / "Frameworks" / "libglfw.3.dylib")
            shutil.copy2(prebuilt / "macos" / "moltenvk" / "libMoltenVK.dylib", contents / "Frameworks" / "libMoltenVK.dylib")
            shutil.copytree(ROOT / "assets", contents / "Resources" / "assets")
            (contents / "Info.plist").write_text(PLIST.format(version=VERSION), encoding="utf-8")
            zip_tree(stage / name / "AutoFactory.app", dist / f"{name}.zip")
        print("packed", name)
    return 0


if __name__ == "__main__":
    sys.exit(main())

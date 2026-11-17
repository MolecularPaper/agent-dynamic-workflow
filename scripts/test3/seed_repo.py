#!/usr/bin/env python3
"""Create the base branch of the third test run in the game repository.

"Start again from the beginning": the branch has no history and holds only what the organization is given to
start from, none of the second run's game code:

- ``.adw/`` (configuration, model catalog, the build contract), ``AGENTS.md``, ``README.md``, ``.gitignore``;
- the Zig cross toolchains (``cmake/toolchains``, ``tools/zig``) that were verified to build a C++20 + Vulkan
  program for Linux, Windows and macOS from one Linux host;
- ``tools/verify_build.py``, the archive check the merge gate runs (its copy; the gate uses its own);
- ``third_party/``: the pinned libraries of ``seed/third_party.json``, downloaded here, with their SHA-256;
- ``third_party/x11``: the X11 headers of this host's development packages. The Linux archive is cross-built
  against glibc 2.28 and takes nothing from the host, and GLFW's X11 backend does not compile without them.

    seed_repo.py --game <clone> --branch t3/main [--push] [--third-party <dir already populated>]
    seed_repo.py --game <clone> --branch t3/main --refresh [--push]     bring an existing seed branch up to date

The second run's branches (``main``, ``adw/*``) are not touched. ``--refresh`` adds a commit on top of the seed
branch and refuses a branch that already holds work of the organization.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import iso, run  # noqa: E402

SEED = HERE / "seed"
SEED_AUTHOR = "adw-test3"
X11_SOURCE = Path("/usr/include/X11")
X11_NEEDED = ("Xlib.h", "Xutil.h", "XKBlib.h", "Xcursor/Xcursor.h", "extensions/Xrandr.h", "extensions/Xinerama.h",
              "extensions/XInput2.h", "extensions/shape.h")  # what GLFW 3.4's X11 backend includes
X11_PACKAGES = "libx11-dev libxrandr-dev libxinerama-dev libxcursor-dev libxi-dev libxext-dev"


def members(archive: bytes, url: str) -> dict[str, bytes]:
    """Every regular file of a zip or tar archive, by its path inside the archive."""
    if url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            return {i.filename: z.read(i) for i in z.infolist() if not i.is_dir()}
    with tarfile.open(fileobj=io.BytesIO(archive)) as t:
        return {m.name: t.extractfile(m).read() for m in t.getmembers() if m.isfile()}  # type: ignore[union-attr]


def select(files: dict[str, bytes], package: dict) -> dict[str, bytes]:
    """The members a package entry asks for, keyed by their path under the package's target directory."""
    chosen: dict[str, bytes] = {}
    if "find" in package:  # by path suffix: the archive's layout changed between releases
        for suffix in package["find"]:
            hits = sorted((n for n in files if n.endswith(suffix)), key=len)
            if not hits:
                raise SystemExit(f"{package['name']}: nothing in the archive ends with {suffix!r}")
            chosen[Path(suffix).name] = files[hits[0]]
        return chosen
    strip = package.get("strip", "")
    for name, data in files.items():
        if not name.startswith(strip):
            continue
        rel = name[len(strip):]
        if any(rel == keep or (keep.endswith("/") and rel.startswith(keep)) for keep in package["keep"]):
            chosen[rel] = data
    missing = [keep for keep in package["keep"] if not any(r == keep or r.startswith(keep) for r in chosen)]
    if missing:
        raise SystemExit(f"{package['name']}: the archive has no {missing} under {strip!r}")
    return chosen


def fetch_third_party(tree: Path) -> None:
    manifest = json.loads((SEED / "third_party.json").read_text(encoding="utf-8"))
    versions = []
    for package in manifest["packages"]:
        print(f"third_party: {package['name']} {package['version']} <- {package['url']}")
        try:
            with urllib.request.urlopen(package["url"], timeout=300) as response:
                archive = response.read()
        except OSError as exc:
            raise SystemExit(f"{package['name']}: download failed ({exc}). Fix the URL in seed/third_party.json or pass "
                             "--third-party <dir> with the libraries already unpacked.") from exc
        chosen = select(members(archive, package["url"]), package)
        for rel, data in chosen.items():
            target = tree / package["to"] / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        versions.append({k: package[k] for k in ("name", "version", "license", "url")}
                        | {"sha256": hashlib.sha256(archive).hexdigest(), "files": len(chosen), "path": package["to"]})
    (tree / "third_party").mkdir(exist_ok=True)
    (tree / "third_party" / "VERSIONS.json").write_text(
        json.dumps({"fetched_at": iso(), "packages": versions}, indent=2) + "\n", encoding="utf-8")


def host_packages(files: list[Path]) -> dict[str, str]:
    """The Debian packages that own ``files`` with their versions ({} where dpkg is not the package manager)."""
    code, out = run(["dpkg", "-S", *map(str, files)])
    names = sorted({line.split(":")[0].strip() for line in out.splitlines() if ": /" in line}) if code in (0, 1) else []
    if not names:
        return {}
    code, out = run(["dpkg-query", "-W", "-f=${Package} ${Version}\n", *names])
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line) if code == 0 else {}


def add_x11_headers(tree: Path, source: Path | None = None) -> dict:
    """Copy the host's X11 headers to ``third_party/x11/include/X11`` and return their VERSIONS.json entry.

    They come from the distribution's development packages and not from upstream archives: Xlib's installed
    headers include files its build generates. Header-only, so one copy serves every Linux host."""
    source = source or X11_SOURCE
    missing = [name for name in X11_NEEDED if not (source / name).is_file()]
    if missing:
        raise SystemExit(f"the X11 headers {missing} are not installed under {source}. The Linux archive cannot be "
                         f"built without them: sudo apt-get install -y {X11_PACKAGES}")
    files = sorted(path for path in source.rglob("*") if path.is_file())
    root = tree / "third_party" / "x11"
    shutil.rmtree(root, ignore_errors=True)
    digest = hashlib.sha256()
    for path in files:
        rel = path.relative_to(source)
        data = path.read_bytes()
        (root / "include" / "X11" / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / "include" / "X11" / rel).write_bytes(data)
        digest.update(rel.as_posix().encode() + b"\0" + data)
    packages = host_packages(files)
    for name in packages:  # the licence texts travel with the headers
        notice = Path("/usr/share/doc") / name / "copyright"
        if notice.is_file():
            (root / "licenses").mkdir(exist_ok=True)
            shutil.copy2(notice, root / "licenses" / f"{name}.copyright")
    (root / "README.md").write_text(
        "# X11 headers\n\nCopied from the development packages of the host that created this branch "
        "(`scripts/test3/seed_repo.py` of ADW).\nThe Linux archive is cross-built against glibc 2.28 and must not "
        "read `/usr/include`; GLFW's X11 backend needs these headers.\nNo X11 library is linked: GLFW 3.4 opens "
        "them at run time.\n\n| Package | Version |\n|---|---|\n"
        + "".join(f"| {name} | {version} |\n" for name, version in sorted(packages.items())), encoding="utf-8")
    return {"name": "x11-headers", "version": "host packages", "license": "MIT/X11 and similar (third_party/x11/licenses)",
            "url": "copied from the development packages of the seed host", "packages": packages,
            "sha256": digest.hexdigest(), "files": len(files), "path": "third_party/x11"}


def record(tree: Path, entry: dict) -> None:
    """Put ``entry`` into third_party/VERSIONS.json, in place of an older one of the same name."""
    path = tree / "third_party" / "VERSIONS.json"
    versions = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"fetched_at": iso(), "packages": []}
    versions["packages"] = [p for p in versions["packages"] if p.get("name") != entry["name"]] + [entry]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(versions, indent=2) + "\n", encoding="utf-8")


def build_tree(tree: Path, third_party: Path | None, skip_third_party: bool) -> None:
    for source in sorted(SEED.rglob("*")):
        if source.is_dir() or source.name == "third_party.json":
            continue
        target = tree / source.relative_to(SEED)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    (tree / "tools").mkdir(exist_ok=True)
    shutil.copy2(HERE / "verify_build.py", tree / "tools" / "verify_build.py")
    shutil.copy2(HERE / "lib.py", tree / "tools" / "lib.py")
    if third_party is not None:
        shutil.copytree(third_party, tree / "third_party", dirs_exist_ok=True)
    elif not skip_third_party:
        fetch_third_party(tree)
    if not skip_third_party:
        record(tree, add_x11_headers(tree))


def seed_only(git: list[str], branch: str) -> bool:
    """True when every commit of ``branch`` is a seed commit: nothing of the organization would be overwritten."""
    code, out = run([*git, "log", "--format=%an", f"refs/heads/{branch}"])
    return code == 0 and set(out.split("\n")) - {""} <= {SEED_AUTHOR}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--game", type=Path, required=True, help="a clone of the game repository")
    ap.add_argument("--branch", default="t3/main")
    ap.add_argument("--third-party", type=Path, help="use this directory as third_party/ instead of downloading")
    ap.add_argument("--no-third-party", action="store_true", help="seed without third_party/ (a dry check of the rest)")
    ap.add_argument("--refresh", action="store_true",
                    help="the branch exists: add a commit that brings it to the current seed (its third_party is kept)")
    ap.add_argument("--push", action="store_true")
    args = ap.parse_args()
    git = ["git", "-C", str(args.game)]
    code, parent = run([*git, "rev-parse", "--verify", "-q", f"refs/heads/{args.branch}"])
    parent = parent.strip() if code == 0 else ""
    if parent and not args.refresh:
        print(f"{args.branch} already exists in {args.game}; nothing to do (--refresh brings it up to date)")
        return 0
    if parent and not seed_only(git, args.branch):
        raise SystemExit(f"{args.branch} holds commits that are not seed commits: it is not refreshed")
    checked_out = run([*git, "symbolic-ref", "--short", "-q", "HEAD"])[1].strip() == args.branch
    if parent and checked_out and run([*git, "status", "--porcelain"])[1].strip():
        raise SystemExit(f"{args.game} has uncommitted changes on {args.branch}: it is not refreshed")
    tree = Path(tempfile.mkdtemp(prefix="adw-seed-"))
    kept = Path(tempfile.mkdtemp(prefix="adw-seed-kept-")) if parent and args.third_party is None else None
    try:
        if kept is not None:  # the libraries the branch already pins are not downloaded again
            archive = subprocess.run([*git, "archive", parent, "third_party"], capture_output=True, timeout=600)
            if archive.returncode == 0:
                with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as t:
                    t.extractall(kept, filter="data")
        reuse = args.third_party or (kept / "third_party" if kept and (kept / "third_party").is_dir() else None)
        build_tree(tree, reuse, args.no_third_party)
        # a commit without parents, written without touching the clone's work tree or current branch
        env = {"GIT_DIR": run([*git, "rev-parse", "--absolute-git-dir"])[1].strip(), "GIT_WORK_TREE": str(tree),
               "GIT_INDEX_FILE": str(tree.parent / (tree.name + ".index")),
               "GIT_AUTHOR_NAME": "adw-test3", "GIT_AUTHOR_EMAIL": "adw-test3@users.noreply.github.com",
               "GIT_COMMITTER_NAME": "adw-test3", "GIT_COMMITTER_EMAIL": "adw-test3@users.noreply.github.com"}
        for argv in (["git", "add", "--force", "-A", "."],):
            code, out = run(argv, cwd=tree, env=env)
            if code != 0:
                raise SystemExit(f"git add failed: {out}")
        code, written = run(["git", "write-tree"], cwd=tree, env=env)
        if code != 0:
            raise SystemExit(f"could not write the seed tree: {written}")
        if parent and run([*git, "rev-parse", f"{parent}^{{tree}}"])[1].strip() == written.strip():
            print(f"{args.branch} already holds the current seed; nothing to do")
            return 0
        message = ("seed: refresh (configuration, build contract, toolchains, third_party)" if parent else
                   "seed: third test run base (configuration, build contract, toolchains, third_party)")
        code2, commit = run(["git", "commit-tree", written.strip(), *(["-p", parent] if parent else []), "-m", message],
                            cwd=tree, env=env)
        if code2 != 0:
            raise SystemExit(f"could not write the seed commit: {commit}")
        run([*git, "update-ref", f"refs/heads/{args.branch}", commit.strip()])
        if parent and checked_out:  # the work tree of the clone follows its branch
            run([*git, "reset", "-q", "--hard", commit.strip()])
        print(f"{args.branch} {'refreshed' if parent else 'created'} at {commit.strip()[:12]} "
              f"({sum(1 for p in tree.rglob('*') if p.is_file())} files)")
    finally:
        shutil.rmtree(tree, ignore_errors=True)
        if kept is not None:
            shutil.rmtree(kept, ignore_errors=True)
        Path(str(tree) + ".index").unlink(missing_ok=True)
    if args.push:
        code, out = run([*git, "push", "-q", "origin", f"{args.branch}:{args.branch}"], timeout=900)
        if code != 0:
            raise SystemExit(f"push failed: {out.strip()[-300:]}")
        run([*git, "checkout", "-q", args.branch])
        print(f"{args.branch} pushed and checked out")
    return 0


if __name__ == "__main__":
    sys.exit(main())

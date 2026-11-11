#!/usr/bin/env python3
"""Create the base branch of the third test run in the game repository.

"Start again from the beginning": the branch has no history and holds only what the organization is given to
start from, none of the second run's game code:

- ``.adw/`` (configuration, model catalog, the build contract), ``AGENTS.md``, ``README.md``, ``.gitignore``;
- the Zig cross toolchains (``cmake/toolchains``, ``tools/zig``) that were verified to build a C++20 + Vulkan
  program for Linux, Windows and macOS from one Linux host;
- ``tools/verify_build.py``, the archive check the merge gate runs (its copy; the gate uses its own);
- ``third_party/``: the pinned libraries of ``seed/third_party.json``, downloaded here, with their SHA-256.

    seed_repo.py --game <clone> --branch t3/main [--push] [--third-party <dir already populated>]

The second run's branches (``main``, ``adw/*``) are not touched.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--game", type=Path, required=True, help="a clone of the game repository")
    ap.add_argument("--branch", default="t3/main")
    ap.add_argument("--third-party", type=Path, help="use this directory as third_party/ instead of downloading")
    ap.add_argument("--no-third-party", action="store_true", help="seed without third_party/ (a dry check of the rest)")
    ap.add_argument("--push", action="store_true")
    args = ap.parse_args()
    git = ["git", "-C", str(args.game)]
    if run([*git, "rev-parse", "--verify", "-q", f"refs/heads/{args.branch}"])[0] == 0:
        print(f"{args.branch} already exists in {args.game}; nothing to do")
        return 0
    tree = Path(tempfile.mkdtemp(prefix="adw-seed-"))
    try:
        build_tree(tree, args.third_party, args.no_third_party)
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
        code2, commit = run(["git", "commit-tree", written.strip(), "-m",
                             "seed: third test run base (configuration, build contract, toolchains, third_party)"],
                            cwd=tree, env=env)
        if code != 0 or code2 != 0:
            raise SystemExit(f"could not write the seed commit: {written} {commit}")
        run([*git, "update-ref", f"refs/heads/{args.branch}", commit.strip()])
        print(f"{args.branch} created at {commit.strip()[:12]} ({sum(1 for p in tree.rglob('*') if p.is_file())} files)")
    finally:
        shutil.rmtree(tree, ignore_errors=True)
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

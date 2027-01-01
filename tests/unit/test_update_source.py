"""Where a newer build comes from: the runs of the build workflow and their artifacts, read from a server that
stands for the GitHub API and for the storage it redirects a download to."""

from __future__ import annotations

import hashlib
import io
import os
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from src.build_info import DEBUG, RELEASE, BuildInfo
from src.desktop import update_source
from src.desktop.history import HISTORY_FILE, Change, Version, dump
from src.desktop.update_source import (
    API_VARIABLE,
    HISTORY_ARTIFACT,
    REPOSITORY,
    TOKEN_VARIABLES,
    BuildSource,
    artifact_name,
    unpack,
)
from src.errors import UpdateError

_TOKEN = "token-of-the-test"
_WORKFLOW_PATH = ".github/workflows/desktop-build.yml"


def _build(number: int | None = 17, *, target: str = "linux-x64", build_type: str = RELEASE, branch: str = "dev") -> BuildInfo:
    return BuildInfo(version="0.8.0", number=number, branch=branch, commit="c0ffee", build_type=build_type,
                     target=target, built_at="2026-12-30T05:30:00+00:00")


def _zip(files: dict[str, bytes]) -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as bundle:
        for name, content in files.items():
            bundle.writestr(name, content)
    return packed.getvalue()


def _tar(files: dict[str, bytes]) -> bytes:
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return packed.getvalue()


def linux_artifact(executable: bytes) -> bytes:
    """The artifact of a Linux leg, as the workflow uploads it: a zip file that holds the tar file of the step."""
    return _zip({"adw-desktop-linux.tar.gz": _tar({"adw-desktop": executable})})


class FakeGitHub:
    """Answers the three API requests of ``BuildSource`` and serves the files the API redirects to."""

    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []
        self.artifacts: dict[int, list[dict[str, Any]]] = {}  # run id -> its artifacts
        self.files: dict[int, bytes] = {}  # artifact id -> archive
        self.api_tokens: list[str | None] = []  # the Authorization header of each API request
        self.storage_tokens: list[str | None] = []  # and of each download from the storage
        self.status = 200  # of the API answers
        self.base = ""
        self._runner: web.AppRunner | None = None

    def add_run(self, number: int, artifacts: dict[str, bytes], *, branch: str = "dev", conclusion: str = "success",
                path: str = _WORKFLOW_PATH, repository: str = REPOSITORY, version: str = "0.9.0",
                digests: dict[str, str] | None = None) -> None:
        run_id = 1000 + number
        self.runs.append({"id": run_id, "run_number": number, "head_branch": branch, "conclusion": conclusion,
                          "path": path, "repository": {"full_name": repository}, "head_sha": f"sha{number}",
                          "updated_at": "2026-12-31T00:00:00Z", "display_title": f"build-{branch}-Release-{version}-{number}"})
        listed = []
        for index, (name, archive) in enumerate(artifacts.items()):
            artifact_id = run_id * 10 + index
            self.files[artifact_id] = archive
            digest = (digests or {}).get(name, hashlib.sha256(archive).hexdigest())
            listed.append({"id": artifact_id, "name": name, "size_in_bytes": len(archive), "expired": False,
                           "digest": f"sha256:{digest}",
                           "archive_download_url": f"{self.base}/repos/{REPOSITORY}/actions/artifacts/{artifact_id}/zip"})
        self.artifacts[run_id] = listed

    async def start(self) -> str:
        app = web.Application()
        app.add_routes([
            web.get("/repos/{owner}/{name}/actions/workflows/{workflow}/runs", self._runs),
            web.get("/repos/{owner}/{name}/actions/runs/{run}/artifacts", self._artifacts),
            web.get("/repos/{owner}/{name}/actions/artifacts/{artifact}/zip", self._download),
            web.get("/storage/{artifact}", self._storage),
        ])
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.base = f"http://127.0.0.1:{self._runner.addresses[0][1]}"
        return self.base

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _runs(self, request: web.Request) -> web.Response:
        self.api_tokens.append(request.headers.get("Authorization"))
        if self.status != 200:
            return web.json_response({}, status=self.status)
        branch = request.query["branch"]
        return web.json_response({"workflow_runs": [run for run in self.runs if run["head_branch"] == branch]})

    async def _artifacts(self, request: web.Request) -> web.Response:
        self.api_tokens.append(request.headers.get("Authorization"))
        return web.json_response({"artifacts": self.artifacts[int(request.match_info["run"])]})

    async def _download(self, request: web.Request) -> web.Response:
        self.api_tokens.append(request.headers.get("Authorization"))
        # The id in the request only selects one of the addresses this server serves; its text is not part of the
        # redirect.
        stored = {str(artifact): f"{self.base}/storage/{artifact}" for artifact in self.files}
        raise web.HTTPFound(stored[request.match_info["artifact"]])

    async def _storage(self, request: web.Request) -> web.Response:
        self.storage_tokens.append(request.headers.get("Authorization"))
        return web.Response(body=self.files[int(request.match_info["artifact"])])


@pytest.fixture
async def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setenv(API_VARIABLE, await fake.start())
    monkeypatch.setenv(TOKEN_VARIABLES[0], _TOKEN)
    monkeypatch.delenv(TOKEN_VARIABLES[1], raising=False)
    yield fake
    await fake.stop()


def _source() -> BuildSource:
    return BuildSource(session_factory=aiohttp.ClientSession)  # no proxy of the environment: the server is local


async def test_the_newest_build_of_the_same_branch_platform_and_build_type_is_found(github):
    wanted = artifact_name(_build())
    github.add_run(16, {wanted: b"older"})
    github.add_run(17, {wanted: b"this one"})
    github.add_run(18, {wanted: linux_artifact(b"new"), HISTORY_ARTIFACT: _zip({HISTORY_FILE: b"{}"})})
    github.add_run(19, {artifact_name(_build(build_type=DEBUG)): b"a debug run"})  # no artifact of this build type
    github.add_run(20, {wanted: b"x"}, branch="feat/other")
    github.add_run(21, {wanted: b"x"}, conclusion="failure")
    github.add_run(22, {wanted: b"x"}, path=".github/workflows/other.yml")
    github.add_run(23, {wanted: b"x"}, repository="someone/fork")
    found = await _source().latest(_build(17))
    assert found is not None and (found.number, found.version, found.branch, found.commit) == (18, "0.9.0", "dev", "sha18")
    assert found.executable.size == len(linux_artifact(b"new")) and found.history is not None
    assert found.as_dict() == {"number": 18, "version": "0.9.0", "branch": "dev", "commit": "sha18",
                               "built_at": "2026-12-31T00:00:00Z"}
    assert set(github.api_tokens) == {f"Bearer {_TOKEN}"}
    # the newest is this build, and a build without a number looks for nothing
    assert await _source().latest(_build(18)) is None
    requests = len(github.api_tokens)
    assert await _source().latest(_build(None)) is None and len(github.api_tokens) == requests


async def test_the_token_is_the_update_token_or_the_github_token(github, monkeypatch):
    github.add_run(18, {artifact_name(_build()): b"x"})
    monkeypatch.delenv(TOKEN_VARIABLES[0])
    with pytest.raises(UpdateError, match="저장된 GitHub 토큰이 없어"):
        await _source().latest(_build())
    assert github.api_tokens == []  # nothing is asked without a token
    monkeypatch.setenv(TOKEN_VARIABLES[1], "the-github-token")
    assert (await _source().latest(_build())).number == 18
    assert github.api_tokens[0] == "Bearer the-github-token"


async def test_an_answer_that_is_not_the_list_is_a_sentence_for_the_operator(github, monkeypatch):
    github.status = 401
    with pytest.raises(UpdateError, match=r"GitHub가 토큰을 거부했습니다\(HTTP 401\)") as refused:
        await _source().latest(_build())
    assert _TOKEN not in str(refused.value)
    github.status = 500
    with pytest.raises(UpdateError, match=r"HTTP 500"):
        await _source().latest(_build())
    await github.stop()  # nothing listens any more
    with pytest.raises(UpdateError, match="GitHub에 연결할 수 없습니다"):
        await _source().latest(_build())


async def test_the_download_is_checked_and_the_token_stays_with_the_api(github, tmp_path):
    github.add_run(18, {artifact_name(_build()): linux_artifact(b"the new program")})
    source = _source()
    found = await source.latest(_build())
    progress: list[tuple[int, int]] = []
    path = await source.download(found, tmp_path / "18", _build(), lambda received, total: progress.append((received, total)))
    assert path == tmp_path / "18" / "adw-desktop" and path.read_bytes() == b"the new program"
    assert path.stat().st_mode & 0o111  # executable
    assert [p.name for p in (tmp_path / "18").iterdir()] == ["adw-desktop"]  # the archive is gone
    assert progress[-1] == (found.executable.size, found.executable.size)
    assert github.storage_tokens == [None]  # the storage the API redirects to never sees the token


async def test_a_file_that_differs_from_the_digest_is_refused(github, tmp_path):
    name = artifact_name(_build())
    github.add_run(18, {name: linux_artifact(b"tampered")}, digests={name: hashlib.sha256(b"what was built").hexdigest()})
    source = _source()
    with pytest.raises(UpdateError, match="다운로드한 파일이 GitHub에서 빌드한 파일과 다릅니다"):
        await source.download(await source.latest(_build()), tmp_path / "18", _build())
    assert list((tmp_path / "18").iterdir()) == []  # nothing of it is kept


async def test_an_artifact_outside_the_api_or_above_the_size_limit_is_not_downloaded(github, tmp_path, monkeypatch):
    github.add_run(18, {artifact_name(_build()): linux_artifact(os.urandom(4096))})  # random bytes do not compress
    source = _source()
    found = await source.latest(_build())
    with monkeypatch.context() as patch:
        patch.setattr(update_source, "_MAX_EXECUTABLE_BYTES", 1024)
        with pytest.raises(UpdateError, match="사용할 수 있는 파일이 없습니다"):
            await source.download(found, tmp_path / "a", _build())
    monkeypatch.setenv(API_VARIABLE, "http://127.0.0.1:9")  # the address of the artifact is not under the API
    with pytest.raises(UpdateError, match="사용할 수 있는 파일이 없습니다"):
        await source.download(found, tmp_path / "b", _build())
    assert github.storage_tokens == []  # refused before anything was fetched


async def test_an_archive_that_unpacks_to_more_than_an_executable_is_refused(github, tmp_path, monkeypatch):
    """The size the API reports is the size of the archive: what it unpacks to is limited while it is written."""
    github.add_run(18, {artifact_name(_build()): linux_artifact(b"x" * 100_000)})  # a few hundred bytes packed
    source = _source()
    found = await source.latest(_build())
    assert found.executable.size < 2048
    monkeypatch.setattr(update_source, "_MAX_EXECUTABLE_BYTES", 2048)
    with pytest.raises(UpdateError, match="사용할 수 있는 파일이 없습니다"):
        await source.download(found, tmp_path / "a", _build())
    assert list((tmp_path / "a").iterdir()) == []  # neither the archive nor the part that was written


async def test_the_changes_of_a_build_are_read_from_its_list(github):
    versions = [Version(version="0.9.0", changes=[Change(number=60, title="무중단 업데이트", kind="feat")])]
    name = artifact_name(_build())
    github.add_run(18, {name: b"x", HISTORY_ARTIFACT: _zip({HISTORY_FILE: dump(versions).encode()})})
    github.add_run(19, {name: b"x"}, branch="no-list")  # a run that published no list
    github.add_run(20, {name: b"x", HISTORY_ARTIFACT: _zip({"other.json": b"{}"})}, branch="another-file")
    source = _source()
    assert await source.changes(await source.latest(_build())) == versions
    assert await source.changes(await source.latest(_build(branch="no-list"))) is None
    with pytest.raises(UpdateError):
        await source.changes(await source.latest(_build(branch="another-file")))


def test_only_the_one_executable_of_an_archive_is_written(tmp_path):
    def archive(content: bytes) -> Path:
        path = tmp_path / "artifact.zip"
        path.write_bytes(content)
        return path

    out = tmp_path / "out"
    out.mkdir()
    assert unpack(archive(_zip({"adw-desktop.exe": b"windows"})), out, windows=True) == out / "adw-desktop.exe"
    assert (out / "adw-desktop.exe").read_bytes() == b"windows"
    # the file keeps the fixed name whatever the archive calls it (a Debug file is adw-desktop-debug.exe there)
    assert unpack(archive(_zip({"adw-desktop-debug.exe": b"debug"})), out, windows=True).name == "adw-desktop.exe"
    assert unpack(archive(linux_artifact(b"linux")), out, windows=False).read_bytes() == b"linux"
    for bad, windows in (
        (_zip({"a.exe": b"1", "b.exe": b"2"}), True),  # more than one file
        (_zip({"adw-desktop.txt": b"1"}), True),  # not an executable
        (_zip({"x.tar.gz": _tar({"../adw-desktop": b"1"})}), False),  # no member of the expected name
        (_zip({"x.tar.gz": _tar({"other": b"1"})}), False),
        (_zip({"x.tar.gz": b"not a tar file"}), False),
        (b"not a zip file", False),
    ):
        with pytest.raises((ValueError, zipfile.BadZipFile, tarfile.TarError)):
            unpack(archive(bad), out, windows=windows)
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file() and p.parent != out) == ["artifact.zip"]

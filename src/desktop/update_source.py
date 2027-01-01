"""Where a newer build of the program comes from: the successful runs of the build workflow on GitHub and the
artifacts they uploaded.

The repository and the workflow are constants of this module, so nothing a page or a request sends can point the
program at another source. A newer build is a run of the workflow on the branch the program was built from, with a
higher run number, that holds the artifact of the program's platform and build type. The artifact is downloaded
with the operator's token, checked against the SHA-256 digest the API reports for it, and unpacked to the one
executable it must hold.

GitHub REST API: https://docs.github.com/en/rest/actions/workflow-runs and
https://docs.github.com/en/rest/actions/artifacts (the artifact's ``digest``, the redirect of its download).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import re
import shutil
import tarfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import aiohttp

from src.build_info import DEBUG, BuildInfo
from src.config import GITHUB_TOKEN_ENV, UPDATE_TOKEN_ENV
from src.desktop.history import HISTORY_FILE, Version, parse
from src.errors import UpdateError
from src.i18n import t

log = logging.getLogger(__name__)
REPOSITORY = "MolecularPaper/agent-dynamic-workflow"
_WORKFLOW = "desktop-build.yml"
_WORKFLOW_PATH = f".github/workflows/{_WORKFLOW}"
_API = "https://api.github.com"
API_VARIABLE = "ADW_UPDATE_API"  # Debug builds and source runs only: the address of a stand-in for the API
# The variables that may hold the token, in the order they are read. The first is for a token that only reads
# the builds; the second is the token ADW already uses for pull requests.
TOKEN_VARIABLES = (UPDATE_TOKEN_ENV, GITHUB_TOKEN_ENV)
ARTIFACT_PREFIX = "adw-desktop-"  # an executable's artifact is named <prefix><target>, a Debug one with DEBUG_SUFFIX
DEBUG_SUFFIX = "-debug"
HISTORY_ARTIFACT = "adw-desktop-history"  # the artifact that holds HISTORY_FILE
_EXECUTABLE = "adw-desktop"  # the file inside the archive of an executable's artifact
_ARCHIVE = "artifact.zip"  # the downloaded archive, deleted once it is unpacked
_WINDOWS = "windows"
_DIGEST_PREFIX = "sha256:"
_RUNS_ASKED = 30  # newest successful runs of the branch that are looked at
_RUNS_OPENED = 5  # runs whose artifacts are listed, newest first (a run of the other build type holds none for us)
_MAX_EXECUTABLE_BYTES = 600 * 1024 * 1024  # an artifact or an executable above this is refused (a file is about 40 MB)
_MAX_HISTORY_BYTES = 1024 * 1024
_CHUNK_BYTES = 256 * 1024
_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=20, sock_read=60)
_TITLE_VERSION = re.compile(r"-(\d+(?:\.\d+)+)-(\d+)$")  # the end of a run title: -<version>-<run number>
_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "adw-desktop"}

Progress = Callable[[int, int], None]  # bytes received, bytes expected


@dataclass(frozen=True)
class Artifact:
    url: str  # the API address that answers with its archive
    size: int
    digest: str  # SHA-256 of the archive, hexadecimal


@dataclass(frozen=True)
class Candidate:
    """A newer build of this program's platform and build type."""

    number: int
    version: str  # empty when the title of the run does not name it
    branch: str
    commit: str
    built_at: str
    executable: Artifact
    history: Artifact | None  # the list of changes of the build, when the run published one

    def as_dict(self) -> dict[str, Any]:
        return {"number": self.number, "version": self.version, "branch": self.branch, "commit": self.commit,
                "built_at": self.built_at}


def artifact_name(build: BuildInfo) -> str:
    """The name of the artifact that holds the executable of ``build``'s platform and build type."""
    return f"{ARTIFACT_PREFIX}{build.target}{DEBUG_SUFFIX if build.build_type == DEBUG else ''}"


def _api_base() -> str:
    if __debug__:  # a Release executable takes builds from GitHub only
        return os.environ.get(API_VARIABLE, _API).rstrip("/")
    return _API


def _token() -> str:
    for name in TOKEN_VARIABLES:
        if os.environ.get(name):
            return os.environ[name]
    raise UpdateError(t("errors.update.no_token", first=TOKEN_VARIABLES[0], second=TOKEN_VARIABLES[1]))


def _artifact(listed: list[dict[str, Any]], name: str) -> Artifact | None:
    for item in listed:
        digest = str(item.get("digest") or "")
        if item.get("name") == name and not item.get("expired") and digest.startswith(_DIGEST_PREFIX):
            return Artifact(url=str(item["archive_download_url"]), size=int(item["size_in_bytes"]),
                            digest=digest.removeprefix(_DIGEST_PREFIX))
    return None


class BuildSource:
    def __init__(self, *, session_factory: Callable[[], aiohttp.ClientSession] | None = None):
        # trust_env: a proxy the operator's network requires is named by the environment
        self._session = session_factory or (lambda: aiohttp.ClientSession(timeout=_TIMEOUT, trust_env=True))

    # ------------------------------------------------------------------ requests
    async def _json(self, session: aiohttp.ClientSession, path: str, **params: str) -> dict[str, Any]:
        headers = {**_HEADERS, "Authorization": f"Bearer {_token()}"}
        try:
            async with session.get(f"{_api_base()}{path}", headers=headers, params=params) as response:
                if response.status in (401, 403, 404):  # 404: a private repository the token cannot see
                    raise UpdateError(t("errors.update.token_refused", repository=REPOSITORY, status=response.status))
                if response.status != 200:
                    raise UpdateError(t("errors.update.bad_answer", status=response.status))
                return await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise UpdateError(t("errors.update.unreachable", detail=type(exc).__name__)) from exc

    async def _archive(self, session: aiohttp.ClientSession, artifact: Artifact, limit: int, sink: IO[bytes],
                       progress: Progress | None = None) -> None:
        """Write the archive of ``artifact`` to ``sink`` and check it against its digest. The token goes to the
        API only: the API answers with a redirect to the storage that holds the file, which is fetched without
        it."""
        base = _api_base()
        if not artifact.url.startswith(f"{base}/") or artifact.size > limit:
            raise UpdateError(t("errors.update.unexpected_file"))
        headers = {**_HEADERS, "Authorization": f"Bearer {_token()}"}
        digest, received = hashlib.sha256(), 0
        try:
            async with session.get(artifact.url, headers=headers, allow_redirects=False) as response:
                if response.status not in (301, 302, 303, 307, 308) or "Location" not in response.headers:
                    raise UpdateError(t("errors.update.bad_answer", status=response.status))
                location = response.headers["Location"]
            if base == _API and not location.startswith("https://"):
                raise UpdateError(t("errors.update.unexpected_file"))
            async with session.get(location, headers={"User-Agent": _HEADERS["User-Agent"]}) as response:
                if response.status != 200:
                    raise UpdateError(t("errors.update.bad_answer", status=response.status))
                async for chunk in response.content.iter_chunked(_CHUNK_BYTES):
                    received += len(chunk)
                    if received > limit:
                        raise UpdateError(t("errors.update.unexpected_file"))
                    sink.write(chunk)
                    digest.update(chunk)
                    if progress is not None:
                        progress(received, artifact.size)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise UpdateError(t("errors.update.unreachable", detail=type(exc).__name__)) from exc
        if digest.hexdigest() != artifact.digest.lower():
            raise UpdateError(t("errors.update.digest_mismatch"))

    # ------------------------------------------------------------------ the newest build
    async def latest(self, build: BuildInfo) -> Candidate | None:
        """The newest build that is newer than ``build`` and made for it; None when there is none."""
        if build.number is None:
            return None
        wanted = artifact_name(build)
        async with self._session() as session:
            listed = await self._json(session, f"/repos/{REPOSITORY}/actions/workflows/{_WORKFLOW}/runs",
                                      branch=build.branch, status="success", per_page=str(_RUNS_ASKED))
            runs = [run for run in listed.get("workflow_runs", []) if self._is_newer(run, build)]
            for run in sorted(runs, key=lambda run: run["run_number"], reverse=True)[:_RUNS_OPENED]:
                artifacts = (await self._json(session, f"/repos/{REPOSITORY}/actions/runs/{run['id']}/artifacts",
                                              per_page="100")).get("artifacts", [])
                executable = _artifact(artifacts, wanted)
                if executable is not None:
                    title = _TITLE_VERSION.search(str(run.get("display_title") or ""))
                    version = title[1] if title and int(title[2]) == run["run_number"] else ""
                    return Candidate(number=run["run_number"], version=version, branch=build.branch,
                                     commit=str(run.get("head_sha") or ""), built_at=str(run.get("updated_at") or ""),
                                     executable=executable, history=_artifact(artifacts, HISTORY_ARTIFACT))
        return None

    @staticmethod
    def _is_newer(run: dict[str, Any], build: BuildInfo) -> bool:
        """``run`` is a successful run of the build workflow of this repository on the branch of ``build``, with
        a higher run number."""
        number = run.get("run_number")
        return (isinstance(number, int) and build.number is not None and number > build.number
                and run.get("conclusion") == "success" and run.get("head_branch") == build.branch
                and run.get("path") == _WORKFLOW_PATH
                and (run.get("repository") or {}).get("full_name") == REPOSITORY)

    # ------------------------------------------------------------------ the files of a build
    async def changes(self, candidate: Candidate) -> list[Version] | None:
        """The versions and their changes as the build ``candidate`` lists them; None when the run published none."""
        if candidate.history is None:
            return None
        archive = io.BytesIO()
        async with self._session() as session:
            await self._archive(session, candidate.history, _MAX_HISTORY_BYTES, archive)
        try:
            with zipfile.ZipFile(archive) as bundle:
                member = bundle.getinfo(HISTORY_FILE)
                if member.file_size > _MAX_HISTORY_BYTES:
                    raise ValueError("too large")
                return parse(bundle.read(member))
        except (KeyError, ValueError, zipfile.BadZipFile) as exc:
            raise UpdateError(t("errors.update.unexpected_file")) from exc

    async def download(self, candidate: Candidate, folder: Path, build: BuildInfo, progress: Progress | None = None) -> Path:
        """Download the executable of ``candidate`` into ``folder`` and return its path."""
        archive = folder / _ARCHIVE
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with archive.open("wb") as sink:
                async with self._session() as session:
                    await self._archive(session, candidate.executable, _MAX_EXECUTABLE_BYTES, sink, progress)
            # off the event loop: unpacking about 40 MB would hold up the answers of the dashboard
            return await asyncio.to_thread(unpack, archive, folder, windows=build.target.startswith(_WINDOWS))
        except (ValueError, KeyError, zipfile.BadZipFile, tarfile.TarError) as exc:
            raise UpdateError(t("errors.update.unexpected_file")) from exc
        except OSError as exc:
            raise UpdateError(t("errors.update.not_saved", folder=folder)) from exc
        finally:
            archive.unlink(missing_ok=True)


class _Capped:
    """Reads of ``source`` that fail once more than ``limit`` bytes were read."""

    def __init__(self, source: IO[bytes], limit: int):
        self._source, self._left = source, limit

    def read(self, size: int = -1) -> bytes:
        data = self._source.read(size)
        self._left -= len(data)
        if self._left < 0:
            raise ValueError("the file is larger than an executable")
        return data


def unpack(archive: Path, folder: Path, *, windows: bool) -> Path:
    """Write the executable the artifact ``archive`` holds into ``folder``. The archive is a zip file with one
    file: the executable itself on Windows, elsewhere a gzipped tar file that holds it. Nothing is written under a
    name taken from the archive, and the files are copied in pieces, never held whole in memory. ValueError when
    the archive holds anything else."""
    target = folder / (f"{_EXECUTABLE}.exe" if windows else _EXECUTABLE)
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = [member for member in bundle.infolist() if not member.is_dir()]
            if len(members) != 1:
                raise ValueError("the archive does not hold exactly one file")
            with bundle.open(members[0]) as packed, target.open("wb") as out:
                if windows:
                    if not members[0].filename.endswith(".exe"):
                        raise ValueError("no executable in the archive")
                    shutil.copyfileobj(_Capped(packed, _MAX_EXECUTABLE_BYTES), out, _CHUNK_BYTES)
                else:
                    _copy_tar_member(packed, out)
    except BaseException:
        target.unlink(missing_ok=True)  # nothing of a refused archive is kept
        raise
    target.chmod(0o755)
    return target


def _copy_tar_member(packed: IO[bytes], out: IO[bytes]) -> None:
    """Copy the executable of the gzipped tar file ``packed`` to ``out`` (ValueError when it holds none)."""
    with tarfile.open(fileobj=packed, mode="r|gz") as tar:  # a stream: the members in the order of the file
        for member in tar:
            if member.name == _EXECUTABLE and member.isfile():
                content = tar.extractfile(member)
                assert content is not None  # a regular file
                shutil.copyfileobj(_Capped(content, _MAX_EXECUTABLE_BYTES), out, _CHUNK_BYTES)
                return
    raise ValueError("no executable in the archive")

"""The changes of every version of the program, which the update screen lists.

The changes of a version are the pull requests merged between the commit that set the previous version and the
commit that set this one (``version`` in ``pyproject.toml``), read from the merge commits of the git history. The
versions up to 0.5.2 were made without a pull request for each task: their changes are the titles of the pull
requests that released them, kept in a packaged file.

``src/desktop/build.py`` writes the list into the executable and beside it, for the build workflow to publish. A
program that runs from a checkout reads the history of that checkout.
"""

from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path

from pydantic import BaseModel, ValidationError

from src.resources import HISTORY, LEGACY_HISTORY, optional_text, packaged_text

log = logging.getLogger(__name__)
HISTORY_FILE = "adw-desktop-history.json"  # the list as the build writes it beside the executable
# the kinds of change the screen lists under a heading of their own; a change of any other type is OTHER
FEATURE, FIX, PERFORMANCE, OTHER = "feat", "fix", "perf", "other"
_OWN_HEADING = (FEATURE, FIX, PERFORMANCE)
# the types a pull request title or a branch name of this repository begins with (CLAUDE.md, Conventional Commits)
_TYPES = ("feat", "fix", "docs", "style", "refactor", "perf", "test", "build", "ci", "chore", "revert")
_TYPED_TITLE = re.compile(rf"(?P<type>{'|'.join(_TYPES)})(\([^)]*\))?!?:\s*(?P<subject>.+)", re.S)
_TYPED_BRANCH = re.compile(rf"(?P<type>{'|'.join(_TYPES)})/")
_MERGE = re.compile(r"Merge pull request #(?P<number>\d+) from [^/\s]+/(?P<branch>\S+)")
_VERSION_LINE = r"^version\s*="  # git log -G: a commit that changed the version line
_VERSION = re.compile(r'^version\s*=\s*"([^"]+)"', re.M)
_PROJECT_FILE = "pyproject.toml"
# merges that are no change of their own: the integration branch, and the branch of a version bump
_INTEGRATION_BRANCH = "dev"
_VERSION_BRANCH = "build/version-"
_FIELD, _RECORD = "\x1f", "\x1e"  # separators of the git log format
_CHECKOUT = Path(__file__).resolve().parents[2]  # the repository a program run from the sources belongs to


class Change(BaseModel):
    number: int  # of the pull request
    title: str
    kind: str = OTHER  # FEATURE, FIX, PERFORMANCE or OTHER


class Version(BaseModel):
    version: str
    date: str | None = None  # the day the version was set (YYYY-MM-DD)
    released: bool = True  # False: changes merged after ``version`` was set, which no version holds yet
    changes: list[Change]


class _History(BaseModel):
    versions: list[Version]


def change_of(number: int, title: str, branch: str = "") -> Change:
    """The change of a pull request: its kind is the type its title begins with, else the type its branch name
    begins with; the title is shown without the type."""
    typed = _TYPED_TITLE.fullmatch(title.strip())
    by_branch = _TYPED_BRANCH.match(branch)
    kind = typed["type"] if typed else by_branch["type"] if by_branch else OTHER
    subject = typed["subject"] if typed else title
    return Change(kind=kind if kind in _OWN_HEADING else OTHER, title=subject.strip(), number=number)


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, stdin=subprocess.DEVNULL)
    return done.stdout.decode("utf-8", errors="replace")


def _version_marks(repo: Path, head: str) -> list[tuple[str, str]]:
    """(version, commit that set it), oldest first, on the ancestry of ``head``."""
    marks: list[tuple[str, str]] = []
    seen: set[str] = set()
    for commit in _git(repo, "log", head, "--reverse", "--format=%H", "-G", _VERSION_LINE, "--", _PROJECT_FILE).split():
        found = _VERSION.search(_git(repo, "show", f"{commit}:{_PROJECT_FILE}"))
        if found and found[1] not in seen:
            seen.add(found[1])
            marks.append((found[1], commit))
    return marks


def _merged(repo: Path, commits: str) -> list[Change]:
    """The pull requests merged in ``commits`` (a revision range), by number."""
    changes = []
    out = _git(repo, "log", commits, "--merges", f"--format=%s{_FIELD}%b{_RECORD}")
    for record in filter(None, (record.strip("\n") for record in out.split(_RECORD))):
        subject, _, body = record.partition(_FIELD)
        merge = _MERGE.match(subject)
        if merge is None or merge["branch"] == _INTEGRATION_BRANCH or merge["branch"].startswith(_VERSION_BRANCH):
            continue
        title = next(iter(body.strip().splitlines()), "")
        changes.append(change_of(int(merge["number"]), title or merge["branch"], merge["branch"]))
    return sorted(changes, key=lambda change: change.number)


def from_git(repo: Path, head: str = "HEAD") -> list[Version]:
    """The versions the history of ``repo`` shows, oldest first, each with the pull requests merged for it; the
    last entry holds those merged since the last version was set. Empty when the history cannot be read (no git,
    no repository)."""
    try:
        marks = _version_marks(repo, head)
        versions, previous = [], None
        for version, commit in marks:
            day = _git(repo, "log", "-1", "--format=%cs", commit).strip()
            versions.append(Version(version=version, date=day,
                                    changes=_merged(repo, f"{previous}..{commit}" if previous else commit)))
            previous = commit
        if previous is not None:
            versions.append(Version(version=marks[-1][0], released=False, changes=_merged(repo, f"{previous}..{head}")))
        return versions
    except (OSError, subprocess.CalledProcessError) as exc:
        log.warning("the git history of %s could not be read for the list of changes: %s", repo, exc)
        return []


def legacy() -> list[Version]:
    """The versions made before each task had a pull request, from the packaged file."""
    listed = _History.model_validate_json(packaged_text(LEGACY_HISTORY)).versions
    return [version.model_copy(update={"changes": [change_of(c.number, c.title) for c in version.changes]})
            for version in listed]


def _order(version: Version) -> tuple[tuple[int, ...], bool]:
    numbers = tuple(int(part) for part in re.findall(r"\d+", version.version))
    return numbers, not version.released  # of two entries of a version, the changes made after it are newer


def combined(derived: list[Version], fixed: list[Version]) -> list[Version]:
    """One list, newest first: the versions of ``derived`` that have a change, and those of ``fixed`` that
    ``derived`` has none for."""
    with_changes = [version for version in derived if version.changes]
    known = {version.version for version in with_changes if version.released}
    return sorted([*with_changes, *(version for version in fixed if version.version not in known)],
                  key=_order, reverse=True)


def dump(versions: list[Version]) -> str:
    return _History(versions=versions).model_dump_json(indent=1)


def parse(text: str | bytes) -> list[Version]:
    """The list ``dump`` wrote; ValueError when ``text`` is not one."""
    try:
        return _History.model_validate_json(text).versions
    except ValidationError as exc:
        raise ValueError(f"not a list of versions: {exc.error_count()} error(s)") from exc


def build_history(repo: Path = _CHECKOUT) -> list[Version]:
    """The list of the checkout ``repo``, as the build writes it into an executable."""
    return combined(from_git(repo), legacy())


def load() -> list[Version]:
    """The versions of this program, newest first: what its build recorded, or the history of the checkout it
    runs from."""
    recorded = optional_text(HISTORY)
    return parse(recorded) if recorded is not None else build_history()


def new_changes(newer: list[Version], current: list[Version]) -> list[Change]:
    """The changes of ``newer`` that ``current`` does not hold, newest version first."""
    held = {change.number for version in current for change in version.changes}
    return [change for version in newer for change in version.changes if change.number not in held]

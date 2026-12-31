"""The list of versions and their changes: read from the merge commits of a git history, completed by the
packaged list of the early versions."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.desktop import history
from src.desktop.history import FEATURE, FIX, OTHER, PERFORMANCE, Change, Version
from tests.conftest import sh


def _set_version(repo: Path, version: str) -> None:
    (repo / "pyproject.toml").write_text(f'[project]\nname = "demo"\nversion = "{version}"\n')
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", f"build: version {version}", cwd=repo)


def _merge(repo: Path, number: int, branch: str, title: str) -> None:
    """A pull request merged the way GitHub merges it: a merge commit that names the number and the branch, with
    the title as the first line of its body."""
    sh("git", "switch", "-qc", branch, cwd=repo)
    (repo / f"change-{number}.txt").write_text(title)
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", f"work for {number}", cwd=repo)
    sh("git", "switch", "-q", "main", cwd=repo)
    sh("git", "merge", "-q", "--no-ff", branch, "-m", f"Merge pull request #{number} from owner/{branch}", "-m", title,
       cwd=repo)


def test_the_kind_of_a_change_is_the_type_of_its_title_or_of_its_branch():
    assert history.change_of(7, "feat: add the update screen") == Change(number=7, title="add the update screen", kind=FEATURE)
    assert history.change_of(8, "fix(runtime)!: keep the lock").kind == FIX
    assert history.change_of(9, "perf: read the list once").kind == PERFORMANCE
    assert history.change_of(10, "docs: describe the update") == Change(number=10, title="describe the update", kind=OTHER)
    # a title without a type: the type of the branch, and the whole title
    assert history.change_of(11, "Add the update screen", "feat/live-update") == Change(
        number=11, title="Add the update screen", kind=FEATURE)
    assert history.change_of(12, "Tidy up", "misc").kind == OTHER


def test_the_changes_of_a_version_are_the_pull_requests_merged_before_it_was_set(repo):
    _set_version(repo, "0.1.0")
    _merge(repo, 1, "feat/one", "feat: first feature")
    _merge(repo, 2, "fix/two", "Second change")
    _merge(repo, 3, "build/version-0.2.0", "build: version 0.2.0")  # the pull request of a version bump is no change
    _set_version(repo, "0.2.0")
    _merge(repo, 4, "dev", "dev to main")  # nor is a merge of the integration branch
    _merge(repo, 5, "perf/five", "perf: faster")
    versions = history.from_git(repo)
    assert [(v.version, v.released, [c.number for c in v.changes]) for v in versions] == [
        ("0.1.0", True, []), ("0.2.0", True, [1, 2]), ("0.2.0", False, [5])]
    assert versions[1].changes[1] == Change(number=2, title="Second change", kind=FIX)
    assert versions[1].date is not None and len(versions[1].date) == 10  # YYYY-MM-DD


def test_a_folder_without_a_git_history_has_no_versions(tmp_path):
    assert history.from_git(tmp_path) == []


def test_the_packaged_list_of_the_early_versions_is_valid_and_complete():
    early = history.legacy()
    assert [v.version for v in early][:3] == ["0.5.2", "0.5.1", "0.5.0"] and early[-1].version == "0.1.0"
    assert all(v.released and v.changes for v in early)
    numbers = [c.number for v in early for c in v.changes]
    assert sorted(numbers) == list(range(1, 25))  # pull requests 1 to 24, each once


def test_the_list_is_newest_first_and_takes_early_versions_from_the_packaged_list():
    derived = [Version(version="0.5.2", changes=[]),  # git knows the version but no pull request of it
               Version(version="0.6.0", changes=[Change(number=30, title="a", kind=FEATURE)]),
               Version(version="0.6.0", released=False, changes=[Change(number=31, title="b", kind=FIX)]),
               Version(version="0.7.0", changes=[])]  # a version without changes is not listed
    fixed = [Version(version="0.5.2", changes=[Change(number=24, title="early")]),
             Version(version="0.6.0", changes=[Change(number=99, title="ignored")])]  # git has changes: git wins
    combined = history.combined(derived, fixed)
    assert [(v.version, v.released, [c.number for c in v.changes]) for v in combined] == [
        ("0.6.0", False, [31]), ("0.6.0", True, [30]), ("0.5.2", True, [24])]


def test_the_list_survives_being_written_and_read_and_refuses_anything_else():
    versions = [Version(version="0.6.0", date="2026-12-24", changes=[Change(number=30, title="제목", kind=FEATURE)])]
    assert history.parse(history.dump(versions)) == versions
    for text in ("", "[]", '{"versions": [{"version": 1}]}', "not json"):
        with pytest.raises(ValueError):
            history.parse(text)


def test_the_changes_a_newer_build_adds_are_those_this_build_does_not_hold():
    current = [Version(version="0.6.0", changes=[Change(number=30, title="a")])]
    newer = [Version(version="0.6.0", released=False, changes=[Change(number=32, title="c"), Change(number=31, title="b")]),
             Version(version="0.6.0", changes=[Change(number=30, title="a")])]
    assert [c.number for c in history.new_changes(newer, current)] == [32, 31]
    assert history.new_changes(current, current) == []

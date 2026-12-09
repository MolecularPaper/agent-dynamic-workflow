"""The git commands of the suite itself do not depend on the git configuration of the host."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import sh


def test_a_bare_remote_is_read_from_inside_it_on_a_host_that_allows_only_explicit_ones(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Claude review workflow sets ``safe.bareRepository=explicit`` in the global git configuration while
    it runs the suite; there git refuses a bare repository it only finds from the current directory."""
    host_config = tmp_path / "gitconfig"
    host_config.write_text("[safe]\n\tbareRepository = explicit\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(host_config))
    remote = tmp_path / "remote.git"
    sh("git", "init", "-q", "--bare", str(remote), cwd=tmp_path)
    assert sh("git", "rev-parse", "--is-bare-repository", cwd=remote) == "true"

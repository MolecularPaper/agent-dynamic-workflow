"""The record of a build: which platform an executable is for, and what a program reads of its own build."""

from __future__ import annotations

import json
from importlib import metadata

from src import build_info, version
from src.build_info import DEBUG, RELEASE, BuildInfo, parse, target

_RECORD = {"version": "0.8.0", "number": 17, "branch": "dev", "commit": "182aae2", "build_type": RELEASE,
           "target": "linux-x64", "built_at": "2026-12-30T05:30:00+00:00"}


def test_target_names_the_operating_system_and_the_cpu():
    assert target("linux", "x86_64") == "linux-x64"
    assert target("linux", "aarch64") == "linux-arm64"
    assert target("win32", "AMD64") == "windows-x64"
    assert target("darwin", "arm64") == "macos-arm64"
    assert target("freebsd", "riscv64") == "freebsd-riscv64"  # an unknown platform keeps its own names


def test_a_record_survives_being_written_and_read():
    info = parse(json.dumps(_RECORD))
    assert info == BuildInfo(**_RECORD) and info.as_dict() == _RECORD
    assert parse(json.dumps({**_RECORD, "number": None})).number is None  # a build made outside the workflow
    assert parse(json.dumps({**_RECORD, "build_type": DEBUG})).build_type == DEBUG


def test_what_is_not_a_record_is_none():
    for text in ("", "null", "[]", "{}", json.dumps({**_RECORD, "number": "17"}),
                 json.dumps({**_RECORD, "number": True}), json.dumps({k: v for k, v in _RECORD.items() if k != "branch"})):
        assert parse(text) is None, text


def test_a_program_run_from_the_sources_has_no_record():
    build_info.recorded.cache_clear()
    assert build_info.recorded() is None


def test_an_executable_reads_its_record_and_takes_its_version_from_it(monkeypatch):
    """An executable has no package metadata: its version is the one the build recorded."""
    def no_metadata(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", no_metadata)
    build_info.recorded.cache_clear()
    assert version.package_version() == "0"  # neither metadata nor a record
    monkeypatch.setattr(build_info, "optional_text", lambda name: json.dumps(_RECORD))
    build_info.recorded.cache_clear()
    try:
        assert build_info.recorded() == BuildInfo(**_RECORD)
        assert version.package_version() == "0.8.0"
    finally:
        build_info.recorded.cache_clear()

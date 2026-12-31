"""Lifetime and filesystem boundaries of Claude Code's private transcript cache."""

from __future__ import annotations

import re
import stat
import sys
from pathlib import Path

import pytest
from claude_agent_sdk import project_key_for_directory

from core.providers._claude_agent_cache import NativeCache
from tests.directory_links import link_directory

_FIRST = "5d897394-6a9f-4eff-9230-ae48727e98b7"
_FORK = "e62095dd-5caf-4b0c-8f17-261f4b0e2057"
_IMAGE = "mcp-vbot-blob-1798752000000-aB7cD9"


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    config = tmp_path / "config"
    config.mkdir()
    directory = tmp_path / "claude"
    directory.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.delenv("CLAUDE_CODE_PROJECT_DIR_NAME", raising=False)
    return directory, config / "projects"


def test_native_fork_keeps_one_transcript_until_release(roots: tuple[Path, Path]) -> None:
    directory, projects = roots
    cache = NativeCache.create(directory)
    assert cache is not None
    project = projects / project_key_for_directory(cache.cwd)
    first = project / f"{_FIRST}.jsonl"
    fork = project / f"{_FORK}.jsonl"
    try:
        first.write_bytes(b"native")
        result = project / _FIRST / "tool-results" / "toolu_probe1.json"
        result.parent.mkdir(parents=True)
        result.write_bytes(b"large result")
        images = [result.with_name(f"{_IMAGE}.{ext}") for ext in ("jpg", "png", "webp")]
        for image in images:
            image.write_bytes(b"pixels")
        folders = (directory, cache.cwd, project)
        if sys.platform == "win32":
            from tests.windows_acl import windows_dacl

            for folder in folders:
                assert re.fullmatch(
                    r"D:P(AI)?\(A;OICI;FA;;;(?:S-1-5-[0-9-]+|LA)\)\(A;OICI;FA;;;SY\)",
                    windows_dacl(folder),
                )
            assert re.fullmatch(
                r"D:P(AI)?\(A;;FA;;;(?:S-1-5-[0-9-]+|LA)\)\(A;;FA;;;SY\)",
                windows_dacl(project / ".vbot-lease"),
            )
            for path in (first, result):
                assert re.fullmatch(
                    r"D:(AI)?\(A;ID;FA;;;(?:S-1-5-[0-9-]+|LA)\)\(A;ID;FA;;;SY\)",
                    windows_dacl(path),
                )
        else:
            for folder in folders:
                assert stat.S_IMODE(folder.stat().st_mode) == 0o700
            assert stat.S_IMODE((project / ".vbot-lease").stat().st_mode) == 0o600
        cache.retain(_FORK)
        assert cache.transcript(_FIRST) == first
        assert cache.transcript(f"../{project.name}/{_FIRST}") is None
        fork.write_bytes(b"fork")
        cache.retain(_FORK)
        assert not first.exists()
        assert cache.transcript(_FORK) == fork
        assert result.read_bytes() == b"large result"
        assert all(image.read_bytes() == b"pixels" for image in images)
    finally:
        cache.close()
    cache.close()
    assert not cache.cwd.exists() and not project.exists()
    assert cache.transcript(_FORK) is None


def test_only_orphaned_native_projects_are_reclaimed(roots: tuple[Path, Path]) -> None:
    directory, projects = roots
    cache = NativeCache.create(directory)
    assert cache is not None
    project = projects / project_key_for_directory(cache.cwd)
    transcript = project / f"{_FIRST}.jsonl"
    transcript.write_bytes(b"active")
    image = project / _FIRST / "tool-results" / f"{_IMAGE}.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"pixels")
    NativeCache.sweep(directory)
    assert cache.transcript(_FIRST) == transcript
    assert image.read_bytes() == b"pixels"
    # Simulate a crash by releasing just the OS lock, leaving both directories.
    cache._lease.close()
    copy = directory / ("vbot-" + "0" * 32)
    copy.mkdir()
    foreign = projects / project_key_for_directory(copy)
    foreign.mkdir()
    (foreign / ".vbot-lease").write_bytes((project / ".vbot-lease").read_bytes())
    unrelated = foreign / transcript.name
    unrelated.write_bytes(b"unrelated")
    foreign_image = foreign / image.relative_to(project)
    foreign_image.parent.mkdir(parents=True)
    foreign_image.write_bytes(b"foreign")
    NativeCache.sweep(directory)
    assert not cache.cwd.exists() and not project.exists()
    assert unrelated.read_bytes() == b"unrelated"
    assert foreign_image.read_bytes() == b"foreign"
    # A recognizable image alone cannot prove ownership after a lost lease.
    (foreign / ".vbot-lease").unlink()
    NativeCache.sweep(directory)
    assert foreign_image.read_bytes() == b"foreign"


def test_cache_preserves_links_and_unrelated_files(roots: tuple[Path, Path]) -> None:
    directory, projects = roots
    cache = NativeCache.create(directory)
    assert cache is not None
    project = projects / project_key_for_directory(cache.cwd)
    original = directory / "other"
    original.write_bytes(b"foreign")
    unrelated = project / "notes.jsonl"
    unrelated.write_bytes(b"notes")
    hardlink = project / f"{_FIRST}.jsonl"
    linked = project / f"{_FORK}.jsonl"
    try:
        hardlink.hardlink_to(original)
        link_directory(linked, directory)
        (project / _FIRST).mkdir()
        link_directory(project / _FIRST / "tool-results", directory)
        external = directory / "toolu_probe1.json"
        external.write_bytes(b"outside")
        results = project / _FORK / "tool-results"
        results.mkdir(parents=True)
        linked_image = results / f"{_IMAGE}.jpg"
        linked_image.hardlink_to(original)
        unrelated_images = [
            results / "mcp-other-blob-1798752000000-aB7cD9.png",
            results / "mcp-vbot-blob-179875200000-aB7cD9.png",
            results / "mcp-vbot-blob-1798752000000-aB7c_9.png",
            results / f"{_IMAGE}.jpeg",
        ]
        for image in unrelated_images:
            image.write_bytes(b"foreign")
        assert cache.transcript(_FIRST) is None
        assert cache.transcript(_FORK) is None
    finally:
        cache.close()
    assert hardlink.samefile(original) and linked.samefile(directory)
    assert external.read_bytes() == b"outside"
    assert unrelated.read_bytes() == b"notes"
    assert linked_image.samefile(original)
    assert all(image.read_bytes() == b"foreign" for image in unrelated_images)


def test_cache_falls_back_on_unsafe_or_ambiguous_paths(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, projects = roots
    monkeypatch.setenv("CLAUDE_CODE_PROJECT_DIR_NAME", "shared")
    assert NativeCache.create(directory) is None
    monkeypatch.delenv("CLAUDE_CODE_PROJECT_DIR_NAME")
    long = directory / ("z" * (170 - len(str(directory))))
    long.mkdir()
    assert NativeCache.create(long) is None
    foreign = projects.parent / "foreign"
    foreign.mkdir()
    link_directory(projects, foreign)
    assert NativeCache.create(directory) is None
    assert not list(foreign.iterdir())

    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.setattr("os.path.expanduser", lambda path: path)
    assert NativeCache.create(directory) is None
    NativeCache.sweep(directory)

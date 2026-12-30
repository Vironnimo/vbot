"""Confined SSH configuration inputs, reader lifetimes and concurrent Project writes."""

from __future__ import annotations

import gc
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from core.computers.ssh import SshDirectory
from core.projects import _ssh_repository
from core.projects._ssh_repository import SshProjectSources
from core.projects.projects import SshProjectAccessError
from core.projects.sources import SourceSelection, adopt_folder_sources
from core.projects.sources.codex import CodexAdapter
from core.projects.sources.opencode import OpenCodeAdapter
from core.projects.store import ProjectStore
from core.utils.ssh_authority import ssh_work_scope
from tests.core.projects.ssh_repository_support import Files
from tests.directory_links import link_directory


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.asyncio
async def test_snapshot_materializes_only_repo_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    directory = SshDirectory(
        "host", "/C:/repo" if windows else "/repo", "windows" if windows else "linux"
    )
    files = Files(directory.path)
    files.files.update(
        {
            files.key(directory.resolve("AGENTS.md")): b"hello",
            "opencode.json": json.dumps(
                {
                    "agent": {
                        "a": {"prompt": "{file:~/.config/x}"},
                        "b": {"prompt": "  {file:src/good}  "},
                        "dot": {"prompt": "{file:src/good.}"},
                        "slash": {"prompt": r"{file:src\good}"},
                    }
                }
            ).encode(),
            "src/good": b"read me",
            ".codex/config.toml": b'\xef\xbb\xbf[agents.mine]\nconfig_file=" role.toml "',
            ".codex/role.toml": b'developer_instructions="Review."',
            "extra-skills/custom/skill.md": b"custom",
            ".agents/skills/x/SKILL.md".lower() if windows else ".agents/skills/x/SKILL.md": b"one",
        }
    )
    files.links.update(
        {
            files.key(directory.resolve("CLAUDE.md")): "AGENTS.md",
            "outside": "/sensitive",
            ".agents/skills/loop": ".agents/skills",
        }
    )
    unusual_names = ["aux.md", "notes:v2.md", "x?.md", "name.", "dir./child"]
    if not windows:
        for name in unusual_names:
            files.files[f".agents/skills/x/{name}"] = name.encode()
        files.files["src/aux.md"] = b"referenced"
        files.files["src/good."] = b"dot file"
        files.files[r"src\good"] = b"literal slash"
        files.files[r"src/ref\notes"] = b"literal backslash"
        files.files[".codex/config.toml"] = (
            b"[agents.mine]\nconfig_file='../src/aux.md'\n"
            b"[agents.second]\nconfig_file='../src/ref\\notes'"
        )
        files.files[".agents/skills/x/name"] = b"keep"
    monkeypatch.setattr(SshDirectory, "sftp", lambda *_: nullcontext(files))
    data = tmp_path / "real"
    data.mkdir()
    alias = tmp_path / "alias"
    link_directory(alias, data)
    cache = SshProjectSources(alias)
    # A malformed auto_load entry naming a folder cannot hide that Skill Source.
    additional = ["outside", "extra-skills"]
    sources = [SourceSelection("folder:extra-skills")]
    root = cache.root(directory, additional, sources)
    assert (root / "extra-skills/custom/skill.md").read_bytes() == b"custom"
    if windows:
        [role] = CodexAdapter().scan(root)
        assert role.agent_id == "mine" and role.body == "Review."
    assert root == root.resolve() and root.is_relative_to(data.resolve())
    assert (root / "CLAUDE.md").read_bytes() == b"hello"
    assert (root / "AGENTS.md").read_bytes() == b"hello"
    assert (root / "src/good").read_bytes() == b"read me"
    profiles = {agent.display_name: agent for agent in OpenCodeAdapter().scan(root)}
    assert profiles["b"].body == "read me"
    if windows or os.name == "nt":
        assert profiles["dot"].unavailable_reason
    else:
        assert profiles["dot"].body == "dot file"
    if windows:
        assert profiles["slash"].body == "read me"
    elif os.name == "nt":
        assert profiles["slash"].unavailable_reason
    else:
        assert profiles["slash"].body == "literal slash"
    assert not (root / "outside").exists()
    assert not (root / ".agents/skills/loop").exists()
    if not windows:
        skill = root / ".agents/skills/x"
        assert (skill / "SKILL.md").read_bytes() == b"one"
        assert (skill / "name").read_bytes() == b"keep"
        if os.name == "nt":
            assert {p.name for p in skill.iterdir()} == {"SKILL.md", "name"}
            assert {p.name for p in (root / "src").iterdir()} == {"good"}
        else:
            for name in unusual_names:
                assert (skill / name).read_bytes() == name.encode()
            assert (root / "src/aux.md").read_bytes() == b"referenced"
            assert (root / r"src/ref\notes").read_bytes() == b"literal backslash"
    assert all(path.startswith(directory.path + "/") for path in files.reads)
    assert cache.source_path(directory, (root / "src/good").resolve()) == directory.resolve(
        "src/good"
    )
    rule_files = (profiles["b"].source_path, root / "opencode.json", root / ".opencode/agents")
    files.reads.clear()
    files.files[files.key(directory.resolve("AGENTS.md"))] = b"new instructions"
    assert not await _ssh_repository.ssh_rule_sources_changed(rule_files)
    assert files.reads.count(directory.resolve("opencode.json")) == 1
    assert all("skills" not in path and ".codex" not in path for path in files.reads)
    assert directory.resolve("AGENTS.md") not in files.reads
    # A referenced file can change in place with the same size and SFTP timestamp.
    files.files["src/good"] = b"updated"
    assert await _ssh_repository.ssh_rule_sources_changed(rule_files)
    files.files["src/good"] = b"read me"
    files.files[".opencode/agents/other.md"] = b"replacement"
    assert await _ssh_repository.ssh_rule_sources_changed(rule_files)
    # A failed bounded refresh invalidates the picker while a running reader
    # can still finish using its original immutable version.
    monkeypatch.setattr(_ssh_repository, "_MAX_FILE", 1)
    with pytest.raises(OSError, match="size limit"):
        cache.root(directory, additional, sources, refresh=True)
    assert cache.cached(directory, additional, sources) is None
    assert (root / "AGENTS.md").read_bytes() == b"hello"
    cache.close()


@pytest.mark.parametrize("violation", ["file count", "nesting", "case"])
def test_bounded_snapshot_refuses_ambiguous_or_excessive_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, violation: str
) -> None:
    directory = SshDirectory("host", "/repo")
    cache = SshProjectSources(tmp_path)
    files = Files()
    monkeypatch.setattr(SshDirectory, "sftp", lambda *_: nullcontext(files))
    if violation == "file count":
        monkeypatch.setattr(_ssh_repository, "_MAX_ENTRIES", 16)
        files.files.update({f".opencode/agents/{i}.md": b"x" for i in range(40)})
    elif violation == "nesting":
        files.files[".opencode/agents/" + "a/" * 64 + "agent.md"] = b"x"
    else:
        files.files.update({".opencode/agents/Same.md": b"one", ".opencode/agents/same.md": b"two"})
        if os.path.normcase("A") != os.path.normcase("a"):
            root = cache.root(directory, [], [])
            assert (root / ".opencode/agents/Same.md").read_bytes() == b"one"
            assert (root / ".opencode/agents/same.md").read_bytes() == b"two"
            return
    with pytest.raises(OSError, match="limit|collide"):
        cache.root(directory, [], [])
    assert cache.cached(directory, [], []) is None


def test_remote_skill_sources_follow_folder_identity_across_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = SshDirectory("host", "/repo")
    files = Files()
    for folder in (".claude/skills", ".agents/skills"):
        files.files[f"{folder}/x/SKILL.md"] = b"same"
    monkeypatch.setattr(SshDirectory, "sftp", lambda *_: nullcontext(files))
    store = ProjectStore(tmp_path)
    try:
        original = store.create("p", "P", "/repo", ssh_directory=directory)
        assert [source for source, _ in original.skill_sources] == [
            "claude.skills",
            "shared.skills",
        ]
        # A directory link replaces an identical copy. The staged bytes alone
        # must not resurrect the previous pair of independent Sources.
        files.links[".claude/skills"] = ".agents/skills"
        linked = store.refresh_sources("p")
        assert [source for source, _ in linked.skill_sources] == ["shared.skills"]
        extra = [SourceSelection("folder:extra")]
        files.links["extra"] = ".agents/skills"
        root = store.ssh_sources.root(directory, [], extra)
        with pytest.raises(ValueError):
            adopt_folder_sources(root, extra, known=set())
        files.links.clear()
        independent = store.refresh_sources("p")
        assert [source for source, _ in independent.skill_sources] == [
            "claude.skills",
            "shared.skills",
        ]
        assert [source for source, _ in linked.skill_sources] == ["shared.skills"]
    finally:
        store.close()


def test_snapshot_cache_releases_unused_versions_and_crashed_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = tmp_path / "ssh-project-v2-crashed"
    stale.mkdir()
    (stale / ".owner").touch()
    files = Files()
    directory = SshDirectory("host", "/repo")
    monkeypatch.setattr(SshDirectory, "sftp", lambda *_: nullcontext(files))
    monkeypatch.setattr(_ssh_repository, "_MAX_CACHED", 1)
    first = SshProjectSources(tmp_path)
    files.files["AGENTS.md"] = b"first"
    reader = (first.root(directory, [], []) / "AGENTS.md").resolve()
    plain = Path(reader)
    assert not stale.exists()
    second = SshProjectSources(tmp_path)
    second.root(directory, [], [])
    assert reader.read_bytes() == b"first"
    files.files["AGENTS.md"] = b"second"
    latest = first.root(directory, [], [], refresh=True)
    assert latest == first.root(directory, [], [], refresh=True)
    first.root(directory, ["different"], [])
    assert first.cached(directory, [], []) is None
    first.close()
    assert reader.read_bytes() == b"first" and (latest / "AGENTS.md").read_bytes() == b"second"
    del reader
    gc.collect()
    assert not plain.exists()
    second.close()


def test_remote_discovery_does_not_serialize_other_hosts_or_store_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ProjectStore(tmp_path)
    stalled, other = SshDirectory("slow", "/repo"), SshDirectory("fast", "/repo")
    entered, proceed = threading.Event(), threading.Event()

    def open_files(target: SshDirectory) -> Any:
        if target == stalled:
            entered.set()
            assert proceed.wait(5)
        return nullcontext(Files())

    monkeypatch.setattr(SshDirectory, "sftp", open_files)
    store.create("slow", "Slow", "/repo", ssh_directory=stalled, sources=[])
    with ssh_work_scope(False):
        with pytest.raises(SshProjectAccessError):
            store.create("denied", "Denied", "/repo", ssh_directory=other, sources=[])
        store.create("local", "Local", tmp_path, sources=[])
        with pytest.raises(SshProjectAccessError):
            store.update("local", ssh_directory=other, sources=[])
    with ThreadPoolExecutor(max_workers=2) as workers:
        blocked = workers.submit(store.update, "slow", sources=None)
        try:
            assert entered.wait(5)
            created = workers.submit(store.create, "fast", "Fast", "/repo", ssh_directory=other)
            assert created.result(timeout=2).ssh_directory == other
            assert store.get("local").local_cwd == tmp_path
        finally:
            proceed.set()
        assert blocked.result(timeout=2).ssh_directory == stalled
    store.close()

"""Shared private Skills in Agent-aware registries, and the Skill manager surface."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import core.skills.skills as skill_module
from core.archive import ArchiveNotRestorableError
from core.permissions import PermissionBoundary
from core.runs import RunKind
from core.runtime.runtime import Runtime
from core.skills import SkillWriter
from core.skills.authoring import HUMAN_WRITER, SkillAuthoringError
from core.skills.policy import SkillPackageRef
from core.skills.skill_validator import ValidationResult
from core.skills.skills import (
    SKILL_ORIGIN_AGENT,
    SKILL_ORIGIN_GLOBAL,
    SkillMetadata,
    SkillRegistry,
)
from core.statistics.skills import SkillActivationUse
from core.tools import ToolContext
from core.utils.config import Config
from server.events import ServerEventBus
from server.rpc import agent_methods, learning_methods, skill_methods
from server.rpc.errors import RpcError
from tests.core.automation.cron_test_support import fail_cron_sync
from tests.core.runtime.runtime_test_support import (
    call_rpc,
    tool_context,
    write_agent_skill,
    write_project_skill,
    write_skill,
)
from tests.core.runtime.runtime_test_support import skill_names as _names
from tests.core.runtime.runtime_test_support import skill_runtime as skill_runtime
from tests.directory_links import link_directory


def _allowed(registry: SkillRegistry, allowlist: list[str]) -> list[str]:
    return [skill.name for skill in registry.filter_allowed(allowlist)]


@pytest.fixture
def metadata_reads(monkeypatch: pytest.MonkeyPatch) -> Counter[Path]:
    """Count actual package parses, without timing assertions or large collections."""
    reads: Counter[Path] = Counter()
    original = skill_module._read_skill_metadata  # noqa: SLF001 - the metadata I/O seam.

    def read(path: Path) -> tuple[SkillMetadata | None, ValidationResult]:
        reads[path.resolve()] += 1
        return original(path)

    monkeypatch.setattr(skill_module, "_read_skill_metadata", read)
    # Count every parse: no file is old enough for the process-wide parse cache.
    monkeypatch.setattr(
        skill_module, "_PARSED_SKILL_FILES", skill_module._ParsedSkillFiles(clock=lambda: 0)
    )
    return reads


@pytest.mark.asyncio
async def test_owner_skill_mutation_refreshes_shared_receivers_in_every_project(
    config: Config, tmp_path: Path
) -> None:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        runtime.agents.create("receiver", "Receiver")
        runtime.agents.create("unrelated", "Unrelated")
        repo = tmp_path / "repo"
        repo.mkdir()
        project = runtime.projects.create("p", "P", repo)
        # The share names the package before it exists.
        runtime.skill_policy.set_shared("main", "deploy", shared=True, receivers=["receiver"])
        scopes = [None, project.project_id]
        state = SimpleNamespace(
            runtime=runtime,
            chat_runs=runtime.chat_runs,
            agent_delete_lock=asyncio.Lock(),
            event_bus=ServerEventBus(),
        )
        incarnation = runtime.agents.identify("main").created_at

        async def mutate(operation: str) -> None:
            """Apply one owner mutation; every receiver scope refreshes, nothing else."""
            before = {scope: runtime.skills_for(scope, "receiver") for scope in scopes}
            unrelated = runtime.skills_for(project.project_id, "unrelated")
            if operation == "delete_owner":
                await call_rpc(
                    agent_methods.method_handlers(), "agent.delete", state, {"id": "main"}
                )
            else:
                params = {"scope": "agent:main", "name": "deploy"}
                if operation in {"update", "delete"}:
                    params["expected_incarnation"] = incarnation
                if operation != "delete":
                    params["content"] = (
                        f"---\nname: deploy\ndescription: After {operation}\n---\n\nSteps.\n"
                    )
                await call_rpc(skill_methods.method_handlers(), f"skill.{operation}", state, params)
            for scope in scopes:
                current = runtime.skills_for(scope, "receiver")
                assert current is not before[scope]
                if operation in {"delete", "delete_owner"}:
                    assert "deploy" not in _names(current)
                else:
                    assert current.get("deploy").description == f"After {operation}"
            assert runtime.skills_for(project.project_id, "unrelated") is unrelated

        for operation in ("create", "update", "delete"):
            await mutate(operation)
        write_agent_skill(config.data_dir, "main", "deploy", "Before the owner leaves")
        runtime.invalidate_agent_skills("main")
        assert "deploy" in _names(runtime.skills_for(None, "receiver"))
        package = next(
            entry
            for entry in runtime.skill_inventory()["skills"]
            if entry["owner_id"] == "main" and entry["name"] == "deploy"
        )
        await mutate("delete_owner")

        replacement = runtime.agents.create("main")
        write_agent_skill(config.data_dir, "main", "deploy", "Replacement's Skill")
        scope = {"scope": "agent:main", "name": "deploy"}
        handlers = skill_methods.method_handlers()
        for method, params in [
            ("skill.inspect", {"id": package["id"]}),
            ("skill.set_disabled", {"id": package["id"], "disabled": True}),
            ("skill.update", {**scope, "content": "---\nname: deploy\n---\n\nStale edit."}),
            ("skill.delete", scope),
        ]:
            with pytest.raises(RpcError) as error:
                await call_rpc(
                    handlers, method, state, {**params, "expected_incarnation": incarnation}
                )
            assert error.value.code == "agent_not_found"
        current = await call_rpc(
            handlers,
            "skill.inspect",
            state,
            {"id": package["id"], "expected_incarnation": replacement.created_at},
        )
        assert "Replacement's Skill" in current["content"]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_shared_skill_binds_both_agents_across_reuse_and_restore(
    config: Config, tmp_path: Path
) -> None:
    config._data["RESOURCES_PATH"] = str(tmp_path / "resources")
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        owner = runtime.agents.get("main")
        receiver = runtime.agents.create("receiver")
        write_agent_skill(config.data_dir, owner.id, "deploy", "Original")
        path = runtime.skill_policy.policy_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"format_version": 1, "shared": {owner.id: {"deploy": [receiver.id, "stray"]}}}
            ),
            encoding="utf-8",
        )
        state = SimpleNamespace(
            runtime=runtime, agent_delete_lock=asyncio.Lock(), event_bus=ServerEventBus()
        )
        share = {
            "agent_id": owner.id,
            "name": "deploy",
            "shared": True,
            "receivers": [receiver.id],
            "expected_incarnations": {owner.id: owner.created_at, receiver.id: receiver.created_at},
        }

        async def check_access(agent_id: str, *, allowed: bool) -> None:
            for tool, args in (
                ("skill", {"name": "deploy", "file_path": "SKILL.md"}),
                (
                    "skill_manage",
                    {
                        "action": "write_file",
                        "name": "deploy",
                        "file_path": "references/instructions.txt",
                        "content": "test",
                    },
                ),
            ):
                ctx = tool_context(tool, config.data_dir, agent_id=agent_id)
                result = await runtime.tools.dispatch(ctx, args, [tool])
                assert result["ok"] is allowed, result
                if allowed and tool == "skill":
                    assert "Original" in result["data"]["content"]

        def entry() -> dict[str, Any]:
            return next(
                item
                for item in runtime.skill_inventory()["skills"]
                if item["owner_id"] == owner.id and item["name"] == "deploy"
            )

        assert entry()["shared_with"] == []
        assert entry()["unconfirmed_shares"] == [receiver.id, "stray"]
        await check_access(receiver.id, allowed=False)
        await call_rpc(skill_methods.method_handlers(), "skill.share", state, share)
        assert entry()["shared_with"] == [receiver.id]
        assert entry()["unconfirmed_shares"] == ["stray"]
        persisted = json.loads(path.read_text(encoding="utf-8"))
        assert persisted["shared"] == {}  # Earlier versions must not grant access by id.
        assert persisted["share_bindings"] == [
            [owner.id, "deploy", receiver.id, owner.created_at, receiver.created_at]
        ]
        # A copied config makes the identity ambiguous even at its original id.
        runtime.agents.create("duplicate")
        clone = config.data_dir / "agents" / "duplicate" / "agent.json"
        original = clone.read_text(encoding="utf-8")
        clone.write_text(
            json.dumps({**json.loads(original), "created_at": receiver.created_at}),
            encoding="utf-8",
        )
        await check_access(receiver.id, allowed=False)
        before = path.read_bytes()
        with pytest.raises(RpcError) as ambiguous:
            await call_rpc(skill_methods.method_handlers(), "skill.share", state, share)
        assert ambiguous.value.code == "domain_error"
        assert path.read_bytes() == before
        # A copied stamp is still not a restore once the original goes away.
        original_receiver = await runtime.archive.archive_agent(receiver.id)
        await check_access("duplicate", allowed=False)
        await runtime.archive.restore(original_receiver.entry_id)
        clone.write_text(
            json.dumps({**json.loads(original), "created_at": owner.created_at}),
            encoding="utf-8",
        )
        with pytest.raises(RpcError) as same_stamp:
            await call_rpc(
                skill_methods.method_handlers(),
                "skill.share",
                state,
                {
                    "agent_id": owner.id,
                    "name": "deploy",
                    "shared": True,
                    "receivers": ["duplicate"],
                },
            )
        assert same_stamp.value.code == "domain_error"
        assert path.read_bytes() == before
        clone.write_text(original, encoding="utf-8")
        await check_access(receiver.id, allowed=True)
        for endpoint in (receiver.id, owner.id):
            held = runtime.skills_for(None, receiver.id)
            document = held.get("deploy").path
            archived = await runtime.archive.archive_agent(endpoint)
            runtime.agents.create(endpoint)
            if endpoint == owner.id:
                replacement = write_agent_skill(config.data_dir, owner.id, "deploy", "Replacement")
            with pytest.raises(RpcError) as stale:
                await call_rpc(skill_methods.method_handlers(), "skill.share", state, share)
            assert stale.value.code == "agent_not_found"
            assert entry()["shared_with"] == []
            with pytest.raises(FileNotFoundError):
                held.read("deploy", document.read_text, encoding="utf-8")
            await check_access(receiver.id, allowed=False)
            if endpoint == receiver.id:
                # Renaming the replacement must leave the archived grant alone.
                await runtime.rename_agent(endpoint, "reused")
                await runtime.archive.restore(archived.entry_id)
            else:
                await runtime.archive.restore(archived.entry_id, target_id="restored")
                assert runtime.shared_skill_receivers("restored") == {"deploy": {receiver.id}}
            await check_access(receiver.id, allowed=True)
        assert not (replacement / "references/instructions.txt").exists()
    finally:
        await runtime.aclose()


def test_shared_skill_reaches_only_its_receivers_as_their_own_skill(
    runtime: Runtime, tmp_path: Path, metadata_reads: Counter[Path]
) -> None:
    data_dir = runtime.storage.data_dir
    runtime.agents.create("two", "Two", allowed_skills=["unrelated"])
    package = write_agent_skill(data_dir, "main", "deploy", "Shared playbook.")
    # Shared names follow normalized metadata, even when the folder differs or
    # a later package declares the same name. The first package still wins.
    package = package.rename(package.with_name("a-deploy-folder"))
    duplicate = write_agent_skill(data_dir, "main", "z-duplicate", "Later duplicate.")
    document = duplicate / "SKILL.md"
    document.write_text(
        document.read_text(encoding="utf-8").replace("name: z-duplicate", "name: deploy"),
        encoding="utf-8",
    )
    write_agent_skill(data_dir, "main", "release", "Another shared playbook.")
    secret = write_agent_skill(data_dir, "main", "secret-notes", "Unshared neighbour.")
    owner_before = runtime.skills_for(None, "main")
    repo = tmp_path / "repo"
    repo.mkdir()
    project = runtime.projects.create("p", "P", repo)

    runtime.skill_policy.set_shared("main", "deploy", shared=True, receivers=["two"])
    runtime.skill_policy.set_shared("main", "release", shared=True, receivers=["two"])
    runtime.invalidate_agent_skills("main")
    # Librarian aging counts the receivers' use of the Skills the owner shares.
    assert runtime.shared_skill_receivers("main") == {
        "deploy": frozenset({"two"}),
        "release": frozenset({"two"}),
    }
    assert runtime.shared_skill_receivers("two") == {}

    metadata_reads.clear()
    registry = runtime.skills_for(None, "two")
    assert {"deploy", "release"} <= _names(registry)
    assert "secret-notes" not in _names(registry)
    assert registry.get("deploy").path == (package / "SKILL.md").resolve()
    assert registry.get("deploy").package_ref == SkillPackageRef("agent", "a-deploy-folder", "main")
    # Resolving several shares scans an owner's home once. Loading the selected
    # packages into the receiver's registry does not reread unshared neighbours.
    assert metadata_reads[(secret / "SKILL.md").resolve()] == 1
    # Receiver-facing origin: indistinguishable from its own Skills, but filtered
    # by the receiver's allowlist like any global Skill, never always allowed.
    assert registry.get("deploy").origin == SKILL_ORIGIN_AGENT
    assert _allowed(registry, ["unrelated"]) == []
    receiver = runtime.agents.update("two", allowed_skills=["deploy"])
    runtime.invalidate_agent_skills("two")
    registry = runtime.skills_for(None, "two")
    assert _allowed(registry, ["deploy"]) == ["deploy"]

    # The owner's view is unchanged, including its always-allowed private Skills.
    owner_after = runtime.skills_for(None, "main")
    assert owner_after.get("deploy").package_ref == registry.get("deploy").package_ref
    assert _names(owner_after) == _names(owner_before)
    assert sorted(_allowed(owner_after, [])) == ["deploy", "release", "secret-notes"]

    # A config-Agent Run passes no identity id: the private-home boundary stays
    # identity-only, so the project bundle never carries shared Skills.
    assert "deploy" not in _names(runtime.skills_for(project.project_id))

    # No new group and no provenance hint: the shared Skill renders inside the
    # ordinary "Your own skills" group.
    catalog = runtime.system_prompts.render_skill_catalog(receiver, registry)
    labels = re.findall(r"^(\S[^\n]*):$", catalog.catalog_text, re.MULTILINE)
    assert set(labels) <= {"Bundled skills", "Your global skills", "Your own skills"}
    own_group = catalog.catalog_text.split("Your own skills:\n", 1)[1]
    own_group = own_group.split("</available_skills>", 1)[0]
    assert "- deploy: Shared playbook." in own_group


def test_sharing_a_package_at_the_home_root_never_selects_a_child(runtime: Runtime) -> None:
    runtime.agents.create("receiver")
    home = runtime.agent_skills_dir("main")
    write_skill(home, home.name, "Unshared child with the home's directory name.")
    authoring = runtime.skill_authoring
    authoring.set_pinned(home, home.name, True, writer=HUMAN_WRITER)
    document = home / "SKILL.md"
    document.write_text("---\nname: deploy\ndescription: Shared.\n---\nSteps.\n", encoding="utf-8")
    runtime.skill_policy.set_shared("main", "deploy", shared=True, receivers=["receiver"])
    runtime.invalidate_agent_skills("main")

    registry = runtime.skills_for(None, "receiver")
    assert not {home.name, "deploy"} & _names(registry)
    assert not runtime.agent_owns_private_skill("main", "deploy")
    assert runtime.skills_for(None, "main").get("deploy").path == document.resolve()
    assert authoring.record(home, "deploy") is None
    assert not authoring.history(home, "deploy")
    with pytest.raises(SkillAuthoringError):
        authoring.set_pinned(home, "deploy", False, writer=HUMAN_WRITER)
    assert authoring.records(home)[home.name].pinned
    assert not runtime.background_skill_protection("main", ["deploy"])

    inventory = runtime.skill_inventory()
    assert inventory["stale_shared"] == [{"agent_id": "main", "name": "deploy"}]
    [entry] = [row for row in inventory["skills"] if row["owner_id"] == "main"]
    assert entry["editable_scope"] is None and not entry["pinned"] and not entry["shared"]
    runtime.set_skill_package_disabled(entry["id"], disabled=True)
    runtime.invalidate_agent_skills("main")
    for agent in ("main", "receiver"):
        assert "deploy" not in _names(runtime.skills_for(None, agent))


def test_a_stale_shared_entry_warns_once_until_it_resolves_not_per_registry_build(
    runtime: Runtime, caplog: pytest.LogCaptureFixture, metadata_reads: Counter[Path]
) -> None:
    runtime.agents.create("two", "Two")
    runtime.skill_policy.set_shared("main", "deploy", shared=True, receivers=["two"])
    runtime.skill_policy.set_shared("main", "release", shared=True, receivers=["two"])
    runtime.skill_policy.set_shared("gone", "notes", shared=True, receivers=["two"])

    def warnings_of_builds(count: int) -> list[str]:
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            for _build in range(count):
                runtime.invalidate_agent_skills(None)
                runtime.skills_for(None, "two")
        return [record.getMessage() for record in caplog.records]

    # One warning per stale entry, however many receiver registries are built.
    first = warnings_of_builds(3)
    assert len(first) == 3
    assert any("gone" in message for message in first)
    assert any("deploy" in message for message in first)
    # The package appears, so the entry resolves; losing it again warns again.
    package = write_agent_skill(runtime.storage.data_dir, "main", "deploy", "Shared.")
    write_agent_skill(runtime.storage.data_dir, "main", "release", "Shared release.")
    secret = write_agent_skill(runtime.storage.data_dir, "main", "secret", "Unshared.")
    assert warnings_of_builds(2) == []
    runtime.skills_for(None, "main")
    metadata_reads.clear()
    assert runtime.skill_inventory()["stale_shared"] == [{"agent_id": "gone", "name": "notes"}]
    # Source, dependency, receiver and stale-share projections reuse one scan.
    assert metadata_reads[(secret / "SKILL.md").resolve()] == 1
    shutil.rmtree(package)
    [again] = warnings_of_builds(2)
    assert "deploy" in again


def test_background_protection_resolves_each_home_once_and_keeps_owner_precedence(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, metadata_reads: Counter[Path]
) -> None:
    data_dir = runtime.storage.data_dir
    for agent_id in ("a-owner", "z-owner", "unrelated"):
        runtime.agents.create(agent_id, agent_id)
    own = write_agent_skill(data_dir, "main", "duplicate", "Own wins.")
    own = own.rename(own.with_name("own-folder"))
    shared_one = write_agent_skill(data_dir, "a-owner", "shared-one", "First owner wins.")
    shared_one = shared_one.rename(shared_one.with_name("imported-folder"))
    for owner_id, private_names in (
        ("a-owner", ("duplicate", "shared-two")),
        ("z-owner", ("shared-one", "shared-three")),
        ("unrelated", ("private",)),
    ):
        for name in private_names:
            write_agent_skill(data_dir, owner_id, name, "Fixture.")
    for owner_id, shared_names in (
        ("a-owner", ("duplicate", "shared-one", "shared-two", "missing")),
        ("z-owner", ("shared-one", "shared-three")),
    ):
        for name in shared_names:
            runtime.skill_policy.set_shared(owner_id, name, shared=True, receivers=["main"])
    runtime.skill_policy.set_shared("unrelated", "private", shared=True, receivers=["a-owner"])
    runtime.skill_policy.set_shared("gone", "missing", shared=True, receivers=["main"])
    home_protection = {
        runtime.agent_skills_dir("main"): {"own-folder": "pinned"},
        runtime.agent_skills_dir("a-owner"): {
            "duplicate": "unknown",
            "imported-folder": "pinned",
            "shared-two": "unknown",
        },
        runtime.agent_skills_dir("z-owner"): {
            "shared-one": "unknown",
            "shared-three": "pinned",
        },
    }
    history_reads: Counter[Path] = Counter()

    def protection(home: Path) -> dict[str, str]:
        history_reads[home] += 1
        return home_protection[home]

    monkeypatch.setattr(runtime.skill_authoring, "background_protection", protection)
    metadata_reads.clear()
    assert runtime.background_skill_protection("main", iter(())) == {}
    assert not metadata_reads
    assert runtime.background_skill_protection(
        "main", iter(["shared-three", "duplicate", "shared-two", "shared-one", "missing"])
    ) == {
        "shared-three": "pinned",
        "duplicate": "pinned",
        "shared-two": "unknown",
        "shared-one": "pinned",
    }
    assert history_reads == dict.fromkeys(home_protection, 1)
    assert metadata_reads[(own / "SKILL.md").resolve()] == 1
    assert metadata_reads[(shared_one / "SKILL.md").resolve()] == 1
    assert all(reads == 1 for reads in metadata_reads.values())
    assert not any("unrelated" in path.parts for path in metadata_reads)

    # Operation-local lookups neither retain the previous owner nor need an
    # explicit registry invalidation when policy changes between calls.
    runtime.skill_policy.set_shared("a-owner", "shared-one", shared=False)
    assert runtime.background_skill_protection("main", ["shared-one"]) == {"shared-one": "unknown"}

    # Disabled packages cannot contribute protection for the package that takes
    # their place, either behind an own package or behind an earlier sharer.
    runtime.skill_policy.set_shared("a-owner", "shared-one", shared=True, receivers=["main"])
    for owner_id, name in (("a-owner", "shared-one"), ("main", "duplicate")):
        runtime.skill_policy.set_package_disabled(
            SkillPackageRef("agent", name, owner_id), disabled=True
        )
    assert runtime.background_skill_protection("main", ["shared-one", "duplicate"]) == {
        "shared-one": "unknown",
        "duplicate": "unknown",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["unreadable", "invalid_unordered", "missing", "directory"])
async def test_incomplete_roster_blocks_group_undo_but_allows_a_single_skill_revert(
    runtime: Runtime, deny_access: Callable[[Path], None], damage: str
) -> None:
    runtime.agents.create(
        "other", extension_owner="factory" if damage == "invalid_unordered" else None
    )
    state = SimpleNamespace(
        runtime=runtime, agent_delete_lock=asyncio.Lock(), event_bus=ServerEventBus()
    )
    writer = SkillWriter(
        actor="reflection",
        run_id="review",
        subject_created_at=runtime.agents.get("main").incarnation,
    )
    own, shared = (runtime.agent_skills_dir(owner) for owner in ("main", "other"))
    for root in (own, shared):
        runtime.skill_authoring.create(
            root,
            "demo",
            "---\nname: demo\ndescription: Test skill.\n---\n\n# Demo\n",
            writer=writer,
        )
    profile = shared.parent / "agent.json"
    if damage == "unreadable":
        deny_access(profile)
    elif damage == "invalid_unordered":
        profile.write_bytes(b"{")
    else:
        profile.unlink()
        if damage == "directory":
            profile.mkdir()

    handlers = skill_methods.method_handlers()
    [group] = (await call_rpc(handlers, "skill.activity", state, {}))["groups"]
    assert not group["can_undo"] and not group["undone"]
    [change] = group["changes"]
    assert change["action"] == "revert"
    for method in ("learning.undo", "learning.undo_skills"):
        params = {"agent_id": "main", "run_id": "review"}
        if method == "learning.undo_skills":
            params["expected"] = group["expected"]
        with pytest.raises(RpcError) as error:
            await call_rpc(learning_methods.method_handlers(), method, state, params)
        assert error.value.code == "domain_error"
        assert all((root / "demo").is_dir() for root in (own, shared))

    await call_rpc(
        handlers,
        "skill.revert",
        state,
        {
            "scope": change["scope"],
            "revisions": [change["id"]],
            "expected_incarnation": change["expected_incarnation"],
        },
    )
    assert not (own / "demo").exists() and (shared / "demo").is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope",
    [
        "shared",
        "linked_shared",
        "legacy_shared",
        "legacy_shared_reload",
        "disabled_owner",
        "project",
        "disabled_own_shared",
        "disabled_own_project",
        "disabled_own_only",
    ],
)
async def test_shared_skill_mutations_target_the_package_that_activation_resolves(
    config: Config, tmp_path: Path, scope: str
) -> None:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        data_dir = runtime.storage.data_dir
        legacy = scope.startswith("legacy_")
        agent_file = data_dir / "agents" / "main" / "agent.json"
        if legacy:
            persisted = json.loads(agent_file.read_text(encoding="utf-8"))
            persisted.pop("created_at")
            agent_file.write_text(json.dumps(persisted), encoding="utf-8")
            if scope.endswith("_reload"):
                runtime.reload_skills()
            # Reading old history must not invent provenance for existing work.
            assert runtime.learning_changes.of_run("main", "run-one").summary.skills == 0
            assert "created_at" not in json.loads(agent_file.read_text(encoding="utf-8"))
        for owner_id in ("a-owner", "z-owner"):
            runtime.agents.create(owner_id, owner_id)
            directory = write_agent_skill(data_dir, owner_id, "deploy", "Shared playbook.")
            if scope == "linked_shared" and owner_id == "a-owner":
                external = tmp_path / "outside" / "skills" / "my.package"
                external.parent.mkdir(parents=True)
                directory.rename(external)
                link_directory(directory, external)
            if scope != "disabled_own_only":
                runtime.skill_policy.set_shared(owner_id, "deploy", shared=True, receivers=["main"])
        own = None
        if scope.startswith("disabled_own"):
            own = (
                write_agent_skill(data_dir, "main", "deploy", "Disabled own playbook.") / "SKILL.md"
            )
            runtime.skill_policy.set_package_disabled(
                SkillPackageRef("agent", "deploy", "main"), disabled=True
            )
        project_id = None
        if scope == "disabled_owner":
            runtime.skill_policy.set_package_disabled(
                SkillPackageRef("agent", "deploy", "a-owner"), disabled=True
            )
        elif scope in {"project", "disabled_own_project"}:
            repo = tmp_path / "repo"
            write_project_skill(repo, "deploy", "Project playbook.")
            project_id = runtime.projects.create("p", "P", repo).project_id
        runtime.invalidate_agent_skills(None)
        if scope == "disabled_own_only":
            assert "deploy" not in _names(runtime.skills_for(None, "main"))
            assert own is not None
            visible = own
        else:
            visible = runtime.skills_for(project_id, "main").get("deploy").path
        packages = [
            data_dir / "agents" / owner_id / "skills" / "deploy" / "SKILL.md"
            for owner_id in ("a-owner", "z-owner")
        ]
        if own is not None:
            packages.append(own)
        before = {path: path.read_bytes() for path in [*packages, visible]}
        context = ToolContext(
            agent_id="main",
            session_id="session-one",
            run_id="run-one",
            tool_call_id="call-one",
            tool_name="skill_manage",
            tool_call_index=0,
            workspace=tmp_path,
            vbot_root=tmp_path,
            data_root=data_dir,
            cwd=tmp_path,
            skill_project_id=project_id,
            run_kind=RunKind.REFLECTION,
            permissions=PermissionBoundary.UNRESTRICTED,
        )

        result = await runtime.tools.dispatch(
            context,
            {
                "action": "patch",
                "name": "deploy",
                "old_string": "Use this skill.",
                "new_string": "Use the verified method.",
            },
            ["skill_manage"],
        )

        changed = {path for path, content in before.items() if path.read_bytes() != content}
        if scope in {"project", "disabled_own_project", "linked_shared"}:
            assert result["error"]["code"] == "skill_write_rejected"
            assert changed == set()
            if scope == "linked_shared":
                assert visible == tmp_path / "outside" / "skills" / "my.package" / "SKILL.md"
                assert not (tmp_path / "outside" / "skill-history.jsonl").exists()
        else:
            assert result["ok"] is True
            assert changed == {visible}
            if legacy:
                stamp = json.loads(agent_file.read_text(encoding="utf-8"))["created_at"]
                assert runtime.agents.get("main").created_at == stamp
                [revision] = runtime.skill_authoring.history(
                    visible.parent.parent, "deploy", limit=1
                )
                assert revision.subject_created_at == stamp
                assert runtime.learning_changes.of_run("main", "run-one").summary.skills == 1
                # Renaming the writing Agent preserves its incarnation and the
                # attribution in the other Agent's unmoved Skill history.
                await runtime.rename_agent("main", "renamed")
                assert runtime.agents.get("renamed").created_at == stamp
                undone = runtime.learning_changes.undo(
                    "renamed", "run-one", workspace=Path(runtime.agents.get("renamed").workspace)
                )
                assert undone.skills_changed
                assert visible.read_bytes() == before[visible]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selection",
    [
        "all",
        "selected",
        "excluded_target",
        "excluded_old",
        "own_shadow",
        "write_error",
        "owner_write_error",
        "automation_sync_error",
        "cancel_after_delete",
        "disabled_target",
        "own_target",
        "shared_target",
        "project_target",
        "project_old_shadow",
        "missing_requirement",
        "removed_dependency",
        "removed_dependency_fallback",
        "late_share",
    ],
)
async def test_a_deleted_skills_shares_and_automations_follow_it_or_are_named(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str
) -> None:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        allowed = ["*"] if selection == "all" else ["deploy-web"]
        excluded = {
            "excluded_target": ["deploy"],
            "excluded_old": ["deploy-web", "deploy"],
        }.get(selection, [])
        runtime.agents.create(
            "receiver", "Receiver", allowed_skills=allowed, excluded_skills=excluded
        )
        runtime.agents.update(
            "main",
            allowed_skills=[] if selection == "removed_dependency_fallback" else ["deploy-web"],
            excluded_skills=["deploy"],
        )
        data_dir = runtime.storage.data_dir
        write_agent_skill(data_dir, "main", "deploy-web", "Deploy the web app.")
        successor = write_agent_skill(data_dir, "main", "deploy", "Deploy anything.")
        if selection == "own_shadow":
            write_agent_skill(data_dir, "receiver", "deploy-web", "A different playbook.")
        runtime.skill_policy.set_shared(
            "main", "deploy-web", shared=selection != "late_share", receivers=["receiver"]
        )
        if selection == "late_share":
            skills = runtime._skill_operations()
            guard = skills.merge_guard

            @contextmanager
            def share_before_guard() -> Iterator[None]:
                runtime.skill_policy.set_shared(
                    "main", "deploy-web", shared=True, receivers=["receiver"]
                )
                with guard():
                    yield

            monkeypatch.setattr(skills, "merge_guard", share_before_guard)
        if selection == "disabled_target":
            runtime.skill_policy.set_package_disabled(
                SkillPackageRef("agent", "deploy", "main"), disabled=True
            )
        elif selection == "own_target":
            write_agent_skill(data_dir, "receiver", "deploy", "A different playbook.")
        elif selection == "shared_target":
            runtime.agents.create("another", "Another")
            write_agent_skill(data_dir, "another", "deploy", "Another shared playbook.")
            runtime.skill_policy.set_shared(
                "another", "deploy", shared=True, receivers=["receiver"]
            )
        elif selection in {"project_target", "project_old_shadow"}:
            repo = tmp_path / "repo"
            write_project_skill(repo, "deploy", "The Project's playbook.")
            if selection == "project_old_shadow":
                write_project_skill(repo, "deploy-web", "The Project's old playbook.")
            runtime.projects.create("p", "P", repo)
        elif selection in {
            "missing_requirement",
            "removed_dependency",
            "removed_dependency_fallback",
        }:
            required = "missing-helper" if selection == "missing_requirement" else "deploy-web"
            if selection == "removed_dependency_fallback":
                write_skill(data_dir / "skills", "deploy-web", "Unselected global fallback.")
            path = successor / "SKILL.md"
            path.write_text(
                path.read_text(encoding="utf-8").replace(
                    "description: Deploy anything.",
                    "description: Deploy anything.\nmetadata:\n  vbot:\n"
                    f"    requirements: {{skill: {required}}}",
                ),
                encoding="utf-8",
            )
        if selection in {"write_error", "owner_write_error"}:
            update = runtime.agents.update
            failing_agent = "main" if selection == "owner_write_error" else "receiver"

            def fail_receiver_update(agent_id: str, **changes: Any) -> Any:
                if agent_id == failing_agent:
                    raise OSError("fixture configuration write failure")
                return update(agent_id, **changes)

            monkeypatch.setattr(runtime.agents, "update", fail_receiver_update)
        job = await runtime.cron_service.create_job(
            agent_id="main",
            name="Nightly",
            prompt="/deploy-web tonight",
            schedule_type="interval",
            interval_seconds=3600,
        )
        context = ToolContext(
            agent_id="main",
            session_id="session-one",
            run_id="run-one",
            tool_call_id="call-one",
            tool_name="skill_manage",
            tool_call_index=0,
            workspace=tmp_path,
            vbot_root=tmp_path,
            data_root=data_dir,
            cwd=tmp_path,
            permissions=PermissionBoundary.UNRESTRICTED,
        )
        home = runtime.agent_skills_dir("main")
        protected_files = [
            home / "deploy-web" / "SKILL.md",
            home / "deploy" / "SKILL.md",
            data_dir / "skills" / "policy.json",
            data_dir / "agents" / "main" / "agent.json",
            data_dir / "agents" / "receiver" / "agent.json",
        ]
        before = {path: path.read_bytes() for path in protected_files}
        history_before = runtime.skill_authoring.history(home, "deploy-web")

        with monkeypatch.context() as interrupted:
            if selection == "automation_sync_error":
                fail_cron_sync(interrupted, data_dir)
            merge = runtime.tools.dispatch(
                context,
                {"action": "delete", "name": "deploy-web", "absorbed_into": "deploy"},
                ["skill_manage"],
            )
            if selection == "cancel_after_delete":
                loop = asyncio.get_running_loop()
                move_shared = runtime.skill_policy.move_shared

                def cancel_after_delete(*args: Any) -> Any:
                    # Cancel while the worker is moving the deleted Skill's shares.
                    loop.call_soon_threadsafe(task.cancel)
                    return move_shared(*args)

                interrupted.setattr(runtime.skill_policy, "move_shared", cancel_after_delete)
                task = asyncio.create_task(merge)
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert not (home / "deploy-web").exists()
                assert runtime.cron_service.get_job(job.id).prompt == "/deploy tonight"
                return
            result = await merge
        if selection == "late_share":
            monkeypatch.setattr(skills, "merge_guard", guard)

        if selection in {
            "disabled_target",
            "own_target",
            "shared_target",
            "project_target",
            "missing_requirement",
            "removed_dependency",
            "removed_dependency_fallback",
        }:
            assert result["error"]["code"] == "skill_merge_blocked"
            assert all(path.read_bytes() == content for path, content in before.items())
            assert runtime.cron_service.get_job(job.id).prompt == "/deploy-web tonight"
            assert runtime.skill_authoring.archived(home) == []
            assert runtime.skill_authoring.history(home, "deploy-web") == history_before
            # Refusal preserves actual access, not just the old selection entry.
            loaded = await runtime.tools.dispatch(
                replace(
                    context,
                    agent_id="receiver",
                    tool_name="skill",
                    allowed_skills=allowed,
                    project_id=None,
                ),
                {"name": "deploy-web"},
                ["skill"],
            )
            assert loaded["ok"] is True
            assert loaded["data"]["status"] == "loaded"
            return

        assert result["ok"] is True
        assert ("durability_warning" in result["data"]) is (selection == "automation_sync_error")
        if selection in {"write_error", "owner_write_error"}:
            assert "\nWarning:" in result["data"]["content"]
            failure_label = f"Agent '{runtime.agents.get(failing_agent).name}'"
            assert failure_label in result["data"]["content"].split("\nWarning:", 1)[1]
        else:
            assert result["data"]["content"].endswith(
                "\nNote: These now use Skill 'deploy' in place of 'deploy-web': the share with "
                "Agent 'Receiver'; Automation 'Nightly'."
            )
        assert runtime.skill_policy.load().shared == {"main": {"deploy": frozenset({"receiver"})}}
        assert _names(runtime.skills_for(None, "receiver")) >= {"deploy"}
        receiver = runtime.agents.get("receiver")
        has_access = selection not in {"excluded_old", "own_shadow", "write_error"}
        assert (
            runtime.skills_for(None, "receiver").is_allowed("deploy", receiver.allowed_skills)
            is has_access
        )
        loaded = await runtime.tools.dispatch(
            replace(
                context,
                agent_id="receiver",
                tool_name="skill",
                allowed_skills=receiver.allowed_skills,
            ),
            {"name": "deploy"},
            ["skill"],
        )
        assert loaded["ok"] is has_access
        if has_access:
            assert loaded["data"]["status"] == "loaded"
        if selection == "all" or not has_access:
            assert receiver.allowed_skills == allowed
            assert receiver.excluded_skills == excluded
        else:
            assert receiver.allowed_skills == ["deploy-web", "deploy"]
            assert receiver.excluded_skills == [name for name in excluded if name != "deploy"]
        owner = runtime.agents.get("main")
        if selection == "owner_write_error":
            assert owner.allowed_skills == ["deploy-web"]
            assert owner.excluded_skills == ["deploy"]
        else:
            assert owner.allowed_skills == ["deploy-web", "deploy"]
            assert owner.excluded_skills == []
            assert runtime.skills_for(None, "main").is_allowed("deploy", owner.allowed_skills)
        assert runtime.cron_service.get_job(job.id).prompt == "/deploy tonight"
        [revision] = runtime.skill_authoring.history(home, "deploy-web", limit=1)
        assert [reference.to_dict() for reference in revision.followed] == [
            {"kind": "shared", "id": "receiver", "name": "Receiver"},
            {"kind": "automation", "id": job.id, "name": "Nightly"},
        ]

        # Without absorbed_into nothing holds the instructions: nothing moves, and
        # the result names what still points at the deleted Skill.
        write_agent_skill(data_dir, "main", "deploy-old", "Deploy the old way.")
        runtime.skill_policy.set_shared("main", "deploy-old", shared=True, receivers=["receiver"])
        old_job = await runtime.cron_service.create_job(
            agent_id="main",
            name="Weekly",
            prompt="/deploy-old now",
            schedule_type="interval",
            interval_seconds=3600,
        )

        result = await runtime.tools.dispatch(
            context, {"action": "delete", "name": "deploy-old"}, ["skill_manage"]
        )

        assert result["data"]["content"].endswith(
            "\nWarning: These still name 'deploy-old', which no longer exists: the share with "
            "Agent 'Receiver'; Automation 'Weekly'. Name them in your reply so the user can "
            "change or remove them."
        )
        assert runtime.skill_policy.load().shared["main"]["deploy-old"] == {"receiver"}
        assert runtime.cron_service.get_job(old_job.id).prompt == "/deploy-old now"
        [revision] = runtime.skill_authoring.history(home, "deploy-old", limit=1)
        assert revision.followed == ()
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_invalid_share_policy_blocks_retargeting_before_any_package_or_agent_move(
    config: Config, tmp_path: Path
) -> None:
    config._data["RESOURCES_PATH"] = str(tmp_path / "resources")
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        runtime.agents.create("archived")
        entry = await runtime.archive.archive_agent("archived")
        path = runtime.skill_policy.policy_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"format_version":1,"share_bindings":[[]]}', encoding="utf-8")
        before = path.read_bytes()
        home = runtime.agent_skills_dir("main")
        source = write_agent_skill(config.data_dir, "main", "deploy", "Private.")
        write_agent_skill(config.data_dir, "main", "target", "Successor.")
        document = source / "SKILL.md"
        original = document.read_bytes()
        for args in (
            {"action": "publish", "name": "deploy"},
            {"action": "delete", "name": "deploy", "absorbed_into": "target"},
        ):
            context = tool_context("skill_manage", config.data_dir, agent_id="main")
            result = await runtime.tools.dispatch(context, args, ["skill_manage"])
            assert result["error"]["code"] == "skill_write_rejected"
            assert result["error"]["retryable"] is False
            assert document.read_bytes() == original
            assert runtime.skill_authoring.archived(home) == []
            assert not (runtime.global_skills_dir / "deploy").exists()

        assert (await runtime.archive.restore_check(entry.entry_id)).possible
        check = await runtime.archive.restore_check(entry.entry_id, target_id="returned")
        assert [item.code for item in check.blockers] == ["skill_policy_unavailable"]
        with pytest.raises(ArchiveNotRestorableError) as refused:
            await runtime.archive.restore(entry.entry_id, target_id="returned")
        assert refused.value.blockers == check.blockers
        assert not runtime.agents.exists("returned")
        assert path.read_bytes() == before

        # A valid legacy declaration is unconfirmed, not a malformed policy.
        path.write_text(
            '{"format_version":1,"shared":{"main":{"deploy":["archived"]}}}',
            encoding="utf-8",
        )
        assert (await runtime.archive.restore_check(entry.entry_id, target_id="returned")).possible
        await runtime.archive.restore(entry.entry_id, target_id="returned")
        assert runtime.agents.exists("returned")
        assert not runtime.shared_skill_receivers("main")
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_skill_manage_publishes_into_and_changes_only_the_global_home(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        runtime.agents.create("receiver", "Receiver")
        runtime.agents.update("main", allowed_skills=["review"])
        data_dir = runtime.storage.data_dir
        write_agent_skill(data_dir, "main", "deploy", "Deploy the app.")
        write_agent_skill(data_dir, "main", "draft", "An unfinished draft.")
        runtime.skill_policy.set_shared("main", "deploy", shared=True, receivers=["receiver"])
        private_draft = SkillPackageRef("agent", "draft", "main")
        runtime.skill_policy.set_package_disabled(private_draft, disabled=True)
        folder = tmp_path / "team-skills"
        write_skill(folder, "team", "A team Skill.")
        runtime.storage.update_settings_sections({"skills": {"directories": [str(folder)]}})
        runtime.reload_skills()
        context = ToolContext(
            agent_id="main",
            session_id="session-one",
            run_id="run-one",
            tool_call_id="call-one",
            tool_name="skill_manage",
            tool_call_index=0,
            workspace=tmp_path,
            vbot_root=tmp_path,
            data_root=data_dir,
            cwd=tmp_path,
            permissions=PermissionBoundary.UNRESTRICTED,
        )

        async def call(arguments: dict[str, Any]) -> dict[str, Any]:
            return await runtime.tools.dispatch(context, arguments, ["skill_manage"])

        published = await call({"action": "publish", "name": "deploy"})
        await call({"action": "publish", "name": "draft"})

        assert published["ok"] is True
        # What pointed at the private packages follows them: the share ends, the
        # turned-off draft stays off as the global package, and the publisher
        # keeps both Skills through its allowlist.
        policy = runtime.skill_policy.load()
        assert policy.shared == {}
        assert SkillPackageRef("home", "draft") in policy.disabled_packages
        assert private_draft not in policy.disabled_packages
        assert runtime.agents.get("main").allowed_skills == ["review", "deploy", "draft"]
        for agent_id in ("main", "receiver"):
            registry = runtime.skills_for(None, agent_id)
            assert registry.get("deploy").origin == SKILL_ORIGIN_GLOBAL
            assert "draft" not in _names(registry)

        patched = await call(
            {
                "action": "patch",
                "name": "deploy",
                "old_string": "Use this skill.",
                "new_string": "Use this skill with care.",
            }
        )
        folder_patch = await call(
            {"action": "patch", "name": "team", "old_string": "Use", "new_string": "Try"}
        )

        assert patched["ok"] is True
        assert "with care" in (data_dir / "skills" / "deploy" / "SKILL.md").read_text("utf-8")
        assert folder_patch["error"]["message"].startswith(
            "Skill 'team' comes from a skill folder or an Extension and is read-only"
        )
        assert "Use this skill." in (folder / "team" / "SKILL.md").read_text("utf-8")

        # Changes to private shares also apply when their only receiver is archived.
        for name in ("published", "absorbed", "successor"):
            write_agent_skill(data_dir, "main", name, "Private instructions.")
        for name in ("published", "absorbed"):
            runtime.skill_policy.set_shared("main", name, shared=True, receivers=["receiver"])
        archived = await runtime.archive.archive_agent("receiver")
        assert (await call({"action": "publish", "name": "published"}))["ok"]
        assert (await call({"action": "delete", "name": "absorbed", "absorbed_into": "successor"}))[
            "ok"
        ]
        for name in ("published", "absorbed"):
            write_agent_skill(data_dir, "main", name, "New private instructions.")
        await runtime.archive.restore(archived.entry_id, target_id="returned")
        assert runtime.shared_skill_receivers("main") == {"successor": {"returned"}}
        restored = runtime.skills_for(None, "returned")
        assert restored.get("published").origin == SKILL_ORIGIN_GLOBAL
        assert "absorbed" not in _names(restored)
        assert restored.get("successor").origin == SKILL_ORIGIN_AGENT

        # A failed policy write after the package moved has a different outcome
        # from a refusal before publication. Readers must see the actual package.
        def fail_policy_write(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("fixture disk full")

        with monkeypatch.context() as blocked:
            blocked.setattr("core.skills.policy.write_json_document", fail_policy_write)
            failed = await call({"action": "publish", "name": "successor"})
        assert failed["error"]["code"] == "skill_write_error"
        assert runtime.skills_for(None, "returned").get("successor").origin == SKILL_ORIGIN_GLOBAL
    finally:
        runtime.stop()


def test_unsharing_or_disabling_removes_a_shared_skill_from_receivers_live(
    runtime: Runtime,
) -> None:
    runtime.agents.create("two", "Two")
    write_agent_skill(runtime.storage.data_dir, "main", "deploy", "Shared.")
    runtime.skill_policy.set_shared("main", "deploy", shared=True, receivers=["two"])
    runtime.invalidate_agent_skills(None)
    assert "deploy" in _names(runtime.skills_for(None, "two"))

    runtime.skill_policy.set_shared("main", "deploy", shared=False)
    runtime.invalidate_agent_skills(None)
    assert "deploy" not in _names(runtime.skills_for(None, "two"))
    assert runtime.shared_skill_receivers("main") == {}

    runtime.skill_policy.set_shared("main", "deploy", shared=True, receivers=["two"])
    runtime.invalidate_agent_skills(None)
    assert "deploy" in _names(runtime.skills_for(None, "two"))
    runtime.skill_policy.set_package_disabled(
        SkillPackageRef("agent", "deploy", "main"), disabled=True
    )
    runtime.reload_skills()
    assert "deploy" not in _names(runtime.skills_for(None, "two"))


def test_installed_private_and_global_skills_refresh_live_visibility(
    runtime: Runtime, tmp_path: Path
) -> None:
    source = tmp_path / "incoming"
    source.mkdir()
    document = "---\nname: imported\ndescription: First description.\n---\nBody\n"
    (source / "SKILL.md").write_text(document, encoding="utf-8")
    runtime.agents.create("receiver", "Receiver", allowed_skills=["imported"])
    runtime.agents.update("main", allowed_skills=[])
    runtime.skills_for(None, "main")
    runtime.skills_for(None, "receiver")
    state = SimpleNamespace(
        runtime=runtime, agent_delete_lock=asyncio.Lock(), event_bus=ServerEventBus()
    )
    handlers = skill_methods.method_handlers()

    def install(params: dict[str, Any]) -> None:
        asyncio.run(call_rpc(handlers, "skill.install", state, params))

    install({"source": str(source), "scope": "agent:main"})
    assert _allowed(runtime.skills_for(None, "main"), []) == ["imported"]
    assert "imported" not in _names(runtime.skills_for(None, "receiver"))

    runtime.skill_policy.set_shared("main", "imported", shared=True, receivers=["receiver"])
    runtime.invalidate_agent_skills(None)
    assert runtime.skills_for(None, "receiver").get("imported").description == (
        "First description."
    )
    # Replacing the owner's package refreshes what the receiver sees.
    (source / "SKILL.md").write_text(document.replace("First", "Updated"), encoding="utf-8")
    install({"source": str(source), "scope": "agent:main", "replace": True})
    assert runtime.skills_for(None, "receiver").get("imported").description == (
        "Updated description."
    )

    # A global install is visible but, unlike a private one, not always allowed.
    (source / "SKILL.md").write_text(
        document.replace("imported", "global-import"), encoding="utf-8"
    )
    install({"source": str(source), "scope": "global"})
    assert runtime.skills_for(None, "main").get("global-import")
    assert "global-import" not in _allowed(runtime.skills_for(None, "main"), [])

    # The inventory carries each writable package's history record.
    [entry] = [
        entry
        for entry in runtime.skill_inventory()["skills"]
        if entry["name"] == "imported" and entry["editable_scope"] == "agent:main"
    ]
    assert (entry["created_by"], entry["changed_by"], entry["pinned"]) == ("human", "human", False)

    # Deleting archives the package: it leaves every registry, the inventory lists
    # it under its home, and the skill Tool's archive lookup finds it.
    asyncio.run(
        call_rpc(handlers, "skill.delete", state, {"scope": "agent:main", "name": "imported"})
    )
    assert "imported" not in _names(runtime.skills_for(None, "receiver"))
    [archived] = runtime.skill_inventory()["archived"]
    assert (archived["scope"], archived["name"], archived["reason"]) == (
        "agent:main",
        "imported",
        "deleted",
    )
    found = runtime.archived_skill("main", "imported")
    assert found is not None and found.archive_id == archived["archive_id"]
    assert runtime.archived_skill("receiver", "imported") is None


def test_manager_lists_inspects_and_evaluates_each_same_name_package(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "VBOT_TEST_GLOBAL_REQUIRED",
        "VBOT_TEST_PROJECT_OPTIONAL",
        "VBOT_TEST_PRIVATE_REQUIRED",
    ):
        monkeypatch.delenv(name, raising=False)
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        runtime.agents.create("two", "Two")
        repo = tmp_path / "repo"
        repo.mkdir()
        runtime.projects.create("p", "P", repo)
        write_skill(runtime.global_skills_dir, "inventory-helper", "Dependency.")
        extra = tmp_path / "external"
        packages: tuple[tuple[Path, str, dict[str, object]], ...] = (
            (runtime.global_skills_dir, "global", {"env": "VBOT_TEST_GLOBAL_REQUIRED"}),
            (
                repo / ".opencode" / "skills",
                "project",
                {
                    "all": [{"skill": "inventory-helper"}],
                    "optional": [{"env": "VBOT_TEST_PROJECT_OPTIONAL"}],
                },
            ),
            (runtime.agent_skills_dir("main"), "main", {}),
            (runtime.agent_skills_dir("two"), "two", {"env": "VBOT_TEST_PRIVATE_REQUIRED"}),
            (extra, "external", {}),
        )
        for root, label, requirements in packages:
            package = root / "duplicate"
            package.mkdir(parents=True)
            frontmatter = yaml.safe_dump(
                {
                    "name": "duplicate",
                    "description": label,
                    "metadata": {"vbot": {"requirements": requirements}},
                }
            )
            (package / "SKILL.md").write_text(f"---\n{frontmatter}---\n", encoding="utf-8")
        runtime.storage.save_settings(
            {**runtime.storage.load_settings(), "skill_directories": [str(extra)]}
        )
        runtime.skill_policy.set_shared("main", "duplicate", shared=True, receivers=["two"])
        # Per package: status, missing, optional missing, and the editable scope.
        expected: dict[str, tuple[str, list[str], list[str], str | None]] = {
            "global": (
                "unavailable",
                ["missing environment variable 'VBOT_TEST_GLOBAL_REQUIRED'"],
                [],
                "global",
            ),
            "project": (
                "available",
                [],
                ["missing environment variable 'VBOT_TEST_PROJECT_OPTIONAL'"],
                None,
            ),
            "main": ("available", [], [], "agent:main"),
            "two": (
                "unavailable",
                ["missing environment variable 'VBOT_TEST_PRIVATE_REQUIRED'"],
                [],
                "agent:two",
            ),
            # Only packages in the real global and private write roots are editable.
            "external": ("available", [], [], None),
        }

        def duplicates() -> dict[str, dict[str, Any]]:
            return {
                entry["description"]: entry
                for entry in runtime.skill_inventory()["skills"]
                if entry["name"] == "duplicate"
            }

        entries = duplicates()
        assert entries.keys() == expected.keys()
        assert len({entry["id"] for entry in entries.values()}) == len(entries)
        for label, (status, missing, optional_missing, scope) in expected.items():
            entry = entries[label]
            assert (entry["status"], entry["missing"], entry["optional_missing"]) == (
                status,
                missing,
                optional_missing,
            )
            assert entry["editable_scope"] == scope
            inspection = runtime.inspect_skill(entry["id"])
            assert inspection["id"] == entry["id"]
            assert "canonical_id" not in inspection
            assert f"description: {label}" in inspection["content"]
            assert (
                inspection["content_revision"]
                == hashlib.sha256(inspection["content"].encode()).hexdigest()
            )
        assert runtime.skills_for(None, "main").availability_for("duplicate").state == "available"

        # An old bookmark can still read its document. Only uniquely matched
        # global entries can redirect the manager to a current inventory row.
        for root, label, _ in packages:
            folder = root.resolve().as_posix()
            owner = label if label in {"main", "two"} else ""
            old_id = hashlib.sha256(
                f"{folder}\0{folder}/duplicate/SKILL.md\0{owner}".encode()
            ).hexdigest()
            current_id = entries[label]["id"]
            if owner:
                assert current_id == old_id
                continue
            assert current_id != old_id
            old = runtime.inspect_skill(old_id)
            assert old["id"] == old_id
            assert f"description: {label}" in old["content"]
            assert old.get("canonical_id") == (None if label == "project" else current_id)
            with pytest.raises(ValueError):
                runtime.set_skill_package_disabled(old_id, disabled=True)

        # Turning each package off outranks every other state but keeps the
        # details; ids are stable across inventory passes.
        for entry in entries.values():
            runtime.set_skill_package_disabled(entry["id"], disabled=True)
        disabled = duplicates()
        assert {label: entry["id"] for label, entry in disabled.items()} == {
            label: entry["id"] for label, entry in entries.items()
        }
        for label, (_status, missing, optional_missing, _scope) in expected.items():
            assert (
                disabled[label]["status"],
                disabled[label]["missing"],
                disabled[label]["optional_missing"],
            ) == ("disabled", missing, optional_missing)

        (runtime.agent_skills_dir("two") / "duplicate" / "SKILL.md").unlink()
        with pytest.raises(ValueError):
            runtime.inspect_skill(entries["two"]["id"])
        # Inspection never addresses arbitrary client filesystem paths.
        with pytest.raises(ValueError):
            runtime.inspect_skill(str(extra / "duplicate" / "SKILL.md"))
    finally:
        runtime.stop()


def _write_skill_requiring(root: Path, name: str, dependency: str) -> None:
    package = root / name
    package.mkdir(parents=True)
    frontmatter = yaml.safe_dump(
        {
            "name": name,
            "description": f"Needs {dependency}.",
            "metadata": {"vbot": {"requirements": {"all": [{"skill": dependency}]}}},
        }
    )
    (package / "SKILL.md").write_text(f"---\n{frontmatter}---\n", encoding="utf-8")


@pytest.mark.parametrize("links", ["directories", "documents"])
def test_inventory_follows_the_activated_package_through_links(
    runtime: Runtime, links: str
) -> None:
    # The linked global folder also names an unrelated private package with a
    # history record. Document links instead share a file in the private home.
    global_root = runtime.global_skills_dir
    target = write_skill(global_root, "deploy", "Global.").rename(global_root / "my.package")
    home = runtime.agent_skills_dir("main")
    write_skill(home, "other", "Private.").rename(home / target.name)
    document = target / "SKILL.md"
    if links == "documents":
        document = home / "common.md"
        document.write_bytes((target / "SKILL.md").read_bytes())
    for name in ("deploy", "ship"):
        if links == "directories":
            link_directory(home / name, target)
        else:
            (home / name).mkdir()
            try:
                (home / name / "SKILL.md").symlink_to(document)
            except OSError as error:
                pytest.skip(f"Symlinks unavailable: {error}")
    runtime.reload_skills()
    activated = runtime.skills_for(None, "main").get("deploy").package_ref
    assert activated == SkillPackageRef("agent", "deploy", "main")

    async def usage(*, restored_names: frozenset[str]) -> list[SkillActivationUse]:
        return [SkillActivationUse(1, "main", "deploy", "2026-09-01T10:00:00.000000Z", activated)]

    state = SimpleNamespace(
        runtime=runtime,
        event_bus=ServerEventBus(),
        statistics_service=SimpleNamespace(skill_package_usage_async=usage),
    )
    inventory = asyncio.run(call_rpc(skill_methods.method_handlers(), "skill.inventory", state, {}))
    entries = {
        (entry["package"]["name"], entry["owner_id"]): entry for entry in inventory["skills"]
    }
    private = entries["deploy", "main"]
    assert private["package"] == activated.to_dict()
    assert private["uses"] == 1 and entries["my.package", None]["uses"] == 0
    assert entries["my.package", "main"]["created_at"] is not None
    assert private["created_at"] is None
    runtime.skill_authoring.set_pinned(home, "other", True, writer=HUMAN_WRITER)
    assert runtime.background_skill_protection("main", ["other", "deploy"]) == {"other": "pinned"}
    [agent] = inventory["agents"]
    grant = next(row for row in agent["skills"] if row["name"] == "deploy")
    assert (grant["own"], grant["grant"], grant["package_id"]) == (True, "own", private["id"])

    # The second link has a duplicate declaration. It remains inspectable,
    # but cannot turn off the first package through a shared id.
    duplicate = entries["ship", "main"]
    assert duplicate["status"] == "invalid" and duplicate["id"] != private["id"]
    assert runtime.inspect_skill(duplicate["id"])["content"] == document.read_text("utf-8")
    with pytest.raises(ValueError):
        runtime.set_skill_package_disabled(duplicate["id"], disabled=True)

    # With no declared name both aliases load. Their ids survive the metadata
    # change, and only the selected alias is disabled.
    document.write_bytes(b"---\ndescription: Deploy.\n---\nSteps.\n")
    usage_rows = asyncio.run(call_rpc(skill_methods.method_handlers(), "skill.usage", state, {}))
    uses = {row["id"]: row["uses"] for row in usage_rows["usage"]}
    assert uses[private["id"]] == 1 and uses[duplicate["id"]] == 0
    runtime.set_skill_package_disabled(duplicate["id"], disabled=True)
    assert runtime.skill_policy.load().disabled_packages == {
        SkillPackageRef("agent", "ship", "main")
    }


def test_manager_projects_each_agents_effective_skill_access(
    runtime: Runtime, tmp_path: Path, metadata_reads: Counter[Path]
) -> None:
    from core.agents import AgentPlacement

    for name in ("alpha", "beta", "zeta"):
        write_skill(runtime.global_skills_dir, name, f"{name} playbook.")
    _write_skill_requiring(runtime.global_skills_dir, "needs-alpha", "alpha")
    runtime.reload_skills()
    repo = tmp_path / "repo"
    write_skill(repo / ".opencode" / "skills", "project-playbook", "Project playbook.")
    write_skill(repo / ".opencode" / "skills", "zeta", "Project zeta playbook.")
    write_skill(repo / ".opencode" / "skills", "beta", "Disabled Project package.")
    runtime.projects.create("p", "P", repo)
    runtime.projects.update("p", skills_project_disabled=["beta"])
    for name in ("main-private", "main-off", "zeta"):
        write_agent_skill(runtime.storage.data_dir, "main", name, "Main playbook.")
    runtime.agents.update(
        "main", root_project_id="p", excluded_skills=["alpha", "main-off", "zeta"]
    )
    # A root Project that no longer exists falls back to the Agent's own scope.
    runtime.agents.create(
        "two", "Two", allowed_skills=["beta"], placement=AgentPlacement("private", "main")
    )
    runtime.agents.update("two", root_project_id="gone")

    # The manager refresh reads external changes even while the runtime keeps
    # an older scoped registry, and every projection shares those fresh reads.
    runtime.skills_for("p", "main")
    (runtime.global_skills_dir / "beta" / "SKILL.md").write_text(
        "---\nname: beta\ndescription: Fresh metadata fixture.\n---\nFixture.\n", encoding="utf-8"
    )
    metadata_reads.clear()
    inventory = runtime.skill_inventory()
    assert metadata_reads and set(metadata_reads.values()) == {1}
    assert (
        next(
            entry
            for entry in inventory["skills"]
            if entry["name"] == "beta" and entry["project_id"] is None
        )["description"]
        == "Fresh metadata fixture."
    )
    main, two = inventory["agents"]
    assert two["placement"] == {"kind": "private", "owner_id": "main", "orphaned": False}
    watched = {
        "alpha",
        "beta",
        "zeta",
        "needs-alpha",
        "project-playbook",
        "main-private",
        "main-off",
    }

    def grants(agent: dict[str, Any]) -> dict[str, tuple[bool, str, bool]]:
        return {
            skill["name"]: (skill["own"], skill["grant"], skill["available"])
            for skill in agent["skills"]
            if skill["name"] in watched
        }

    assert {key: main[key] for key in main if key != "skills"} == {
        "id": "main",
        "incarnation": runtime.agents.get("main").incarnation,
        "name": runtime.agents.get("main").name,
        "root_project_id": "p",
        "allowed_skills": ["*"],
        "excluded_skills": ["alpha", "main-off", "zeta"],
        "mode": "all",
        "placement": {"kind": "chat"},
    }
    assert [skill["name"] for skill in main["skills"]] == sorted(
        skill["name"] for skill in main["skills"]
    )
    assert grants(main) == {
        "alpha": (False, "excluded", True),
        # An excluded dependency makes its dependent unavailable.
        "needs-alpha": (False, "allowed", False),
        "beta": (False, "allowed", True),
        # The root Project's grant outranks the allowlist and an exclusion, even of
        # a same-named own package.
        "zeta": (True, "project", True),
        "project-playbook": (False, "project", True),
        "main-private": (True, "own", True),
        # Exclusions turn off own Skills too.
        "main-off": (True, "excluded", True),
    }
    assert (two["root_project_id"], two["mode"], two["excluded_skills"]) == ("gone", "selected", [])
    assert grants(two) == {
        "alpha": (False, "not_selected", True),
        "needs-alpha": (False, "not_selected", False),
        "beta": (False, "allowed", True),
        "zeta": (False, "not_selected", True),
    }
    # ``package_id`` names the inventory entry of the package that wins for the Agent.
    entries = {
        (entry["name"], entry["owner_id"], entry["project_id"]): entry["id"]
        for entry in inventory["skills"]
    }
    package_ids = {skill["name"]: skill["package_id"] for skill in main["skills"]}
    assert package_ids["main-private"] == entries[("main-private", "main", None)]
    assert package_ids["project-playbook"] == entries[("project-playbook", None, "p")]
    assert package_ids["alpha"] == entries[("alpha", None, None)]
    assert package_ids["beta"] == entries[("beta", None, None)]
    [beta] = [row for row in inventory["projects"][0]["skills"] if row["name"] == "beta"]
    assert beta == {"name": "beta", "package_id": entries[("beta", None, "p")], "active": False}


def test_manager_projects_each_projects_skill_pool(runtime: Runtime, tmp_path: Path) -> None:
    bundled, shadowed = [
        skill.name for skill in runtime.skills.list_all() if skill.origin == "bundled"
    ][:2]
    write_skill(runtime.global_skills_dir, "deploy", "Global deploy.")
    external = tmp_path / "external"
    write_skill(external, "external", "Configured directory Skill.")
    runtime.storage.save_settings(
        {**runtime.storage.load_settings(), "skill_directories": [str(external)]}
    )
    runtime.reload_skills()
    repo = tmp_path / "repo"
    project_root = repo / ".opencode" / "skills"
    for name in ("project-playbook", "muted", shadowed):
        write_skill(project_root, name, f"Project {name}.")
    runtime.projects.create("b-project", "Beta", repo)
    runtime.projects.update("b-project", skills_project_disabled=["muted"])
    other_repo = tmp_path / "other"
    other_repo.mkdir()
    runtime.projects.create(
        "a-project",
        "alpha",
        other_repo,
        sources=[{"id": f"folder:{project_root.as_posix()}", "enabled": True}],
    )

    inventory = runtime.skill_inventory()

    # Sorted by display name, case-insensitively.
    assert [project["project_id"] for project in inventory["projects"]] == [
        "a-project",
        "b-project",
    ]
    project = inventory["projects"][1]
    assert {key: project[key] for key in project if key != "skills"} == {
        "project_id": "b-project",
        "name": "Beta",
        "skills_project_disabled": ["muted"],
    }
    pool = {skill["name"]: skill["active"] for skill in project["skills"]}
    assert [skill["name"] for skill in project["skills"]] == sorted(pool)
    # Only the Project's own Skills belong to its pool (never global or bundled).
    assert pool == {
        "project-playbook": True,
        "muted": False,
        shadowed: True,
    }
    assert {bundled, "deploy", "external"}.isdisjoint(pool)
    # Every package names the Project whose directory holds it.
    project_entries = {
        entry["name"]: entry for entry in inventory["skills"] if entry["project_id"] == "b-project"
    }
    assert project_entries.keys() == {"project-playbook", "muted", shadowed}
    assert all(
        entry["project_id"] is None
        for entry in inventory["skills"]
        if entry["origin"] in {"global", "bundled", "agent"}
    )
    package_ids = {skill["name"]: skill["package_id"] for skill in project["skills"]}
    assert package_ids[shadowed] == project_entries[shadowed]["id"]
    other_project = inventory["projects"][0]
    other_id = next(
        skill["package_id"]
        for skill in other_project["skills"]
        if skill["name"] == "project-playbook"
    )
    assert other_id != package_ids["project-playbook"]
    # Earlier inventories exposed the physical package id without a Project.
    document = project_root / "project-playbook" / "SKILL.md"
    previous_id = hashlib.sha256(
        f"{project_root.resolve().as_posix()}\0{document.resolve().as_posix()}\0".encode()
    ).hexdigest()
    with pytest.raises(ValueError):
        runtime.set_skill_package_disabled(previous_id, disabled=True)
    result = runtime.set_skill_package_disabled(other_id, disabled=True)
    assert result["project_id"] == "a-project"
    assert "project-playbook" not in {
        skill.name for skill in runtime.project_context_skills("a-project")
    }
    assert "project-playbook" in {
        skill.name for skill in runtime.project_context_skills("b-project")
    }
    runtime.projects.update("a-project", sources=[])
    assert runtime.inspect_skill(previous_id)["content"] == document.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        runtime.set_skill_package_disabled(previous_id, disabled=True)

    # A configured folder may overlap a Project source. Its Skill Policy
    # disable must not leave a Project grant for the bundled fallback.
    runtime.storage.save_settings(
        {**runtime.storage.load_settings(), "skill_directories": [str(external), str(project_root)]}
    )

    def folder_id() -> str:
        return next(
            str(row["id"])
            for row in runtime.skill_inventory()["skills"]
            if row["source_kind"] == "folder" and row["name"] == "project-playbook"
        )

    configured_id = folder_id()
    assert configured_id not in {previous_id, package_ids["project-playbook"]}
    overlap = runtime.inspect_skill(previous_id)
    assert overlap["content"] == document.read_text(encoding="utf-8")
    assert "canonical_id" not in overlap
    with pytest.raises(ValueError):
        runtime.set_skill_package_disabled(previous_id, disabled=True)

    # Policy keys follow the configured spelling even if the same root resolves.
    settings = runtime.storage.load_settings()
    runtime.storage.save_settings(
        {**settings, "skill_directories": [str(external), f" {project_root} "]}
    )
    assert folder_id() != configured_id
    with pytest.raises(ValueError):
        runtime.set_skill_package_disabled(configured_id, disabled=True)
    runtime.storage.save_settings({**settings, "skill_directories": [str(external)]})
    with pytest.raises(ValueError):
        runtime.set_skill_package_disabled(configured_id, disabled=False)
    assert runtime.inspect_skill(package_ids["project-playbook"])["content"] == overlap["content"]
    runtime.storage.save_settings(settings)
    package = SkillPackageRef("folder", shadowed, str(project_root))
    runtime.skill_policy.set_package_disabled(package, disabled=True)
    runtime.reload_skills()
    assert runtime.skills_for("b-project").get(shadowed).origin == "bundled"
    assert shadowed not in runtime.project_skill_names("b-project")
    assert shadowed not in {skill.name for skill in runtime.project_context_skills("b-project")}
    assert {skill.name for skill in runtime.project_skill_pool("b-project")} == {
        "project-playbook",
        "muted",
    }
    project = runtime.skill_inventory()["projects"][1]
    assert {row["name"]: row["active"] for row in project["skills"]} == {
        "project-playbook": True,
        "muted": False,
    }
    runtime.skill_policy.set_package_disabled(package, disabled=False)
    runtime.reload_skills()
    assert shadowed in runtime.project_skill_names("b-project")
    assert (
        runtime.skills_for("b-project").get(shadowed).path == project_root / shadowed / "SKILL.md"
    )

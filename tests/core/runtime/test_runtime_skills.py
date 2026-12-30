"""Runtime Skill resolution: scopes, source precedence, caching, and the disable policy."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.agents import APP_CHAT_PROFILES
from core.channels.config import ChannelConfig, EmailSettings
from core.channels.storage import ChannelStorage
from core.permissions import PermissionBoundary
from core.runtime.runtime import Runtime
from core.skills.policy import SkillPackageRef
from core.skills.skills import (
    SKILL_ORIGIN_AGENT,
    SKILL_ORIGIN_GLOBAL,
    SkillRegistry,
    allows_vbot_cli,
)
from core.storage.layout import DataDirectoryLayout
from core.tools import ToolContext, tool_failure
from core.tools.skill import skill_loadable
from core.utils.config import Config
from tests.core.runtime.runtime_test_support import (
    dispatch_tool,
    tool_context,
    write_agent_skill,
    write_extension_with_skill,
    write_project_skill,
    write_settings,
    write_skill,
)
from tests.core.runtime.runtime_test_support import skill_names as _names
from tests.core.runtime.runtime_test_support import skill_runtime as skill_runtime

BUNDLED_SKILLS_ROOT = Path(__file__).resolve().parents[3] / "resources" / "skills"
RELOADED_SKILL_NAME = "runtime-reloaded-skill"


def _bundled_names(runtime: Runtime) -> list[str]:
    return [skill.name for skill in runtime.skills.list_all() if skill.origin == "bundled"]


def _package_id(runtime: Runtime, name: str, description: str) -> str:
    """The inventory id of the package ``name`` with ``description``."""
    [entry_id] = [
        entry["id"]
        for entry in runtime.skill_inventory()["skills"]
        if (entry["name"], entry["description"]) == (name, description)
    ]
    return str(entry_id)


def test_identity_skills_layer_the_owners_private_home_over_the_global_pool(
    runtime: Runtime,
) -> None:
    data_dir = runtime.storage.data_dir
    assert runtime.agent_skills_dir("main") == data_dir / "agents" / "main" / "skills"
    runtime.agents.create("two", "Two")
    global_names = _names(runtime.skills_for(None))
    assert _names(runtime.skills_for(None, "two")) == global_names

    write_agent_skill(data_dir, "main", "my-private", "An agent-only playbook.")
    # A home under ``agents/<id>/`` that belongs to no stored identity Agent is
    # never layered: private Skills are always allowed for their owner, so an
    # unowned home would bypass every allowlist.
    write_agent_skill(data_dir, "ghost", "ghost-skill", "Nobody's playbook.")

    registry = runtime.skills_for(None, "main")
    assert registry.get("my-private").origin == SKILL_ORIGIN_AGENT
    # The owner's own Skill is always allowed, and only it: an empty allowlist
    # lets no bundled Skill in.
    assert registry.is_allowed("my-private", [])
    assert [skill.name for skill in registry.filter_allowed([])] == ["my-private"]
    assert "my-private" not in _names(runtime.skills)
    assert "my-private" not in _names(runtime.skills_for(None, "two"))
    assert _names(runtime.skills_for(None, "ghost")) == global_names

    profile = APP_CHAT_PROFILES["app"]
    write_agent_skill(data_dir, profile.agent_id, "unselected", "Outside the app profile.")
    assert _names(runtime.skills_for(None, profile.agent_id)) == {"vbot-docs"}


def test_project_skills_layer_between_the_agent_and_the_bundled_pool(
    runtime: Runtime, tmp_path: Path
) -> None:
    data_dir = runtime.storage.data_dir
    overridden, bundled_name = _bundled_names(runtime)[:2]
    repo = tmp_path / "repo"
    repo.mkdir()
    write_project_skill(repo, "proj-skill", "Project playbook.")
    write_project_skill(repo, "shared", "Project version.")
    write_project_skill(repo, overridden, "Project override of a bundled skill.")
    project = runtime.projects.create("p", "P", repo)
    write_agent_skill(data_dir, "main", "agent-skill", "Agent playbook.")
    write_agent_skill(data_dir, "main", "shared", "Agent version.")

    project_registry = runtime.skills_for(project.project_id)
    # The project's own Skills plus the ordinary global pool; the project wins a
    # name collision with a bundled Skill.
    assert _names(runtime.skills_for(None)) | {"proj-skill", "shared"} == _names(project_registry)
    assert project_registry.get(overridden).description == "Project override of a bundled skill."
    assert project_registry.get("shared").description == "Project version."
    assert runtime.project_skill_names(project.project_id) == frozenset(
        {"proj-skill", "shared", overridden}
    )
    assert runtime.project_skill_names(None) == frozenset()
    own = {skill.name: skill.path for skill in runtime.project_own_skills(project.project_id)}
    assert own.keys() == {"proj-skill", "shared", overridden}
    assert (
        own["proj-skill"] == (repo / ".opencode" / "skills" / "proj-skill" / "SKILL.md").resolve()
    )

    registry = runtime.skills_for(project.project_id, "main")
    assert {"agent-skill", "proj-skill"} <= _names(registry)
    # Agent Skills are scanned first, so the Agent wins a collision with the project.
    assert registry.get("shared").description == "Agent version."
    result = dispatch_tool(runtime, "project", data_dir, {"project_id": "p"}, agent_id="main")
    assert result["ok"], result["error"]
    content = result["data"]["content"]
    assert "Agent version." in content and "Project version." not in content
    assert "Agent playbook." not in content  # An unrelated private Skill stays out.
    assert registry.get("agent-skill").origin == "agent"
    assert registry.get("proj-skill").origin == "project:P"
    assert registry.get(bundled_name).origin == "bundled"

    team = replace(
        tool_context("skill", data_dir),
        project_id="p",
        skill_project_id="p",
        allowed_skills=[overridden],
    )
    assert asyncio.run(skill_loadable(runtime.skills_for, team, overridden))
    runtime.projects.update("p", skills_project_disabled=[overridden])
    assert not asyncio.run(skill_loadable(runtime.skills_for, team, overridden))
    for args in ({"name": overridden}, {"name": overridden, "file_path": "SKILL.md"}):
        assert (
            asyncio.run(runtime.tools.dispatch(team, args, ["skill"]))["error"]["code"]
            == "skill_not_found"
        )
    assert asyncio.run(runtime.tools.dispatch(team, {}, ["skill"]))["data"]["count"] == 0
    identity = replace(team, project_id=None, agent_id="main")
    assert asyncio.run(skill_loadable(runtime.skills_for, identity, overridden))
    temporary = replace(team, temporary_agent=True)
    assert asyncio.run(skill_loadable(runtime.skills_for, temporary, overridden))


def test_project_context_grants_its_active_project_skills(runtime: Runtime, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    active = write_project_skill(repo, "active-project-skill", "Active Project workflow.")
    write_project_skill(repo, "disabled-project-skill", "Disabled Project workflow.")
    write_project_skill(repo, "fallback", "Disabled Project package.")
    write_skill(runtime.global_skills_dir, "fallback", "Global package.")
    runtime.projects.create("p", "P", repo)
    project = runtime.projects.update(
        "p",
        skills_project_disabled=["disabled-project-skill", "fallback"],
    )

    # Project Context grants only active Project Skills even to an Identity Agent
    # with an empty personal allowlist (never bundled or global vBot Skills).
    registry = runtime.skills_for(project.project_id, "main")
    assert {skill.name for skill in registry.filter_allowed([])} == {"active-project-skill"}
    assert {skill.name for skill in runtime.project_context_skills(project.project_id)} == {
        "active-project-skill",
    }
    # Personal grants cannot reactivate a disabled Project package. A lower
    # priority package still requires its own grant.
    for scoped in (registry, runtime.skills_for(project.project_id)):
        assert "disabled-project-skill" not in _names(scoped)
        assert scoped.get("fallback").description == "Global package."
    for allowed in (["*"], ["disabled-project-skill", "fallback"]):
        granted = {skill.name for skill in registry.filter_allowed(allowed)}
        assert "disabled-project-skill" not in granted
        assert "fallback" in granted
    assert runtime.project_skill_names(project.project_id) == frozenset(
        {"active-project-skill", "disabled-project-skill", "fallback"}
    )

    # An external edit can leave a warm Project catalog while a fresh Identity
    # scan sees only a global replacement. It needs its own personal grant.
    (active / "SKILL.md").unlink()
    write_skill(runtime.global_skills_dir, "active-project-skill", "Replacement.")
    runtime.agents.create("second", "Second", allowed_skills=[])
    fresh = runtime.skills_for(project.project_id, "second")
    assert fresh.get("active-project-skill").origin == SKILL_ORIGIN_GLOBAL
    assert not fresh.is_allowed("active-project-skill", [])
    assert fresh.is_allowed("active-project-skill", ["*"])
    assert runtime.project_context_skills(project.project_id, "second", ["*"]) == []

    # A private home can also be a Project Source. Its name selection only
    # affects the Project layer and cannot displace a private winner.
    home = runtime.agent_skills_dir("main")
    write_skill(home, "fallback", "Private package.")
    runtime.projects.update(
        "p", sources=[{"id": "opencode.skills"}, {"id": f"folder:{home.as_posix()}"}]
    )
    assert runtime.skills_for("p", "main").get("fallback").origin == SKILL_ORIGIN_AGENT
    assert "fallback" not in _names(runtime.skills_for("p").for_project_team())

    # A claude-format project reads only ``.claude/skills/``; one format per project.
    claude_repo = tmp_path / "claude-repo"
    claude_repo.mkdir()
    write_skill(claude_repo / ".claude" / "skills", "claude-skill", "Claude playbook.")
    write_project_skill(claude_repo, "opencode-skill", "OpenCode playbook.")
    claude = runtime.projects.create(
        "c",
        "C",
        claude_repo,
        sources=[
            {"id": "claude.agents", "enabled": True},
            {"id": "claude.skills", "enabled": True},
            {"id": "opencode.skills", "enabled": False},
        ],
    )

    names = _names(runtime.skills_for(claude.project_id))
    assert "claude-skill" in names
    assert "opencode-skill" not in names
    assert runtime.project_skill_names(claude.project_id) == frozenset({"claude-skill"})
    assert [skill.name for skill in runtime.project_own_skills(claude.project_id)] == [
        "claude-skill"
    ]


def test_agent_exclusions_narrow_its_allowlist_and_own_skills_but_never_project_grants(
    runtime: Runtime, tmp_path: Path
) -> None:
    data_dir = runtime.storage.data_dir
    write_skill(runtime.global_skills_dir, "alpha", "Alpha playbook.")
    write_skill(runtime.global_skills_dir, "beta", "Beta playbook.")
    runtime.reload_skills()
    runtime.agents.create("two", "Two")
    write_agent_skill(data_dir, "two", "two-private", "Two's playbook.")
    # An own package that shadows a same-named Project Skill.
    write_agent_skill(data_dir, "two", "project-playbook", "Two's copy.")
    repo = tmp_path / "repo"
    write_project_skill(repo, "project-playbook", "Project playbook.")
    runtime.projects.create("p", "P", repo)
    runtime.agents.create("three", "Three")

    def granted(project_id: str | None, agent_id: str) -> set[str]:
        registry = runtime.skills_for(project_id, agent_id)
        return {skill.name for skill in registry.filter_allowed(["*"])}

    before = runtime.skills_for(None, "two")
    runtime.agents.update(
        "two", excluded_skills=["alpha", "two-private", "project-playbook", "unknown"]
    )

    # The update alone replaces the cached registry: "*" now means all but "alpha",
    # which stays loaded for the manager and for dependency diagnostics.
    excluding = runtime.skills_for(None, "two")
    assert excluding is not before
    assert runtime.skills_for(None, "two") is excluding
    assert excluding.get("alpha").name == "alpha"
    # Exclusions also turn off the Agent's own Skills, which stay loaded.
    assert excluding.get("two-private").name == "two-private"
    assert "beta" in granted(None, "two")
    assert {"alpha", "two-private", "project-playbook"}.isdisjoint(granted(None, "two"))
    # The active Project's grant outranks an exclusion, even for a same-named own Skill.
    assert {"beta", "project-playbook"} <= granted("p", "two")
    assert {"alpha", "two-private"}.isdisjoint(granted("p", "two"))

    # An Agent without private Skills still gets its exclusions applied.
    assert _names(runtime.skills_for(None, "three")) == _names(runtime.skills_for(None))
    runtime.agents.update("three", excluded_skills=["beta"])
    assert "beta" not in granted(None, "three")
    assert "alpha" in granted(None, "three")

    runtime.agents.update("three", excluded_skills=[])
    assert _names(runtime.skills_for(None, "three")) == _names(runtime.skills_for(None))
    runtime.agents.update("two", excluded_skills=[])
    assert {"alpha", "two-private", "project-playbook"} <= granted(None, "two")
    assert {"alpha", "two-private"} <= granted("p", "two")


def test_bundled_mailbox_skill_follows_the_enabled_channel_in_held_registries(
    runtime: Runtime, tmp_path: Path
) -> None:
    name = "himalaya"
    bundled = SkillPackageRef("bundled", name)
    assert runtime.skills.get(name).package_ref == bundled
    runtime.agents.create("two", "Two")
    repo = tmp_path / "repo"
    repo.mkdir()
    project = runtime.projects.create("p", "P", repo)
    main_registries = (
        runtime.skills_for(None, "main"),
        runtime.skills_for(project.project_id, "main"),
    )
    other_registries = (
        runtime.skills_for(None),
        runtime.skills_for(None, "two"),
        runtime.skills_for(project.project_id),
        runtime.skills_for(project.project_id, "two"),
    )
    email = EmailSettings(
        address="mail@example.invalid",
        username="mail@example.invalid",
        imap_host="example.invalid",
        smtp_host="example.invalid",
        smtp_security="ssl",
    )
    original = ChannelConfig(
        id="mail", platform="email", agent_id="main", email=email, token_env_var="MAIL_TEST_TOKEN"
    )
    enabled = replace(original, email=replace(email, mailbox_access=True))
    storage = ChannelStorage(runtime.storage.data_dir)

    def publish(config: ChannelConfig) -> None:
        storage.save(config)
        asyncio.run(runtime.channel_service.list_channels_async())

    def assert_hidden(*registries: SkillRegistry) -> None:
        for registry in registries:
            assert name not in _names(registry)
            assert not registry.is_allowed(name, ["*"])
            with pytest.raises(KeyError):
                registry.get(name)

    publish(original)
    assert_hidden(*main_registries, *other_registries)
    publish(replace(enabled, enabled=False))
    assert_hidden(*main_registries)
    publish(enabled)
    for registry in main_registries:
        assert registry.get(name).package_ref == bundled
        assert not registry.availability_for(name).optional_missing
        assert name in {skill.name for skill in registry.filter_allowed(["*"])}
        assert not registry.is_allowed(name, [])
        assert not registry.restricted_to([]).is_allowed(name, ["*"])
    result = dispatch_tool(runtime, "skill", tmp_path, {"name": name}, agent_id="main")
    assert result["data"]["status"] == "loaded"
    assert_hidden(*other_registries)
    publish(replace(enabled, agent_id="two"))
    assert_hidden(*main_registries)
    assert runtime.skills_for(None, "two").get(name).package_ref == bundled
    result = dispatch_tool(runtime, "skill", tmp_path, {"name": name}, agent_id="main")
    assert result["error"]["code"] == "skill_not_found"

    write_project_skill(repo, name, "Project mailbox playbook.")
    runtime.reload_skills()
    project_registry = runtime.skills_for(project.project_id)
    assert project_registry.get(name).package_ref != bundled
    assert project_registry.is_allowed(name, ["*"])

    # A managed mailbox config never needs an operator-set variable, even
    # when an unrelated global package shadows the bundled Skill by name.
    for shadowed in (False, True):
        if shadowed:
            write_skill(runtime.global_skills_dir, name, "Global mailbox playbook.")
        [entry] = [
            row
            for row in runtime.skill_inventory()["skills"]
            if row["package"] == bundled.to_dict()
        ]
        assert entry["optional_missing"] == []


@pytest.mark.parametrize("discovery", ["context", "inventory"])
def test_scoped_skill_registries_stay_cached_until_their_sources_are_invalidated(
    runtime: Runtime, tmp_path: Path, discovery: str
) -> None:
    data_dir = runtime.storage.data_dir
    runtime.agents.create("two", "Two")
    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    write_project_skill(repo_a, "skill-a", "From repo A.")
    write_project_skill(repo_b, "skill-b", "From repo B.")
    write_agent_skill(data_dir, "main", "main-skill", "Main.")
    write_agent_skill(data_dir, "two", "two-skill", "Two.")
    project = runtime.projects.create("p", "P", repo_a)
    project_id = project.project_id

    project_skills = runtime.skills_for(project_id)
    main_skills = runtime.skills_for(None, "main")
    two_skills = runtime.skills_for(None, "two")
    main_project_skills = runtime.skills_for(project_id, "main")
    assert runtime.skills_for(project_id) is project_skills
    assert runtime.skills_for(None, "main") is main_skills
    assert runtime.skills_for(project_id, "main") is main_project_skills

    # An owner invalidation rebuilds that Agent in every Project Context only.
    runtime.invalidate_agent_skills("main")
    assert runtime.skills_for(None, "main") is not main_skills
    assert runtime.skills_for(project_id, "main") is not main_project_skills
    assert runtime.skills_for(None, "two") is two_skills
    assert runtime.skills_for(project_id) is project_skills
    main_skills = runtime.skills_for(None, "main")
    main_project_skills = runtime.skills_for(project_id, "main")

    # A changed Project record invalidates its embedded registries even when
    # the writer is not an RPC with an explicit invalidation callback.
    runtime.projects.update(project_id, cwd=str(repo_b))
    assert runtime.project_skill_names(project_id) == frozenset({"skill-b"})
    assert runtime.skills_for(project_id) is not project_skills
    assert runtime.skills_for(project_id, "main") is not main_project_skills
    assert runtime.skills_for(None, "main") is main_skills
    project_skills = runtime.skills_for(project_id)

    # Both readers discover new Sources and persist them. Live activation must
    # agree with their catalog rather than keep a formerly complete cache.
    main_project_skills = runtime.skills_for(project_id, "main")
    write_skill(repo_b / ".claude" / "skills", "discovered", "New Source.")
    if discovery == "context":
        assert "discovered" in {skill.name for skill in runtime.project_context_skills(project_id)}
    else:
        [row] = runtime.skill_inventory()["projects"]
        assert "discovered" in {skill["name"] for skill in row["skills"]}
    current = runtime.skills_for(project_id, "main")
    assert current is not main_project_skills
    assert "discovered" in current.always_allowed
    assert "discovered" in runtime.project_skill_names(project_id)
    sources = [source.to_dict() for source in runtime.projects.get(project_id).sources]
    for source in sources:
        if source["id"] == "claude.skills":
            source["enabled"] = False
    runtime.projects.update(project_id, sources=sources)
    assert "discovered" not in _names(runtime.skills_for(project_id, "main"))
    assert runtime.skills_for(None, "main") is main_skills
    project_skills = runtime.skills_for(project_id)

    # Opening the Project rescans its Skills: an unchanged rescan keeps the
    # registries, a changed one replaces them and those embedding them.
    main_project_skills = runtime.skills_for(project_id, "main")
    runtime.refresh_project_skills(runtime.projects.refresh_sources(project_id))
    assert runtime.skills_for(project_id) is project_skills
    assert runtime.skills_for(project_id, "main") is main_project_skills
    write_project_skill(repo_b, "opened", "Added before the open.")
    runtime.refresh_project_skills(runtime.projects.refresh_sources(project_id))
    assert runtime.project_skill_names(project_id) == frozenset({"skill-b", "opened"})
    assert "opened" in _names(runtime.skills_for(project_id, "main"))
    assert runtime.skills_for(None, "main") is main_skills
    project_skills = runtime.skills_for(project_id)

    # A global reload makes every scoped registry stale.
    runtime.reload_skills()
    assert runtime.skills_for(project_id) is not project_skills
    assert runtime.skills_for(None, "main") is not main_skills
    assert runtime.skills_for(None, "two") is not two_skills

    # An explicit refresh rescans project and global sources.
    cached = runtime.skills_for(project_id)
    write_project_skill(repo_b, "beta", "Beta.")
    write_skill(runtime.global_skills_dir, "global-new", "New global Skill.")
    refreshed = runtime.refresh_skills_for(project_id)
    assert refreshed is not cached
    assert {"skill-b", "beta", "global-new"} <= _names(refreshed)


def test_global_skill_sources_follow_the_documented_precedence(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Global precedence: <data_dir>/skills > skill_directories > Extension Skills,
    # and every global source outranks a same-named bundled Skill.
    data_dir = config.data_dir
    extra = tmp_path / "external"
    write_skill(extra, "weather", "From skill_directories.")
    write_skill(extra, "shared", "From skill_directories.")
    direct_package = write_skill(tmp_path, "weather", "From a configured package root.")
    extension_skills = write_extension_with_skill(data_dir, "ext-a", "pdf", "From the extension.")
    extension_skills = extension_skills / "skills"
    write_skill(extension_skills, "shared", "Ext.")
    write_skill(extension_skills, "mine", "From the extension.")
    write_skill(extension_skills, "ext-skill", "From an extension.")
    write_skill(data_dir / "skills", "coding-agents", "My own global skill.")
    write_skill(data_dir / "skills", "mine", "My own global skill.")
    # A disabled Extension is never imported, so its bundled Skill stays out.
    write_extension_with_skill(data_dir, "ext-off", "off-skill", "From a disabled extension.")
    configured_folder = f"  {extra}  "
    original_expand = Path.expanduser

    def expand(path: Path) -> Path:
        if path == Path("~/offline"):
            raise RuntimeError("Home unavailable")
        return original_expand(path)

    monkeypatch.setattr(Path, "expanduser", expand)
    write_settings(
        data_dir,
        {
            "skill_directories": ["  ~/offline  ", str(direct_package), configured_folder],
            "extensions": {"disabled": ["ext-off"]},
        },
    )
    runtime = Runtime(config)
    runtime.start()
    try:
        for name, description in (
            ("weather", "From a configured package root."),
            ("pdf", "From the extension."),
            ("ext-skill", "From an extension."),
            ("coding-agents", "My own global skill."),
            ("mine", "My own global skill."),
            ("shared", "From skill_directories."),
        ):
            skill = runtime.skills.get(name)
            assert (skill.description, skill.origin) == (description, SKILL_ORIGIN_GLOBAL)
        with pytest.raises(KeyError):
            runtime.skills.get("off-skill")
        rejected = {
            (diagnostic.name, diagnostic.path)
            for diagnostic in runtime.skills.diagnostics()
            if not diagnostic.loadable
            and any("Duplicate skill name" in warning for warning in diagnostic.warnings)
        }
        assert {
            ("weather", (BUNDLED_SKILLS_ROOT / "weather" / "SKILL.md").resolve()),
            ("pdf", (BUNDLED_SKILLS_ROOT / "pdf" / "SKILL.md").resolve()),
            ("coding-agents", (BUNDLED_SKILLS_ROOT / "coding-agents" / "SKILL.md").resolve()),
            ("shared", (extension_skills / "shared" / "SKILL.md").resolve()),
            ("mine", (extension_skills / "mine" / "SKILL.md").resolve()),
        } <= rejected
        # The manager inventory names each package's kind of source, so the
        # WebUI can say why a global package is not editable.
        inventory = runtime.skill_inventory()["skills"]
        kinds = {(entry["name"], entry["description"]): entry["source_kind"] for entry in inventory}
        assert kinds[("mine", "My own global skill.")] == "home"
        assert kinds[("weather", "From skill_directories.")] == "folder"
        assert kinds[("ext-skill", "From an extension.")] == "extension"
        assert {entry["source_kind"] for entry in inventory if entry["origin"] == "bundled"} == {
            "bundled"
        }

        # A package turned off gives its name to the next source that has one.
        for name, description in (
            ("weather", "From a configured package root."),
            ("shared", "From skill_directories."),
            ("pdf", "From the extension."),
        ):
            runtime.set_skill_package_disabled(
                _package_id(runtime, name, description), disabled=True
            )
        runtime.reload_skills()
        assert runtime.skills.get("weather").description == "From skill_directories."
        assert (
            SkillPackageRef("folder", "shared", configured_folder)
            in runtime.skill_policy.load().disabled_packages
        )
        assert runtime.skills.get("shared").description == "Ext."
        assert runtime.skills.get("pdf").origin == "bundled"

        # Live-disabling the Extension refreshes the registry without a restart.
        asyncio.run(runtime.apply_extension_disabled_change({"ext-a"}))
        with pytest.raises(KeyError):
            runtime.skills.get("ext-skill")
        assert runtime.skills.get("pdf").origin == "bundled"
    finally:
        runtime.stop()


def test_skill_reload_updates_the_prompt_catalog_but_keeps_the_tool_set(
    runtime: Runtime, tmp_path: Path
) -> None:
    agent = runtime.agents.update(
        "main",
        tool_access={"mode": "selected", "allowed": ["skill", "skill_manage"]},
        allowed_skills=[RELOADED_SKILL_NAME],
    )
    skill_root = tmp_path / "team-skills"
    write_skill(skill_root, RELOADED_SKILL_NAME, "Fresh skill loaded after settings update.")
    prompt_before = runtime.system_prompts.build_system_prompt(agent)
    tools_before = runtime.system_prompts.provider_tool_definitions(agent)

    runtime.storage.update_settings_sections({"skills": {"directories": [str(skill_root)]}})
    runtime.reload_skills()

    prompt_after = runtime.system_prompts.build_system_prompt(agent)
    assert f"- {RELOADED_SKILL_NAME}:" not in prompt_before
    assert f"- {RELOADED_SKILL_NAME}:" in prompt_after
    assert "Fresh skill loaded after settings update." in prompt_after
    # A reload changes which Skills the live registry exposes, never the Tools.
    expected_tools = ["memory", "skill", "skill_manage"]
    assert [definition["name"] for definition in tools_before] == expected_tools
    assert [
        definition["name"] for definition in runtime.system_prompts.provider_tool_definitions(agent)
    ] == expected_tools


def test_agent_authored_skill_changes_reach_subscribers(runtime: Runtime, tmp_path: Path) -> None:
    changes: list[set[str]] = []
    unsubscribe = runtime.add_skill_changed_callback(
        lambda: changes.append(_names(runtime.skills_for(None, "main")))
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
        data_root=runtime.storage.data_dir,
        cwd=tmp_path,
        permissions=PermissionBoundary.UNRESTRICTED,
    )

    def manage(arguments: dict[str, object]) -> dict[str, object]:
        return asyncio.run(runtime.tools.dispatch(context, arguments, ["skill_manage"]))

    content = "---\nname: authored\ndescription: An authored playbook.\n---\n\n# Authored\n"
    assert manage({"action": "create", "name": "authored", "content": content})["ok"] is True
    # Subscribers learn of the change once, after the Agent's Skills were refreshed.
    assert len(changes) == 1
    assert "authored" in changes[0]

    unsubscribe()
    assert manage({"action": "delete", "name": "authored"})["ok"] is True
    assert len(changes) == 1


def test_skill_tools_in_a_session_of_a_missing_project_refuse_or_miss(
    runtime: Runtime, tmp_path: Path
) -> None:
    def dispatch(tool_name: str, arguments: dict[str, object]) -> dict[str, Any]:
        context = ToolContext(
            agent_id="main",
            session_id="session-one",
            run_id="run-one",
            tool_call_id="call-one",
            tool_name=tool_name,
            tool_call_index=0,
            workspace=tmp_path,
            vbot_root=tmp_path,
            data_root=runtime.storage.data_dir,
            skill_project_id="gone",
            permissions=PermissionBoundary.UNRESTRICTED,
        )
        return asyncio.run(runtime.tools.dispatch(context, arguments, [tool_name]))

    # The Session's Skills come from the missing Project, so no Skill resolves.
    assert dispatch("skill", {"name": "pdf"}) == tool_failure(
        "project_not_found",
        'skill was not run: the Project "gone" that this Session\'s Skills come from does '
        "not exist. Tell the user that this Project is missing.",
        retryable=False,
    )
    # skill_manage writes only the Agent's own Skills; a name that only the missing
    # Project could provide is plainly unknown.
    result = dispatch("skill_manage", {"action": "delete", "name": "proj-only"})
    assert result["error"]["code"] == "skill_not_found"


def test_a_package_turned_off_leaves_every_scope_but_spares_same_named_packages(
    runtime: Runtime, tmp_path: Path
) -> None:
    bundled = _bundled_names(runtime)[0]
    bundled_id = _package_id(runtime, bundled, runtime.skills.get(bundled).description)
    repo = tmp_path / "repo"
    repo.mkdir()
    write_project_skill(repo, "deploy", "A project playbook.")
    project = runtime.projects.create("p", "P", repo)
    write_agent_skill(runtime.storage.data_dir, "main", "deploy", "Owner's own playbook.")
    write_skill(runtime.storage.data_dir / "skills", "deploy", "The global playbook.")
    runtime.reload_skills()

    for name, entry_id in (
        (bundled, bundled_id),
        ("deploy", _package_id(runtime, "deploy", "The global playbook.")),
    ):
        result = runtime.set_skill_package_disabled(entry_id, disabled=True)
        assert result == {"name": name, "disabled": True, "project_id": None}
    runtime.reload_skills()

    assert {bundled, "deploy"}.isdisjoint(_names(runtime.skills))
    assert runtime.skills.availability_for(bundled, ["*"]).state == "invalid"
    assert sorted(skill.name for skill in runtime.skills.excluded_skills()) == sorted(
        [bundled, "deploy"]
    )
    # Same-named packages of other sources stay: the Project's and the private one.
    assert runtime.skills_for(project.project_id).get("deploy").description == (
        "A project playbook."
    )
    assert runtime.skills_for(None, "main").get("deploy").description == "Owner's own playbook."

    # A private package turned off leaves its owner's always-allowed set.
    runtime.set_skill_package_disabled(
        _package_id(runtime, "deploy", "Owner's own playbook."), disabled=True
    )
    runtime.reload_skills()
    owner_skills = runtime.skills_for(None, "main")
    assert "deploy" not in {skill.name for skill in owner_skills.filter_allowed([])}

    # Re-enable only the global replacement: the disabled private name must not
    # grant it the owner's automatic private access.
    global_deploy = _package_id(runtime, "deploy", "The global playbook.")
    runtime.set_skill_package_disabled(global_deploy, disabled=False)
    runtime.reload_skills()
    owner_skills = runtime.skills_for(None, "main")
    assert owner_skills.get("deploy").description == "The global playbook."
    assert not owner_skills.is_allowed("deploy", [])
    assert "deploy" not in {skill.name for skill in owner_skills.filter_allowed([])}
    assert owner_skills.is_allowed("deploy", ["deploy"])
    runtime.set_skill_package_disabled(global_deploy, disabled=True)
    runtime.reload_skills()

    # A Project's own Skill is turned off in its Project.
    project_deploy = _package_id(runtime, "deploy", "A project playbook.")
    result = runtime.set_skill_package_disabled(project_deploy, disabled=True)
    assert result == {"name": "deploy", "disabled": True, "project_id": project.project_id}
    stored = runtime.projects.get(project.project_id)
    assert stored.skills_project_disabled == []
    assert stored.disabled_skill_packages == {("opencode.skills", "deploy")}
    assert "deploy" not in {skill.name for skill in runtime.project_context_skills("p")}
    states = {
        entry["description"]: entry["disabled"]
        for entry in runtime.skill_inventory()["skills"]
        if entry["name"] == "deploy"
    }
    assert states == {
        "A project playbook.": True,
        "Owner's own playbook.": True,
        "The global playbook.": True,
    }

    runtime.set_skill_package_disabled(bundled_id, disabled=False)
    runtime.reload_skills()
    assert bundled in _names(runtime.skills)
    with pytest.raises(ValueError):
        runtime.set_skill_package_disabled("no-such-package", disabled=True)


def test_project_package_switch_follows_the_source_and_directory(
    runtime: Runtime, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    shared = repo / ".agents/skills"
    write_skill(shared, "review", "First").rename(shared / "a")
    write_skill(shared, "review", "Second").rename(shared / "b")
    write_skill(repo / ".claude/skills", "review", "Third")
    runtime.projects.create(
        "p", "P", repo, sources=[{"id": "shared.skills"}, {"id": "claude.skills"}]
    )
    runtime.agents.update("main", root_project_id="p", allowed_skills=[])
    inventory = runtime.skill_inventory()
    packages = {
        row["description"]: row["id"] for row in inventory["skills"] if row["project_id"] == "p"
    }
    assert inventory["projects"][0]["skills"] == [
        {
            "name": "review",
            "package_id": packages["First"],
            "next_package_id": packages["Second"],
            "active": True,
        }
    ]
    assert runtime.skills_for("p", "main").get("review").description == "First"
    runtime.set_skill_package_disabled(packages["Second"], disabled=True)
    inventory = runtime.skill_inventory()
    assert inventory["projects"][0]["skills"][0]["next_package_id"] == packages["Third"]
    runtime.set_skill_package_disabled(packages["First"], disabled=True)
    assert runtime.skills_for("p").for_project_team().get("review").description == "Third"
    assert runtime.skills_for("p", "main").get("review").description == "Third"
    assert [skill.description for skill in runtime.project_context_skills("p")] == ["Third"]
    inventory = runtime.skill_inventory()
    assert inventory["projects"][0]["skills"] == [
        {"name": "review", "package_id": packages["Third"], "active": True}
    ]
    [agent] = inventory["agents"]
    assert (
        next(row["package_id"] for row in agent["skills"] if row["name"] == "review")
        == packages["Third"]
    )

    # A Source can disappear and return at the new location. A declaration
    # change in its old directory must not turn that package back on.
    moved = tmp_path / "moved"
    write_skill(moved / ".agents/skills", "renamed", "Renamed").rename(moved / ".agents/skills/a")
    write_skill(moved / ".agents/skills", "review", "New")
    runtime.projects.set_override("p", "member", "model", "openai/gpt-5")
    runtime.projects.update("p", cwd=moved, sources=[])
    assert runtime.project_skill_names("p") == {"review"}
    assert runtime.skills_for("p", "main").get("review").description == "New"
    assert runtime.projects.get("p").to_dict()["disabled_skill_packages"] == [
        ["shared.skills", "a"],
        ["shared.skills", "b"],
    ]
    with pytest.raises(ValueError):
        runtime.set_skill_package_disabled(packages["First"], disabled=False)
    runtime.set_skill_package_disabled(_package_id(runtime, "renamed", "Renamed"), disabled=False)
    assert runtime.project_skill_names("p") == {"review", "renamed"}

    # One folder Source points directly at a package another Source scans as a child.
    runtime.projects.update(
        "p", sources=[{"id": "folder:.agents/skills/review"}, {"id": "shared.skills"}]
    )
    direct, child = [
        row
        for row in runtime.skill_inventory()["skills"]
        if row["project_id"] == "p" and row["name"] == "review"
    ]
    assert direct["source_label"] == child["source_label"] + "/."
    runtime.set_skill_package_disabled(direct["id"], disabled=True)
    assert runtime.project_skill_names("p") == {"review", "renamed"}
    runtime.set_skill_package_disabled(child["id"], disabled=True)
    assert runtime.project_skill_names("p") == {"renamed"}
    # A newly discovered Source can supply a name that every older package released.
    write_project_skill(moved, "review", "Discovered")
    assert {skill.description for skill in runtime.project_context_skills("p")} == {
        "Discovered",
        "Renamed",
    }


def test_malformed_skill_policy_does_not_break_startup(config: Config) -> None:
    policy_file = config.data_dir / "skills" / "policy.json"
    policy_file.parent.mkdir(parents=True)
    policy_file.write_text("{not valid json", encoding="utf-8")
    runtime = Runtime(config)

    runtime.start()
    try:
        # Startup survived, every Skill stays visible, and the diagnostics surface.
        assert runtime.skills.list_all()
        assert any(
            "Cannot read skill policy" in message
            for message in runtime.skill_policy.validation_diagnostics()
        )
    finally:
        runtime.stop()


def test_extension_documentation_keeps_bundled_identity_policy_and_scoped_access(
    config: Config, tmp_path: Path
) -> None:
    resources = tmp_path / "resources"
    source = write_skill(resources / "skills", "vbot-docs", "Bundled documentation fixture.")
    reference = "references/session-search.md"
    (source / reference).parent.mkdir()
    (source / reference).write_text("Session inspection fixture", encoding="utf-8")
    other = write_skill(resources / "skills", "other", "Other bundled fixture.")
    extension = config.data_dir / "extensions" / "manual-fixture"
    extension.joinpath("docs").mkdir(parents=True)
    extension.joinpath("__init__.py").write_text("raise AssertionError('disabled import')\n")
    extension.joinpath("extension.json").write_text(
        json.dumps(
            {
                "description": "Documentation fixture.",
                "documentation": [
                    {"path": "docs/use.md", "title": "Use", "description": "Use the CLI."}
                ],
            }
        ),
        encoding="utf-8",
    )
    extension.joinpath("docs/use.md").write_text("# Test-owned usage sentinel\n", encoding="utf-8")
    write_settings(config.data_dir, {"extensions": {"disabled": ["manual-fixture"]}})
    runtime = Runtime(
        Config(data_dir=config.data_dir, overrides={"RESOURCES_PATH": str(resources)})
    )
    runtime.start()
    try:
        docs = runtime.skills.get("vbot-docs")
        assert docs.origin == "bundled"
        assert docs.package_ref == SkillPackageRef("bundled", "vbot-docs")
        assert allows_vbot_cli(runtime.skills, ["vbot-docs"])

        def search_hint() -> str:
            result = dispatch_tool(
                runtime,
                "session_search",
                config.data_dir,
                {"query": "topic", "session_id": "s"},
                agent_id="main",
            )
            message = result["error"]["message"]
            assert isinstance(message, str)
            return message

        assert reference in search_hint()
        assert allows_vbot_cli(runtime.skills, ["*"])
        assert not allows_vbot_cli(runtime.skills, [])
        assert not allows_vbot_cli(runtime.skills.restricted_to([]), ["*"])
        assert docs.path.is_relative_to(DataDirectoryLayout(config.data_dir).skill_documentation)
        assert docs.path != source / "SKILL.md"
        assert docs.path.read_bytes() == source.joinpath("SKILL.md").read_bytes()
        assert runtime.skills.get("other").path == other / "SKILL.md"
        assert runtime.skills.get("other").origin == "bundled"
        guide = "references/extensions/manual-fixture/docs/use.md"
        assert docs.path.parent.joinpath(guide).read_text(encoding="utf-8") == (
            "# Test-owned usage sentinel\n"
        )
        assert "manual-fixture" in docs.path.parent.joinpath(
            "references/extension-index.md"
        ).read_text(encoding="utf-8")
        assert not source.joinpath("references/extension-index.md").exists()

        repo = tmp_path / "repo"
        repo.mkdir()
        runtime.projects.create("p", "P", repo)
        write_agent_skill(config.data_dir, "main", "private", "Private scope fixture.")
        for project_id, agent_id in [("p", None), (None, "main"), ("p", "main")]:
            assert runtime.skills_for(project_id, agent_id).get("vbot-docs").path == docs.path

        inventory = runtime.skill_inventory()
        [entry] = [item for item in inventory["skills"] if item["name"] == "vbot-docs"]
        assert entry["source_kind"] == "bundled"
        assert entry["editable_scope"] is None
        assert entry["package"] == {"source": "bundled", "name": "vbot-docs", "location": None}
        for scope in inventory["agents"]:
            [access] = [item for item in scope["skills"] if item["name"] == "vbot-docs"]
            assert access["package_id"] == entry["id"]
        for project_scope in inventory["projects"]:
            assert not [item for item in project_scope["skills"] if item["name"] == "vbot-docs"]

        runtime.set_skill_package_disabled(entry["id"], disabled=True)
        runtime.reload_skills()
        assert not allows_vbot_cli(runtime.skills, ["*"])
        for project_id, agent_id in [(None, None), ("p", None), (None, "main"), ("p", "main")]:
            with pytest.raises(KeyError):
                runtime.skills_for(project_id, agent_id).get("vbot-docs")
        [disabled] = [
            item for item in runtime.skill_inventory()["skills"] if item["name"] == "vbot-docs"
        ]
        assert disabled["disabled"] is True
        override = write_skill(runtime.global_skills_dir, "vbot-docs", "User documentation.")
        profile = APP_CHAT_PROFILES["app"]
        write_agent_skill(config.data_dir, profile.agent_id, "vbot-docs", "Private documentation.")
        runtime.reload_skills()
        assert runtime.skills.get("vbot-docs").path == override / "SKILL.md"
        assert not runtime.skills_for(None, profile.agent_id).list_all()
        runtime.set_skill_package_disabled(disabled["id"], disabled=False)
        runtime.reload_skills()
        assert runtime.skills.get("vbot-docs").path == override / "SKILL.md"
        assert not allows_vbot_cli(runtime.skills, ["vbot-docs"])
        assert reference not in search_hint()
        app_registry = runtime.skills_for(None, profile.agent_id)
        assert runtime.skills_for("p", profile.agent_id) is app_registry
        assert app_registry.get("vbot-docs") == docs
        bundled_id = _package_id(runtime, "vbot-docs", "Bundled documentation fixture.")
        extension.joinpath("docs/use.md").write_text("# Updated usage sentinel\n", encoding="utf-8")
        asyncio.run(runtime.reload_skills_async(only_if_changed=True))
        assert runtime.skills.get("vbot-docs").path == override / "SKILL.md"
        # The active catalog remains the user override, but inventory and future
        # scoped scans must still use the newly prepared bundled generation.
        assert _package_id(runtime, "vbot-docs", "Bundled documentation fixture.") != bundled_id
        context = ToolContext(
            agent_id=profile.agent_id,
            session_id="app-session",
            run_id="app-run",
            tool_call_id="guide",
            tool_name="skill",
            tool_call_index=0,
            workspace=repo,
            vbot_root=resources,
            data_root=config.data_dir,
            skill_project_id="p",
            allowed_skills=list(profile.skills),
            permissions=PermissionBoundary.UNRESTRICTED,
        )
        result = asyncio.run(
            runtime.tools.dispatch(context, {"name": "vbot-docs", "file_path": guide}, ["skill"])
        )
        assert result["ok"] and "Updated usage sentinel" in result["data"]["content"]
        runtime.set_skill_package_disabled(
            _package_id(runtime, "vbot-docs", "User documentation."), disabled=True
        )
        runtime.reload_skills()
        current_docs = runtime.skills.get("vbot-docs").path.parent
        assert current_docs != docs.path.parent
        assert (
            current_docs.joinpath(guide).read_text(encoding="utf-8") == "# Updated usage sentinel\n"
        )
    finally:
        runtime.stop()


@pytest.mark.asyncio
async def test_ssh_project_inventory_survives_restart_without_dialling_or_exposing_skill_bodies(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext

    from core.computers.ssh import SshDirectory
    from core.utils.ssh_authority import ssh_work_scope
    from tests.core.projects.ssh_repository_support import Files

    directory = SshDirectory("work", "/repo")
    files = Files()
    files.files[".agents/skills/ship/SKILL.md"] = (
        b"---\nname: ship\ndescription: Deploy a build.\n---\nPrivate body marker."
    )
    files.files[".claude/skills/ship/SKILL.md"] = (
        b"---\nname: ship\ndescription: Alternate.\n---\nAlternate body."
    )
    monkeypatch.setattr(SshDirectory, "sftp", lambda *_: nullcontext(files))
    first = Runtime(config, safe_startup_mode="test")
    first.start()
    try:
        registered = first.projects.create(
            "p",
            "Build",
            "/repo",
            ssh_directory=directory,
            sources=[{"id": "shared.skills"}, {"id": "claude.skills"}],
        )
        first.refresh_project_skills(registered)
        live = next(row for row in first.skill_inventory()["skills"] if row["project_id"] == "p")
        first.set_skill_package_disabled(live["id"], disabled=True)
    finally:
        await first.aclose()
    second = Runtime(config, safe_startup_mode="test")
    second.start()
    try:
        with monkeypatch.context() as offline:
            offline.setattr(
                SshDirectory, "sftp", lambda *_: pytest.fail("unexpected SSH connection")
            )
            cold = next(
                row for row in second.skill_inventory()["skills"] if row["project_id"] == "p"
            )
            assert (
                live["package"]
                == cold["package"]
                == {
                    "source": "folder",
                    "location": "ssh://work/repo/.agents/skills",
                    "name": "ship",
                }
            )
            assert (cold["id"], cold["name"], cold["description"], cold["status"]) == (
                live["id"],
                "ship",
                "Deploy a build.",
                "last_scanned",
            )
            assert cold["disabled"] and cold["source_label"] == ".agents/skills/ship"
            inventory = second.skill_inventory()
            alternate = next(
                row for row in inventory["skills"] if row["source_label"] == ".claude/skills/ship"
            )
            assert inventory["projects"][0]["skills"] == [
                {"name": "ship", "package_id": alternate["id"], "active": True}
            ]
            assert (
                b"Private body marker"
                not in (
                    DataDirectoryLayout(second.projects.data_dir).artifacts
                    / "ssh-skill-catalogs/p.json"
                ).read_bytes()
            )
            with ssh_work_scope(False):
                assert all(row["project_id"] != "p" for row in second.skill_inventory()["skills"])
        # A shared replacement genuinely depends on the Project layer, which
        # may shadow a receiver's shared successor. It must verify that layer
        # live even though only a last-seen manager catalog survived restart.
        second.agents.create("receiver")
        write_agent_skill(second.projects.data_dir, "main", "draft", "Draft.")
        write_agent_skill(second.projects.data_dir, "main", "final", "Successor.")
        second.skill_policy.set_shared("main", "draft", shared=True, receivers=["receiver"])
        assert "Private body marker" in second.inspect_skill(cold["id"])["content"]
        files.reads.clear()
        deleted = False

        def delete(_refs: object) -> bool:
            nonlocal deleted
            deleted = True
            return True

        with ssh_work_scope(directory):
            await second.follow_skill_merge("main", "draft", "final", delete)
        assert deleted
        assert "/repo/.agents/skills/ship/SKILL.md" in files.reads
    finally:
        await second.aclose()


def test_ssh_skill_availability_follows_each_package_host_and_manager_uses_its_last_scan(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterable
    from contextlib import nullcontext

    from core.computers.ssh import SshDirectory
    from core.skills import runtime as skill_runtime
    from core.skills._ssh_requirements import SshRequirements
    from core.skills.requirements import RequirementCheck, SkillRequirements
    from tests.core.projects.ssh_repository_support import Files

    def document(name: str, requirements: str) -> bytes:
        return (
            f"---\nname: {name}\ndescription: Check {name}\nmetadata:\n"
            f"  vbot:\n    requirements: {requirements}\n---\nInstructions"
        ).encode()

    local_root = runtime.global_skills_dir / "local-dep"
    local_root.mkdir(parents=True, exist_ok=True)
    (local_root / "SKILL.md").write_bytes(document("local-dep", "{env: PATH}"))
    runtime.reload_skills()
    remote_files = Files()
    prefix = ".agents/skills/"
    remote_files.files[prefix + "remote/SKILL.md"] = document(
        "remote", "{all: [{binary: remote-only}, {skill: local-dep}], optional: [{env: PATH}]}"
    )
    remote_files.files[prefix + "denied/SKILL.md"] = document("denied", "{env: PATH}")
    target = SshDirectory("work", "/repo")
    monkeypatch.setattr(SshDirectory, "sftp", lambda *_: nullcontext(remote_files))
    now = 100.0
    monkeypatch.setattr(skill_runtime, "monotonic", lambda: now)
    verified = SshRequirements(
        frozenset({RequirementCheck("binary", "remote-only")}),
        frozenset({RequirementCheck("env", "PATH")}),
    )
    calls = []

    response: SshRequirements | None = verified

    def probe(
        directory: SshDirectory, requirements: Iterable[SkillRequirements]
    ) -> SshRequirements | None:
        assert directory == target
        assert list(requirements)
        calls.append(directory)
        return response

    monkeypatch.setattr(skill_runtime, "probe_requirements", probe)
    project = runtime.projects.create("p", "Remote", "/repo", ssh_directory=target)
    runtime.refresh_project_skills(project)
    for agent in (None, "main"):
        registry = runtime.skills_for("p", agent)
        available = registry.availability_for("remote", ["*"])
        assert available.state == "available"
        assert available.optional_missing == (
            "missing environment variable 'PATH' on the SSH host",
        )
        assert registry.availability_for("denied", ["*"]).state == "unavailable"
    manager = {
        entry["name"]: entry
        for entry in runtime.skill_inventory()["skills"]
        if entry["project_id"] == "p"
    }
    assert manager["remote"]["status"] == "available"
    assert manager["denied"]["status"] == "unavailable"
    assert calls == [target]
    response = None
    runtime.refresh_project_skills(runtime.projects.get("p"))
    missing = runtime.skills_for("p", "main").availability_for("denied", ["*"])
    assert missing.missing == ("could not verify environment variable 'PATH' on the SSH host",)
    assert (
        runtime.skills_for(None, "main").availability_for("local-dep", ["*"]).state == "available"
    )
    assert calls == [target, target]

    response = verified
    now += 60
    # Passive inventory must not dial the host when a retry becomes due.
    runtime.skill_inventory()
    assert calls == [target, target]
    remote_files.reads.clear()
    assert runtime.skills_for("p").availability_for("remote", ["*"]).state == "available"
    assert not remote_files.reads  # The Project snapshot did not need refreshing.
    assert runtime.skills_for("p", "main").availability_for("remote", ["*"]).state == "available"
    assert calls == [target, target, target]


def test_ssh_agent_resolve_shares_fresh_snapshot_with_skill_discovery(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext

    from core.computers.ssh import SshDirectory
    from core.projects import ConfigAgent
    from tests.core.projects.ssh_repository_support import Files

    target = SshDirectory("work", "/repo")
    files = Files()
    profile = ".claude/agents/builder.md"
    settings = ".claude/settings.json"
    files.files[profile] = b"---\nname: builder\ndescription: Builds\n---\nFirst instructions."
    files.files[settings] = b'{"permissions":{"deny":["Bash"]}}'
    opened: list[SshDirectory] = []

    def sftp(directory: SshDirectory):
        opened.append(directory)
        return nullcontext(files)

    monkeypatch.setattr(SshDirectory, "sftp", sftp)
    runtime.projects.create("p", "Remote", "/repo", ssh_directory=target)
    opened.clear()
    agent = runtime.agent_resolver.resolve_agent("p", "builder", require_model=False)
    assert isinstance(agent, ConfigAgent)
    assert agent.body == "First instructions."
    assert "bash" in agent.tool_access.denied
    assert opened == [target]

    # A later resolution reads both same-size edits and newly discovered Skills.
    files.files[profile] = files.files[profile].replace(b"First", b"Other")
    files.files[settings] = files.files[settings].replace(b"Bash", b"Read")
    files.files[".agents/skills/ship/SKILL.md"] = (
        b"---\nname: ship\ndescription: Ships\n---\nSkill instructions."
    )
    agent = runtime.agent_resolver.resolve_agent("p", "builder", require_model=False)
    assert isinstance(agent, ConfigAgent)
    assert agent.body == "Other instructions."
    assert "read" in agent.tool_access.denied and "bash" not in agent.tool_access.denied
    assert "ship" in (agent.allowed_skills or [])
    assert opened == [target, target]

    runtime.invalidate_project_skills("p")
    assert runtime.skills_for("p", "main").get("ship").name == "ship"
    assert opened == [target, target, target]


@pytest.mark.asyncio
@pytest.mark.parametrize("anchor_change", ["none", "rename", "redirect", "to_local", "to_ssh"])
async def test_ssh_run_shares_its_prompt_snapshot_with_skill_discovery(
    runtime: Runtime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, anchor_change: str
) -> None:
    from contextlib import nullcontext

    from core.computers.ssh import SshDirectory
    from core.projects.projects import SshProjectAccessError
    from core.utils.ssh_authority import admitted_ssh_scope, ssh_work_authority
    from tests.core.chat.chat_loop_support import (
        StubAdapter,
        StubAgent,
        StubRuntime,
        build_chat_loop,
    )
    from tests.core.projects.ssh_repository_support import Files

    target = SshDirectory("work", "/repo")
    files = Files()
    skill_file = ".agents/skills/ship/SKILL.md"
    files.files[skill_file] = b"---\nname: ship\ndescription: Ships\n---\nProject Skill."

    def sftp(directory: SshDirectory):
        assert directory == target and ssh_work_authority() is not False
        return nullcontext(files)

    monkeypatch.setattr(SshDirectory, "sftp", sftp)
    local = tmp_path / "local"
    write_project_skill(local, "local-only", "Local Skill.")
    if anchor_change == "to_ssh":
        runtime.projects.create("p", "Local", local)
    else:
        runtime.projects.create("p", "Remote", "/repo", ssh_directory=target)
    files.reads.clear()
    stub = StubRuntime(
        data_dir=tmp_path / "chat",
        agent=StubAgent(id="main", model="openai/gpt-5.2"),
        adapter=StubAdapter([{"content": "Done", "tool_calls": None}]),
        projects=runtime.projects,
    )

    warmed = []

    def skills_for(project_id: str | None, agent_id: str | None) -> SkillRegistry:
        if anchor_change == "redirect":
            # A separate operator rebinds the Project between prompt and Skill reads.
            with admitted_ssh_scope(True):
                runtime.projects.update("p", ssh_directory=SshDirectory("other", "/repo"))
        elif anchor_change in {"to_local", "to_ssh"}:
            with admitted_ssh_scope(True):
                if anchor_change == "to_local":
                    runtime.projects.update("p", cwd=local)
                    new_skill = "local-only"
                else:
                    runtime.projects.update("p", cwd=target.path, ssh_directory=target)
                    new_skill = "ship"
            # Even a cold lookup must refuse the other target before exposing its Skills.
            with pytest.raises(SshProjectAccessError):
                runtime.skills_for(project_id, agent_id)
            # Another operation fills both the Project and Agent caches for that target.
            with admitted_ssh_scope(True):
                warmed.append(runtime.skills_for(project_id, agent_id).get(new_skill).name)
            with pytest.raises(SshProjectAccessError):
                runtime.skills_for(project_id)
            return runtime.skills_for(project_id, agent_id)
        elif anchor_change == "rename":
            # The same SSH target and input selections now belong to an edited Anchor.
            runtime.projects.update("p", display_name="Edited")
            files.files[skill_file] = files.files[skill_file].replace(b"Ships", b"Edited")
        registry = runtime.skills_for(project_id, agent_id)
        assert registry.get("ship").description == (
            "Edited" if anchor_change == "rename" else "Ships"
        )
        return registry

    monkeypatch.setattr(stub, "skills_for", skills_for)
    session = stub.chat_sessions.create("main", working_project_id="p")
    send = build_chat_loop(stub).send("main", "Work", session_id=session.id)
    if anchor_change in {"redirect", "to_local", "to_ssh"}:
        with pytest.raises(SshProjectAccessError):
            await send
    else:
        await send
    if anchor_change in {"to_ssh", "to_local"}:
        assert warmed == ["ship" if anchor_change == "to_ssh" else "local-only"]
    if anchor_change != "to_ssh":  # Only the other operation dials SSH in the local Run.
        assert files.reads.count(target.resolve(skill_file)) == (
            2 if anchor_change == "rename" else 1
        )

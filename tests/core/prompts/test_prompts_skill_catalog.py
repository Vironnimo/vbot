"""Prompt Skill catalog and explicit Project Context rendering tests."""

from pathlib import Path
from types import SimpleNamespace

from core.memory import MEMORY_PROMPT_MODE_OFF
from core.prompts.prompts import PinnedSkillCatalog
from core.utils.paths import model_path
from tests.core.prompts.prompts_test_support import StubSkill, StubSkills, _agent, _manager


def test_build_system_prompt_skill_registry_override_scopes_skills_block(tmp_path: Path) -> None:
    global_skills = StubSkills([StubSkill("global-skill", "Global only.")])
    project_skills = StubSkills([StubSkill("project-skill", "Project only.")])
    manager = _manager(tmp_path, skills=global_skills)
    agent = _agent("", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)

    prompt = manager.build_system_prompt(agent, skill_registry=project_skills)

    assert "project-skill" in prompt
    assert "global-skill" not in prompt


def test_skill_catalog_groups_skills_by_origin(tmp_path: Path) -> None:
    skills = StubSkills(
        [
            StubSkill("own-skill", "Mine.", origin="agent"),
            StubSkill("bundled-skill", "Shipped.", origin="bundled"),
            StubSkill("proj-skill", "From the repo.", origin="project:Acme"),
        ]
    )
    manager = _manager(tmp_path, skills=skills)
    agent = _agent("", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)

    prompt = manager.build_system_prompt(agent)

    # Origin headings in canonical order, one line per Skill.
    assert (
        "<available_skills>\n"
        "Bundled skills:\n- bundled-skill: Shipped.\n"
        "Skills from project 'Acme':\n- proj-skill: From the repo.\n"
        "Your own skills:\n- own-skill: Mine.\n"
        "</available_skills>"
    ) in prompt
    # The catalog stays path-free.
    assert "/skills/" not in prompt


def test_render_project_skills_lists_only_names_and_descriptions(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    deploy_path = Path("/repo/.opencode/skills/deploy/SKILL.md")
    skills = [
        SimpleNamespace(name="deploy", description="Ship it.", origin="agent", path=deploy_path),
        SimpleNamespace(
            name="audit",
            description="Check it.",
            origin="project:vBot",
            path=Path("/repo/.opencode/skills/audit/SKILL.md"),
        ),
    ]

    rendered = manager.render_project_skills("vBot", skills, tool_available=lambda _name: True)

    assert "vBot" in rendered
    assert "deploy" in rendered
    assert "Ship it." in rendered
    assert model_path(deploy_path) not in rendered
    assert "SKILL.md" not in rendered
    # Sorted by name: audit before deploy.
    assert rendered.index("audit") < rendered.index("deploy")
    assert manager.render_project_skills("vBot", [], tool_available=lambda _name: True) == ""


def test_render_skill_catalog_snapshots_text(tmp_path: Path) -> None:
    skills = StubSkills([StubSkill("alpha", "First.", origin="bundled")])
    manager = _manager(tmp_path, skills=skills)
    agent = _agent("", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)

    snapshot = manager.render_skill_catalog(agent)
    assert "- alpha: First." in snapshot.catalog_text

    empty = manager.render_skill_catalog(agent, skill_registry=StubSkills([]))
    assert empty.catalog_text == "<available_skills>\n</available_skills>"


def test_build_system_prompt_pins_catalog_over_live_registry(tmp_path: Path) -> None:
    # A skill written after the session pinned its catalog must not appear: the
    # pinned snapshot text wins over the (now richer) live registry.
    live = StubSkills([StubSkill("new-skill", "Written later.", origin="agent")])
    manager = _manager(tmp_path, skills=live)
    agent = _agent("", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)
    pinned = PinnedSkillCatalog(
        catalog_text="<available_skills>PINNED-CATALOG</available_skills>",
    )

    prompt = manager.build_system_prompt(agent, skill_catalog=pinned)

    assert "PINNED-CATALOG" in prompt
    assert "new-skill" not in prompt

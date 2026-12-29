"""Contracts of the Skill registry: discovery, metadata, requirements and origins."""

import logging
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest

from core.skills import skills as skills_module
from core.skills.requirements import (
    RequirementCheck,
    RequirementGroup,
    SkillRequirements,
    environment_requirement_names,
)
from core.skills.skill_validator import (
    MAX_SKILL_DESCRIPTION_LENGTH,
    MAX_SKILL_NAME_LENGTH,
    ValidationResult,
    split_skill_document,
)
from core.skills.skills import (
    SKILL_ORIGIN_AGENT,
    SKILL_ORIGIN_BUNDLED,
    SKILL_ORIGIN_GLOBAL,
    SkillMetadata,
    SkillRegistry,
    SkillScan,
    find_skill_package_dir,
    format_skill_catalog_entries,
    load_project_skill_registry,
    project_skill_origin,
    scan_project_skill_names,
    skill_origin_sort_key,
)
from core.utils.log_conditions import LoggedConditions


def write_skill(
    root: Path,
    directory: str,
    document: str | None = None,
    *,
    name: str | None = None,
    description: str = "Use it.",
) -> Path:
    """Write ``root/directory/SKILL.md``; without a document, a minimal valid one."""
    skill_file = root / directory / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    if document is None:
        document = f"---\nname: {name or directory}\ndescription: {description}\n---\n\nUse it.\n"
    skill_file.write_text(document, encoding="utf-8")
    return skill_file


def requirements_document(name: str, requirements: str) -> str:
    return (
        f"---\nname: {name}\ndescription: Needs something.\n"
        f"metadata:\n  vbot:\n    requirements: {requirements}\n---\n"
    )


def test_loads_skill_metadata_from_yaml_front_matter(tmp_path: Path) -> None:
    skill_file = write_skill(
        tmp_path,
        "agent-cli",
        """---
description: |-
  Delegate coding tasks to an external CLI.
  ---
  Use the CLI for repository work.
name: agent-cli
license: MIT
compatibility:
  vbot: ">=0.1"
metadata:
  owner: tests
allowed-tools:
  - read
---

# Agent CLI
""",
    )

    registry = SkillRegistry.load(tmp_path)
    skill = registry.get("agent-cli")

    assert skill.name == "agent-cli"
    assert (
        skill.description
        == "Delegate coding tasks to an external CLI.\n---\nUse the CLI for repository work."
    )
    assert skill.path == skill_file.resolve()
    assert skill.license == "MIT"
    assert skill.compatibility == {"vbot": ">=0.1"}
    assert skill.metadata == {"owner": "tests"}
    assert skill.allowed_tools == ["read"]
    assert skill.requirements.empty
    assert skill.origin is None
    assert registry.warnings_for("agent-cli") == []
    assert split_skill_document(skill_file.read_text(encoding="utf-8"))[1].strip() == "# Agent CLI"
    assert split_skill_document("---\nname: notes\n  ---\nStep one.\n---\nStep two.")[1] == (
        "Step one.\n---\nStep two."
    )
    incomplete = "---\ndescription: |\n  A\n  ---\n  B"
    front, body, warnings = split_skill_document(incomplete)
    assert not front and body == incomplete and warnings
    quoted = 'description: "A\n  ---\n  B"'
    assert split_skill_document(f"---\n{quoted}\n---\nUse it.") == (quoted, "Use it.", [])


MISSING_NAME = "Skill metadata missing name; using directory name 'broken'."
BODY_DESCRIPTION = "Skill metadata missing description; using the first body text line."
LONG_NAME = "a" * (MAX_SKILL_NAME_LENGTH + 1)
LONG_DESCRIPTION = "d" * (MAX_SKILL_DESCRIPTION_LENGTH + 1)


def instructions_document(lines: int, size: int) -> str:
    """A Skill whose instructions have exactly *lines* lines and *size* UTF-8 bytes."""
    body = "\n".join(["x"] * lines)
    body += "x" * (size - len(body))
    return f"---\nname: manual\ndescription: Use it.\n---\n\n{body}\n"


def oversized_instructions(kilobytes: int, lines: int) -> str:
    return (
        f"SKILL.md instructions do not fit one page ({kilobytes} KB, {lines} lines; "
        "a page holds at most 50 KB and 2000 lines). Loading the Skill returns only "
        "the first page, and the rest takes further calls to the skill tool. Move "
        "reference material into separate files, such as references/*.md, that the "
        "instructions name."
    )


@pytest.mark.parametrize(
    ("directory", "document", "name", "description", "warnings"),
    [
        pytest.param(
            "research",
            "---\nname: research\ndescription: >\n  Find source material for a task.\n"
            "  Summarize the relevant facts.\n---\n",
            "research",
            "Find source material for a task. Summarize the relevant facts.",
            [],
            id="folded-description",
        ),
        pytest.param(
            "deploy",
            "﻿---\nname: deploy\ndescription: Deploy it.\n---\n\nRun it.\n",
            "deploy",
            "Deploy it.",
            [],
            id="leading-bom",
        ),
        pytest.param(
            "broken",
            "# Broken\n\nRun the repair steps.\n",
            "broken",
            "Run the repair steps.",
            [
                "SKILL.md has no complete YAML front matter; using the full file as instructions.",
                MISSING_NAME,
                BODY_DESCRIPTION,
            ],
            id="no-front-matter",
        ),
        pytest.param(
            "broken",
            "---\n- not\n- a mapping\n---\n\nDo the useful thing.\n",
            "broken",
            "Do the useful thing.",
            [
                "Invalid YAML front matter in {path}: expected a mapping; "
                "using directory and body fallbacks.",
                MISSING_NAME,
                BODY_DESCRIPTION,
            ],
            id="non-mapping-front-matter",
        ),
        pytest.param(
            "broken",
            "---\nname: broken\n---\n",
            "broken",
            "",
            [
                "Skill metadata missing description and no body text line was available; "
                "using an empty description."
            ],
            id="no-description-or-body",
        ),
        pytest.param(
            "directory-name",
            "---\nname: metadata-name\ndescription: Loadable with a warning.\n---\n",
            "metadata-name",
            "Loadable with a warning.",
            ["Skill name 'metadata-name' does not match directory name 'directory-name'."],
            id="name-differs-from-directory",
        ),
        pytest.param(
            LONG_NAME,
            f"---\nname: {LONG_NAME}\ndescription: Useful.\n---\n",
            LONG_NAME,
            "Useful.",
            [f"Skill name '{LONG_NAME}' is longer than {MAX_SKILL_NAME_LENGTH} characters."],
            id="oversized-name",
        ),
        pytest.param(
            "wordy",
            f"---\nname: wordy\ndescription: {LONG_DESCRIPTION}\n---\n",
            "wordy",
            LONG_DESCRIPTION,
            [
                "Skill description has 1,025 characters, more than 1,024. Every Agent "
                "request lists it in full; keep it to what the Skill is for and when to "
                "load it, and move details into the instructions."
            ],
            id="oversized-description",
        ),
        pytest.param(
            "manual",
            instructions_document(lines=2000, size=50 * 1024),
            "manual",
            "Use it.",
            [],
            id="instructions-fill-one-page",
        ),
        pytest.param(
            "manual",
            instructions_document(lines=2001, size=4001),
            "manual",
            "Use it.",
            [oversized_instructions(kilobytes=4, lines=2001)],
            id="instructions-over-page-lines",
        ),
        pytest.param(
            "manual",
            instructions_document(lines=1, size=50 * 1024 + 1),
            "manual",
            "Use it.",
            [oversized_instructions(kilobytes=51, lines=1)],
            id="instructions-over-page-bytes",
        ),
        pytest.param(
            "careful",
            "---\nname: careful\ndescription: Use mode: careful\n---\n",
            "careful",
            "Use mode: careful",
            ["YAML front matter was repaired by quoting scalar values with colons."],
            id="colon-values-repaired",
        ),
        pytest.param(
            "broken-yaml",
            "---\nname: broken-yaml\ndescription: Use mode: careful\nbroken: [unterminated\n---\n",
            "broken-yaml",
            "Use mode: careful",
            ["YAML front matter was read with the simple key: value fallback."],
            id="simple-key-value-fallback",
        ),
        pytest.param(
            "broken-yaml",
            "---\nname: broken-yaml\ndescription: [unterminated\n---\n",
            "broken-yaml",
            "[unterminated",
            ["YAML front matter was read with the simple key: value fallback."],
            id="unrepairable-yaml",
        ),
        pytest.param(
            "declared-name",
            "---\nname: declared-name\ndescription: Use it.\nmetadata:\n"
            "  name: nested-name\n  description: Nested text.\nbroken: [\n---\n",
            "declared-name",
            "Use it.",
            ["YAML front matter was read with the simple key: value fallback."],
            id="fallback-keeps-only-top-level-metadata",
        ),
        *[
            pytest.param(
                "bad-scalar",
                f"---\nname: bad-scalar\ndescription: {description}\ncreated: {value}\n---\n",
                "bad-scalar",
                description,
                ["YAML front matter was read with the simple key: value fallback."],
                id=case,
            )
            for value, description, case in (
                ("2020-13-45", "Use it.", "invalid-calendar-date"),
                ("!!timestamp soon", "Use it.", "invalid-tagged-timestamp"),
                ("!!timestamp soon", "Use mode: careful", "invalid-scalar-after-repair"),
            )
        ],
        # libyaml reads these two without an error; the pure-Python reading decides.
        pytest.param(
            "tabbed",
            "---\nname: tabbed\ndescription: Use it.\t\n---\n",
            "tabbed",
            "Use it.",
            ["YAML front matter was read with the simple key: value fallback."],
            id="tab-after-value",
        ),
        pytest.param(
            "text",
            '---\nname: text\ndescription: "A\\ud800B"\n---\n',
            "text",
            "A\ufffdB",
            [],
            id="invalid-unicode-escape-in-catalog",
        ),
        pytest.param(
            "noted",
            "---\nname: noted\ndescription: |# note\n  Use it.\n---\n",
            "noted",
            "|# note",
            ["YAML front matter was read with the simple key: value fallback."],
            id="comment-after-block-scalar-header",
        ),
        *[
            pytest.param(
                "deep-yaml",
                f"---\nname: deep-yaml\ndescription: {description}\nnested: "
                + "[" * 800
                + "0"
                + "]" * 800
                + "\n---\n",
                "deep-yaml",
                description,
                ["YAML front matter was read with the simple key: value fallback."],
                id=case,
            )
            for description, case in [
                ("Use it.", "deep-yaml"),
                ("Use mode: careful", "deep-yaml-after-repair"),
            ]
        ],
    ],
)
def test_imperfect_metadata_loads_with_fallbacks_and_warnings(
    tmp_path: Path,
    directory: str,
    document: str,
    name: str,
    description: str,
    warnings: list[str],
) -> None:
    write_skill(tmp_path, directory, document)
    write_skill(tmp_path, "healthy-sibling")

    registry = SkillRegistry.load(tmp_path)
    skill = registry.get(name)

    assert skill.description == description
    assert registry.warnings_for(name) == [warning.format(path=skill.path) for warning in warnings]
    assert registry.invalid_diagnostics() == []
    assert registry.get("healthy-sibling").description == "Use it."


@pytest.mark.parametrize(
    ("requirements", "warning"),
    [
        ("{42: value}", "metadata.vbot.requirements has unknown key(s): 42"),
        (
            "{42: value, unknown: value}",
            "metadata.vbot.requirements has unknown key(s): 42, unknown",
        ),
        (
            "{all: [{42: value, unknown: value}]}",
            "metadata.vbot.requirements.all[0] has unknown key(s): 42, unknown",
        ),
        ("{provider: openai}", "metadata.vbot.requirements has unknown key(s): provider"),
        (r'{binary: "bad\0name"}', "metadata.vbot.requirements.binary contains a null character"),
        (r'{env: "bad\ud800name"}', None),
        (r'{"bad\ud800key": value}', None),
        (r'{any: [{"bad\ud800key": value}]}', None),
        (
            "&required {all: [*required]}",
            "metadata.vbot.requirements contains recursive or excessively nested groups",
        ),
    ],
)
def test_invalid_requirements_reject_only_their_package(
    tmp_path: Path, requirements: str, warning: str | None
) -> None:
    write_skill(tmp_path, "broken", requirements_document("broken", requirements))
    write_skill(tmp_path, "healthy")

    registry = SkillRegistry.load(tmp_path)

    assert [skill.name for skill in registry.list_all()] == ["healthy"]
    [invalid] = registry.invalid_diagnostics()
    assert (invalid.name, invalid.loadable) == ("broken", False)
    [diagnostic] = invalid.warnings
    assert diagnostic.encode("utf-8")
    if warning is not None:
        assert diagnostic == warning


def test_requirement_metadata_is_kept_and_names_its_environment_variables(
    tmp_path: Path,
) -> None:
    write_skill(
        tmp_path,
        "compile",
        requirements_document(
            "compile",
            "{all: [{env: C_COMPILER}, {any: [{binary: gcc}, {binary: clang}]}], "
            "optional: [{binary: jq}]}",
        ),
    )

    skill = SkillRegistry.load(tmp_path, environment={"C_COMPILER": "clang"}).get("compile")

    assert skill.metadata["vbot"]["requirements"]["all"]
    assert not skill.requirements.empty
    assert environment_requirement_names(skill.requirements) == ("C_COMPILER",)


@pytest.mark.parametrize(
    ("requirements", "environment", "state", "missing", "optional_missing"),
    [
        pytest.param(
            "{env: OPENAI_API_KEY}",
            {},
            "unavailable",
            ("missing environment variable 'OPENAI_API_KEY'",),
            (),
            id="required-env-missing",
        ),
        pytest.param(
            "{any: [{env: OPENAI_API_KEY}, {env: ANTHROPIC_API_KEY}]}",
            {"ANTHROPIC_API_KEY": "set"},
            "available",
            (),
            (),
            id="any-alternative-present",
        ),
        pytest.param(
            "{optional: [{binary: vbot-definitely-missing-jq}]}",
            {},
            "available",
            (),
            ("missing binary 'vbot-definitely-missing-jq'",),
            id="optional-binary-missing",
        ),
    ],
)
def test_requirements_decide_availability(
    tmp_path: Path,
    requirements: str,
    environment: dict[str, str],
    state: str,
    missing: tuple[str, ...],
    optional_missing: tuple[str, ...],
) -> None:
    write_skill(tmp_path, "needs", requirements_document("needs", requirements))

    registry = SkillRegistry.load(tmp_path, environment=environment)
    availability = registry.availability_for("needs", ["*"])

    assert (availability.state, availability.missing, availability.optional_missing) == (
        state,
        missing,
        optional_missing,
    )
    listed = [skill.name for skill in registry.filter_allowed(["*"])]
    assert listed == ([] if state == "unavailable" else ["needs"])


def test_skill_dependency_respects_agent_allowlist(tmp_path: Path) -> None:
    write_skill(tmp_path, "helper")
    write_skill(tmp_path, "main-task", requirements_document("main-task", "{skill: helper}"))

    registry = SkillRegistry.load(tmp_path, environment={})

    assert registry.availability_for("main-task", ["main-task"]).state == "unavailable"
    assert registry.filter_allowed(["main-task"]) == []
    assert [skill.name for skill in registry.filter_allowed(["helper", "main-task"])] == [
        "helper",
        "main-task",
    ]
    # An Agent's exclusion withholds the dependency like a missing grant, but the
    # excluded Skill stays loaded.
    excluding = SkillRegistry.load(tmp_path, environment={}, allowlist_exclusions={"helper"})
    availability = excluding.availability_for("main-task", ["*"])
    assert (availability.state, availability.missing) == (
        "unavailable",
        ("skill 'helper' is not allowed for this agent",),
    )
    assert excluding.filter_allowed(["*"]) == []
    assert excluding.get("helper").name == "helper"


def test_optional_skill_dependency_does_not_create_a_cycle(tmp_path: Path) -> None:
    write_skill(
        tmp_path, "compile", requirements_document("compile", "{optional: [{skill: helper}]}")
    )
    write_skill(tmp_path, "helper", requirements_document("helper", "{skill: compile}"))
    registry = SkillRegistry.load(tmp_path)

    assert registry.availability_for("helper").state == "available"
    availability = registry.availability_for("compile")
    assert availability.state == "available"
    assert availability.optional_missing == ()


def test_shadowed_skill_checks_dependencies_against_the_active_package(tmp_path: Path) -> None:
    active, shadowed = tmp_path / "active", tmp_path / "shadowed"
    write_skill(active, "compile")
    write_skill(active, "helper", requirements_document("helper", "{skill: compile}"))
    write_skill(shadowed, "compile", requirements_document("compile", "{skill: helper}"))
    registry = SkillRegistry.load(active)
    alternative = SkillRegistry.load(shadowed).get("compile")

    assert registry.availability_for("compile", []).state == "available"
    assert registry.availability_for_package(alternative, []).state == "unavailable"
    assert registry.availability_for_package(alternative).state == "available"


def test_deep_required_and_optional_skill_chains(tmp_path: Path) -> None:
    depth = 1_050
    skills = {
        f"skill-{index}": SkillMetadata(
            name=f"skill-{index}",
            description="Test dependency.",
            path=tmp_path / f"skill-{index}" / "SKILL.md",
            requirements=SkillRequirements(
                required=(
                    RequirementCheck("skill", f"skill-{index + 1}")
                    if index < depth
                    else RequirementCheck("env", "LEAF_READY")
                ),
                optional=(RequirementCheck("skill", "skill-1"),) if index == 0 else (),
            ),
        )
        for index in range(depth + 1)
    }
    registry = SkillRegistry(skills, environment={"LEAF_READY": "yes"})

    available = registry.availability_for("skill-0")
    assert available.state == "available"
    assert available.missing == available.optional_missing == ()
    assert len(registry.filter_allowed(["*"])) == depth + 1

    registry.reload_environment({})
    unavailable = registry.availability_for("skill-0")
    assert unavailable.state == "unavailable"
    [reason] = unavailable.missing
    assert reason.startswith("skill 'skill-1' is unavailable: ")
    assert reason.endswith(
        f"skill 'skill-{depth}' is unavailable: missing environment variable 'LEAF_READY'"
    )
    assert unavailable.optional_missing == unavailable.missing


def test_catalog_reuses_shared_branches_without_expanding_failure_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch: tuple[str, ...] = ("leaf",)
    skills = {
        "leaf": SkillMetadata(
            "leaf",
            "Test dependency.",
            tmp_path / "leaf" / "SKILL.md",
            requirements=SkillRequirements(required=RequirementCheck("binary", "vbot-fixture")),
        )
    }
    for level in range(36):
        requirements = SkillRequirements(
            required=RequirementGroup(
                "all", tuple(RequirementCheck("skill", name) for name in branch)
            )
        )
        branch = (f"left-{level}", f"right-{level}")
        for name in branch:
            skills[name] = SkillMetadata(
                name, "Test dependency.", tmp_path / name / "SKILL.md", requirements=requirements
            )

    probes: list[str] = []

    def missing_binary(name: str, *, path: str) -> None:
        probes.append(name)
        assert len(probes) == 1  # Fail promptly if an acyclic subtree is re-evaluated.

    monkeypatch.setattr("core.skills._availability.shutil.which", missing_binary)
    registry = SkillRegistry(skills, environment={})

    assert registry.filter_allowed(["*"]) == []
    assert probes == ["vbot-fixture"]

    # A caller requesting the diagnostic also needs each cause only once.
    # Use a short branch so an accidental full expansion fails quickly.
    probes.clear()
    reasons = registry.availability_for("left-6").missing
    assert len(reasons) == 2
    assert all(reason.count("vbot-fixture") == 1 for reason in reasons)
    assert all("left-0" in reason and "right-0" in reason for reason in reasons)


def test_dependency_cycle_evidence_follows_each_active_path(tmp_path: Path) -> None:
    write_skill(tmp_path, "alpha", requirements_document("alpha", "{skill: beta}"))
    write_skill(tmp_path, "beta", requirements_document("beta", "{skill: alpha}"))
    registry = SkillRegistry.load(tmp_path)

    for start, other in [("alpha", "beta"), ("beta", "alpha")]:
        unavailable = registry.availability_for(start)
        assert unavailable.state == "unavailable"
        assert unavailable.missing == (
            f"skill '{other}' is unavailable: skill '{start}' is unavailable: "
            f"skill dependency cycle: {start} -> {other} -> {start}",
        )


def test_dependency_branch_results_with_cycles_are_not_reused_outside_their_path(
    tmp_path: Path,
) -> None:
    write_skill(
        tmp_path, "root", requirements_document("root", "{all: [{skill: alpha}, {skill: beta}]}")
    )
    write_skill(
        tmp_path, "alpha", requirements_document("alpha", "{any: [{skill: beta}, {env: READY}]}")
    )
    write_skill(tmp_path, "beta", requirements_document("beta", "{skill: alpha}"))
    registry = SkillRegistry.load(tmp_path, environment={"READY": "yes"})

    assert registry.availability_for("root").state == "available"
    assert {skill.name for skill in registry.filter_allowed(["*"])} == {"root", "alpha", "beta"}


def test_shared_package_path_still_counts_as_an_active_ancestor(tmp_path: Path) -> None:
    shared = tmp_path / "shared" / "SKILL.md"
    registry = SkillRegistry(
        {
            "alpha": SkillMetadata("alpha", "First name.", shared),
            "beta": SkillMetadata(
                "beta",
                "Second name.",
                shared,
                requirements=SkillRequirements(required=RequirementCheck("skill", "child")),
            ),
            "child": SkillMetadata(
                "child",
                "Shared dependency.",
                tmp_path / "child" / "SKILL.md",
                requirements=SkillRequirements(required=RequirementCheck("skill", "alpha")),
            ),
            "root": SkillMetadata(
                "root",
                "Optional checks.",
                tmp_path / "root" / "SKILL.md",
                requirements=SkillRequirements(
                    optional=(RequirementCheck("skill", "child"), RequirementCheck("skill", "beta"))
                ),
            ),
        }
    )

    assert registry.availability_for("child").state == "available"
    [optional_reason] = registry.availability_for("root").optional_missing
    assert optional_reason.endswith("skill dependency cycle: beta -> child -> alpha")


@pytest.mark.parametrize(
    ("ignore_case", "first", "first_state", "second", "second_state"),
    [
        # Windows reports process environment names upper-cased; the declared
        # mixed-case name still matches, and the later process value wins.
        (
            True,
            {"GITHUB_TOKEN": "set"},
            "available",
            {"GitHub_Token": "fallback", "GITHUB_TOKEN": ""},
            "unavailable",
        ),
        (False, {"GITHUB_TOKEN": "set"}, "unavailable", {"GitHub_Token": "set"}, "available"),
    ],
    ids=["windows", "posix"],
)
def test_env_requirement_name_case_follows_the_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ignore_case: bool,
    first: dict[str, str],
    first_state: str,
    second: dict[str, str],
    second_state: str,
) -> None:
    monkeypatch.setattr("core.skills.skills._ENVIRONMENT_NAMES_IGNORE_CASE", ignore_case)
    write_skill(
        tmp_path, "github-helper", requirements_document("github-helper", "{env: GitHub_Token}")
    )

    registry = SkillRegistry.load(tmp_path, environment=first)
    assert registry.availability_for("github-helper", ["*"]).state == first_state

    registry.reload_environment(second)
    assert registry.availability_for("github-helper", ["*"]).state == second_state


def test_binary_requirement_uses_the_path_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "vbot-skill-path-probe.exe"
    binary.touch(mode=0o755)
    write_skill(
        tmp_path, "compiler", requirements_document("compiler", f"{{binary: {binary.name}}}")
    )
    registry = SkillRegistry.load(tmp_path, environment={})

    monkeypatch.setenv("PATH", str(tmp_path))
    assert registry.availability_for("compiler").state == "unavailable"

    registry.reload_environment({"PATH": str(tmp_path)})
    assert registry.availability_for("compiler").state == "available"


def test_roots_without_skill_packages_load_empty(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    (plain / "empty-dir").mkdir(parents=True)
    (plain / "README.md").write_text("not a skill", encoding="utf-8")

    for root in (tmp_path / "missing", plain):
        registry = SkillRegistry.load(root)
        assert registry.list_all() == []
        assert registry.diagnostics() == []


@pytest.mark.parametrize("fault", ["listing", "root_resolution", "file_resolution", "metadata"])
@pytest.mark.parametrize("shared_scan", [False, True])
def test_unreadable_skill_root_is_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    fault: str,
    shared_scan: bool,
) -> None:
    skills_dir = tmp_path / "skills"
    blocked = write_skill(skills_dir, "blocked")
    write_skill(skills_dir, "sibling")
    other = tmp_path / "other"
    write_skill(other, "healthy")
    original_iterdir = Path.iterdir
    original_resolve = Path.resolve

    def fail_target_iterdir(path: Path):
        if fault == "listing" and path == skills_dir:
            raise PermissionError("denied")
        return original_iterdir(path)

    def resolve(path: Path, strict: bool = False) -> Path:
        if (fault == "root_resolution" and path == skills_dir) or (
            fault == "file_resolution" and path == blocked
        ):
            raise PermissionError("denied")
        return original_resolve(path, strict=strict)

    monkeypatch.setattr(Path, "iterdir", fail_target_iterdir)
    monkeypatch.setattr(Path, "resolve", resolve)
    if fault == "metadata":
        deny_access(blocked)

    if shared_scan:
        registry = load_project_skill_registry(
            [skills_dir], [other], scan=SkillScan(), excluded_packages={(skills_dir, "unused")}
        )
    else:
        registry = SkillRegistry.load(skills_dir, extra_dirs=[other])

    expected = {"healthy"}
    if fault in {"file_resolution", "metadata"}:
        expected.add("sibling")
    assert {skill.name for skill in registry.list_all()} == expected
    [invalid] = registry.invalid_diagnostics()
    assert invalid.path == (blocked if "sibling" in expected else skills_dir)
    assert invalid.loadable is False
    assert invalid.warnings


def test_roots_load_in_order_with_origins_and_first_found_name_wins(tmp_path: Path) -> None:
    own, global_dir, package = tmp_path / "own", tmp_path / "global", tmp_path / "package"
    kept = write_skill(own, "first", name="shared", description="Own copy.")
    same_root_duplicate = write_skill(own, "second", name="shared")
    write_skill(global_dir, "extra")
    later_root_duplicate = write_skill(global_dir, "shared", description="Global copy.")
    # A root that is itself a package contributes exactly that one package.
    write_skill(tmp_path, "package", name="deploy")
    write_skill(package / "scripts", "inner")

    registry = SkillRegistry.load(
        own,
        extra_dirs=[global_dir, package],
        origins=[SKILL_ORIGIN_AGENT, SKILL_ORIGIN_GLOBAL, SKILL_ORIGIN_AGENT],
    )

    assert [skill.name for skill in registry.list_all()] == ["deploy", "extra", "shared"]
    assert registry.get("shared").path == kept.resolve()
    assert registry.get("shared").origin == SKILL_ORIGIN_AGENT
    assert registry.get("extra").origin == SKILL_ORIGIN_GLOBAL
    assert registry.get("deploy").origin == SKILL_ORIGIN_AGENT
    invalid = registry.invalid_diagnostics()
    assert {diagnostic.path for diagnostic in invalid} == {
        same_root_duplicate.resolve(),
        later_root_duplicate.resolve(),
    }
    assert all("Duplicate skill name 'shared' rejected" in item.warnings[-1] for item in invalid)

    # Aliases can supply different fallback names and diagnostics even though
    # their SKILL.md resolves to the same file. Equal basenames under different
    # parents still need their own path in the invalid-frontmatter diagnostic.
    unnamed = write_skill(tmp_path, "unnamed", "---\n- fixture\n---\nFixture body.\n")
    scan = SkillScan()
    for relative in ("alias-one", "alias-two", "other/alias-one"):
        alias = tmp_path / relative
        alias.parent.mkdir(parents=True, exist_ok=True)
        try:
            alias.symlink_to(unnamed.parent, target_is_directory=True)
        except OSError, NotImplementedError:
            pytest.skip("Directory symlinks are unavailable")
        fresh = SkillRegistry.load(alias)
        reused = SkillRegistry.load(alias, scan=scan)
        assert [skill.name for skill in reused.list_all()] == [alias.name]
        assert reused.list_all() == fresh.list_all()
        assert reused.diagnostics() == fresh.diagnostics()


def test_unchanged_skill_files_are_parsed_once_per_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0
    cache = skills_module._ParsedSkillFiles(clock=lambda: now)  # noqa: SLF001
    monkeypatch.setattr(skills_module, "_PARSED_SKILL_FILES", cache)
    parses: Counter[str] = Counter()
    read = skills_module._read_skill_metadata  # noqa: SLF001 - the metadata I/O seam.

    def counted(skill_file: Path) -> tuple[SkillMetadata | None, ValidationResult]:
        parses[skill_file.parent.name] += 1
        return read(skill_file)

    monkeypatch.setattr(skills_module, "_read_skill_metadata", counted)
    skill_file = write_skill(tmp_path, "deploy", description="First.")
    write_skill(tmp_path, "broken", requirements_document("broken", "{provider: openai}"))
    settled_ns = skill_file.stat().st_mtime_ns + 3_000_000_000

    # A file changed within the last seconds is reread: a write within the same
    # timestamp tick would otherwise go unnoticed.
    now = settled_ns - 2_000_000_000
    SkillRegistry.load(tmp_path)
    now = settled_ns
    first = SkillRegistry.load(tmp_path)
    cached = SkillRegistry.load(tmp_path)
    assert parses == {"deploy": 2, "broken": 3}
    assert cached.list_all() == first.list_all()
    assert cached.diagnostics() == first.diagnostics()
    # Every reader gets its own copy of the mutable fields.
    first.get("deploy").metadata["changed"] = True
    assert SkillRegistry.load(tmp_path).get("deploy").metadata == {}

    skill_file.write_text(
        "---\nname: deploy\ndescription: Second.\n---\n\nUse it.\n", encoding="utf-8"
    )
    now = skill_file.stat().st_mtime_ns + 3_000_000_000
    assert SkillRegistry.load(tmp_path).get("deploy").description == "Second."
    assert parses == {"deploy": 3, "broken": 5}

    # Recursive YAML values still load but cannot prove the catalog unchanged.
    write_skill(
        tmp_path,
        "recursive",
        "---\nname: recursive\ndescription: Playbook.\nmetadata: &meta {self: *meta}\n---\n",
    )
    fresh = SkillRegistry.load(tmp_path)
    assert fresh.get("recursive").description == "Playbook."
    assert not fresh.same_catalog(SkillRegistry.load(tmp_path))


def test_metadata_diagnostic_is_logged_once_per_process_with_its_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Registries reload on every run; the DEBUG record names the file once.
    monkeypatch.setattr(skills_module, "_LOGGED_SKILL_WARNINGS", LoggedConditions())
    skill_file = write_skill(
        tmp_path, "careful", "---\nname: careful\ndescription: Use mode: careful\n---\n"
    )
    caplog.set_level(logging.DEBUG, logger="vbot.skills")

    SkillRegistry.load(tmp_path)
    SkillRegistry.load(tmp_path)

    [record] = [record for record in caplog.records if record.name == "vbot.skills"]
    assert record.levelno == logging.DEBUG
    message = record.getMessage()
    assert "careful" in message
    assert str(skill_file.resolve()) in message
    assert "metadata diagnostic" in message


@pytest.mark.parametrize(
    ("allowed", "exclusions", "always_allowed", "expected"),
    [
        (["*"], set(), set(), ["agent-cli", "research"]),
        ([], set(), set(), []),
        (["research"], set(), set(), ["research"]),
        (["missing", "agent-cli"], set(), set(), ["agent-cli"]),
        # Exclusions narrow the wildcard and exact grants alike ...
        (["*"], {"research"}, set(), ["agent-cli"]),
        (["research"], {"research"}, set(), []),
        # ... but never an always-allowed Skill (a Project grant or a non-excluded own one).
        (["*"], {"research"}, {"research"}, ["agent-cli", "research"]),
        ([], {"research"}, {"research"}, ["research"]),
    ],
    ids=[
        "wildcard",
        "empty",
        "exact",
        "unknown-entry",
        "excluded-from-wildcard",
        "excluded-from-exact",
        "always-allowed-beats-exclusion",
        "always-allowed-without-grant",
    ],
)
def test_allowlist_filters_skills_sorted_by_name(
    tmp_path: Path,
    allowed: list[str],
    exclusions: set[str],
    always_allowed: set[str],
    expected: list[str],
) -> None:
    write_skill(tmp_path, "z-dir", name="research")
    write_skill(tmp_path, "a-dir", name="agent-cli")

    registry = SkillRegistry.load(
        tmp_path, always_allowed=always_allowed, allowlist_exclusions=exclusions
    )

    assert [skill.name for skill in registry.list_all()] == ["agent-cli", "research"]
    assert [skill.name for skill in registry.filter_allowed(allowed)] == expected


def test_owned_selection_ceiling_bounds_private_grants_and_never_mutates_the_registry(
    tmp_path: Path,
):
    write_skill(tmp_path, "permitted")
    write_skill(tmp_path, "private")
    registry = SkillRegistry.load(tmp_path, always_allowed={"private"})
    bounded = registry.restricted_to(["permitted"])
    assert [skill.name for skill in bounded.filter_allowed(["*"])] == ["permitted"]
    assert not bounded.is_allowed("private", ["*"])
    assert not bounded.restricted_to([]).filter_allowed(["*"])
    assert bounded.restricted_to(["*"]) is bounded
    assert [skill.name for skill in registry.filter_allowed(["*"])] == ["permitted", "private"]
    write_skill(tmp_path, "needs", requirements_document("needs", "{skill: private}"))
    dependencies = SkillRegistry.load(tmp_path, always_allowed={"private"}).restricted_to(["needs"])
    assert dependencies.availability_for("needs", ["*"]).state == "unavailable"
    write_skill(tmp_path, "credential", requirements_document("credential", "{env: CREDENTIAL}"))
    source = SkillRegistry.load(tmp_path, environment={})
    scoped = source.restricted_to(["credential"])
    assert scoped.availability_for("credential", ["*"]).state == "unavailable"
    source.reload_environment({"CREDENTIAL": "configured"})
    assert scoped.availability_for("credential", ["*"]).state == "available"
    assert scoped.same_catalog(source.restricted_to(["credential"]))


def test_an_excluded_package_leaves_the_pool_and_lets_a_same_named_one_load(
    tmp_path: Path,
) -> None:
    global_dir, bundled_dir = tmp_path / "global", tmp_path / "bundled"
    write_skill(global_dir, "deploy", description="Global copy.")
    write_skill(global_dir, "review")
    write_skill(bundled_dir, "deploy", description="Bundled copy.")
    write_skill(bundled_dir, "review", description="Bundled review.")

    def load(excluded: set[tuple[Path, str]] | None = None) -> SkillRegistry:
        return SkillRegistry.load(
            global_dir,
            extra_dirs=[bundled_dir],
            origins=[SKILL_ORIGIN_GLOBAL, SKILL_ORIGIN_BUNDLED],
            excluded_packages=excluded,
        )

    # Turning off the global deploy brings the bundled one back; turning off
    # both review packages removes the name.
    registry = load(
        {
            (global_dir.resolve(), "deploy"),
            (global_dir.resolve(), "review"),
            (bundled_dir.resolve(), "review"),
            (global_dir.resolve(), "ghost"),
        }
    )

    assert [(skill.name, skill.description) for skill in registry.list_all()] == [
        ("deploy", "Bundled copy.")
    ]
    assert [skill.name for skill in registry.filter_allowed(["*"])] == ["deploy"]
    assert registry.availability_for("review", ["*"]).state == "invalid"
    with pytest.raises(KeyError, match="review"):
        registry.get("review")
    assert [
        (excluded.name, excluded.origin, excluded.description)
        for excluded in registry.excluded_skills()
    ] == [
        ("deploy", SKILL_ORIGIN_GLOBAL, "Global copy."),
        ("review", SKILL_ORIGIN_GLOBAL, "Use it."),
    ]
    assert load().excluded_skills() == []


def test_catalog_groups_skills_by_origin_in_display_order() -> None:
    from types import SimpleNamespace

    origins = [None, "agent", project_skill_origin("Zeta"), "global", "bundled"]
    assert sorted([*origins, project_skill_origin("Alpha")], key=skill_origin_sort_key) == [
        "bundled",
        "global",
        "project:Alpha",
        "project:Zeta",
        "agent",
        None,
    ]
    skills = [
        SimpleNamespace(name="own", description="Mine.", origin="agent"),
        SimpleNamespace(name="deploy", description="Ship it.\n  Then verify.", origin="bundled"),
        SimpleNamespace(name="loose", description="No origin.", origin=None),
    ]

    assert format_skill_catalog_entries(skills) == (
        "Bundled skills:\n- deploy: Ship it. Then verify.\n"
        "Your own skills:\n- own: Mine.\n"
        "Skills:\n- loose: No origin."
    )


def test_project_skill_roots_respect_priority_and_keep_other_names(tmp_path: Path) -> None:
    first, second, bundled = [tmp_path / name for name in ("first", "second", "bundled")]
    write_skill(first, "deploy", description="First.")
    write_skill(second, "deploy", description="Shadowed.")
    write_skill(second, "review")
    write_skill(bundled, "teach")
    roots = [first, second]
    assert scan_project_skill_names(roots) == frozenset({"deploy", "review"})
    registry = load_project_skill_registry(roots, [bundled])
    assert {skill.name for skill in registry.list_all()} == {"deploy", "review", "teach"}
    assert registry.get("deploy").description == "First."
    assert load_project_skill_registry([], []).list_all() == []


def test_selected_package_cannot_turn_into_another_scan_root_mid_scan(tmp_path: Path) -> None:
    owner = tmp_path / "owner"
    document = write_skill(owner, "deploy")
    write_skill(document.parent, "nested")
    scan = SkillScan()
    selected = SkillRegistry.load(owner, scan=scan).get("deploy")
    document.unlink()

    receiver = SkillRegistry.load(
        tmp_path / "receiver", extra_dirs=[selected.path.parent], scan=scan
    )
    assert receiver.list_all() == []


def test_find_skill_package_dir_resolves_only_existing_packages(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_skill(home, "notes")

    assert find_skill_package_dir(home, "notes") == home / "notes"
    assert find_skill_package_dir(home, "vanished-skill") is None
    assert find_skill_package_dir(tmp_path / "gone", "anything") is None

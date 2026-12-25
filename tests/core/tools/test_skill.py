"""Contracts of the ``skill`` Tool: catalog, activation and package file reads."""

import json
import re
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from core.chat import ChatMessage
from core.computers.ssh import SshDirectory
from core.providers._tool_result_text import tool_result_text
from core.runs import RunKind
from core.sessions.history import skill_tool_activation
from core.skills import HUMAN_WRITER, ArchivedSkill, SkillAuthoringService
from core.skills.policy import SkillPackageRef
from core.skills.skills import SkillRegistry, project_skill_origin
from core.tools import SKILL_TOOL_NAME, ToolContractError, definition_change_announced, tool_failure
from core.tools import _programmatic_results as bridge
from core.tools.model_names import SHELL_MODEL_NAME
from core.tools.skill import SKILL_PARTIAL_INSTRUCTIONS_NOTE, load_skill_content
from tests.core.tools.skill_test_support import SkillTool

GUIDE = "Read the evidence first.\n"
SCRIPT = "print('debugging')\n"


def debugging_skills(tmp_path: Path) -> Path:
    """A skills root holding ``debugging`` with one file in each resource directory."""
    skill_dir = tmp_path / "skills" / "debugging"
    for directory in ("scripts", "references", "assets"):
        (skill_dir / directory).mkdir(parents=True)
    (skill_dir / "scripts" / "run.py").write_text(SCRIPT, encoding="utf-8")
    (skill_dir / "references" / "guide.md").write_text(GUIDE, encoding="utf-8")
    (skill_dir / "assets" / "checklist.txt").write_text("Check everything.\n", encoding="utf-8")
    (skill_dir / "SKILL.md").write_text(
        "---\nname: debugging\ndescription: Debug failures.\n---\n\n"
        "# Debugging\n\nInvestigate failures methodically.\n",
        encoding="utf-8",
    )
    return tmp_path / "skills"


def debugging_directory(tmp_path: Path) -> str:
    """The debugging Skill's directory as the activation payload reports it."""
    return (tmp_path / "skills" / "debugging").resolve().as_posix()


def debugging_tool(tmp_path: Path) -> SkillTool:
    return SkillTool(tmp_path, SkillRegistry.load(debugging_skills(tmp_path)))


def write_skill(root: Path, directory: str, document: str) -> None:
    (root / directory).mkdir(parents=True)
    (root / directory / "SKILL.md").write_text(document, encoding="utf-8")


class ActivationRecorder:
    def __init__(self, accept: bool = True) -> None:
        self.accept = accept
        self.activations: dict[str, str] = {}
        self.packages: dict[str, SkillPackageRef | None] = {}

    def __call__(self, name: str, content: str, package: SkillPackageRef | None) -> bool:
        self.activations[name] = content
        self.packages[name] = package
        return self.accept


def test_registration_exposes_one_tool_with_name_file_path_and_offset(tmp_path: Path) -> None:
    tools = debugging_tool(tmp_path).tools
    [definition] = tools.provider_definitions(["*"])
    parameters = definition["parameters"]

    assert definition["name"] == SKILL_TOOL_NAME
    assert set(parameters["properties"]) == {"name", "file_path", "offset"}
    assert parameters["properties"]["name"]["type"] == "string"
    assert parameters["properties"]["name"]["minLength"] == 1
    assert parameters["properties"]["file_path"]["type"] == "string"
    assert parameters["properties"]["offset"]["type"] == "string"
    assert parameters["required"] == []
    assert "additionalProperties" not in parameters
    pinned = deepcopy(definition)
    pinned["parameters"]["properties"]["offset"] = {"type": "integer", "minimum": 1}
    assert definition_change_announced(tools.get("skill").announce_changes, pinned, definition)


def test_activation_separates_instructions_and_resource_files(tmp_path: Path) -> None:
    recorder = ActivationRecorder()

    result = debugging_tool(tmp_path).call({"name": "debugging"}, activation_hook=recorder)

    skill_directory = debugging_directory(tmp_path)
    data = result["data"]
    assert result["ok"] is True
    assert (data["name"], data["status"]) == ("debugging", "loaded")
    assert data["content"] == "# Debugging\n\nInvestigate failures methodically."
    assert data["resource_files"]["directory"] == skill_directory
    # Persisted file meanings stay compatible; presentation is uniformly relative.
    assert data["resource_files"]["files"] == [
        f"{skill_directory}/scripts/run.py",
        "references/guide.md",
        "assets/checklist.txt",
    ]
    activation_content = recorder.activations["debugging"]
    assert activation_content.startswith('<skill_content name="debugging">')
    for text in (activation_content, tool_result_text(json.dumps(result))):
        assert text.count(skill_directory) == 1
        assert "- scripts/run.py" in text
        assert "- references/guide.md" in text
        assert "- assets/checklist.txt" in text
    carrier = ChatMessage.tool(tool_call_id="load", name="skill", content=json.dumps(result))
    assert skill_tool_activation(carrier) == ("debugging", activation_content)
    assert data["content"] in activation_content
    assert recorder.packages["debugging"] == SkillPackageRef(
        "folder", "debugging", (tmp_path / "skills").resolve().as_posix()
    )
    assert "skill_package" not in result
    assert "skill_package" not in data


def test_partial_resource_lists_keep_readable_files_and_recover_on_retry(
    tmp_path: Path, deny_access, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = debugging_tool(tmp_path)
    directory = Path(debugging_directory(tmp_path))
    (directory / "empty").mkdir()
    load: dict[str, object] = {"name": "debugging"}
    folder: dict[str, object] = {**load, "file_path": "references"}
    empty: dict[str, object] = {**load, "file_path": "empty"}
    healthy = tool.call(load)
    empty_result = tool.call(empty)
    old_file, old_folder = directory / "old.md", directory / "gone"
    old_file.touch()
    old_folder.mkdir()
    iterdir = Path.iterdir

    def during_replacement(path: Path) -> Iterator[Path]:
        for entry in iterdir(path):
            if entry == old_file:
                entry.unlink()  # Listed but gone before the file check.
            yield entry
            if entry == old_folder:
                entry.rmdir()  # Queued but gone before traversal.

    with monkeypatch.context() as race:
        race.setattr(Path, "iterdir", during_replacement)
        assert tool.call(load) == healthy

    deny_access(directory / "references")
    recorder = ActivationRecorder()
    partial = tool.call(load, activation_hook=recorder)
    listing = partial["data"]["resource_files"]
    assert "assets/checklist.txt" in listing["files"]
    assert "references/guide.md" not in listing["files"]
    assert '"references"' in listing["guidance"]
    for rendered in (recorder.activations["debugging"], tool_result_text(json.dumps(partial))):
        assert 'skill(name="debugging")' in rendered
    assert 'file_path="references"' in tool.call(folder)["error"]["message"]
    assert tool.call(empty) == empty_result
    deny_access(directory / "assets")
    deny_access(directory / "scripts")
    partial = tool.call(load, activation_hook=recorder, programmatic=True)
    assert partial["data"]["resource_files"]["files"] == []
    assert '"references"' in recorder.activations["debugging"]
    carrier = ChatMessage.tool(tool_call_id="load", name="skill", content=json.dumps(partial))
    assert skill_tool_activation(carrier) == ("debugging", recorder.activations["debugging"])
    missing = tool.call({**load, "file_path": "missing.md"})
    assert '"references"' in missing["error"]["message"]
    monkeypatch.undo()
    assert tool.call(load) == healthy
    assert "references/guide.md" in tool.call(folder)["error"]["message"]


def test_env_requirements_add_environment_access_guidance(tmp_path: Path) -> None:
    write_skill(
        tmp_path / "skills",
        "provider-probe",
        "---\nname: provider-probe\ndescription: Probe provider APIs.\n"
        "metadata:\n  vbot:\n    requirements:\n      all:\n"
        "        - env: OPENAI_API_KEY\n        - env: OPENROUTER_API_KEY\n---\n\n"
        "# Provider Probe\n\nCall the provider API.\n",
    )
    registry = SkillRegistry.load(
        tmp_path / "skills",
        environment={"OPENAI_API_KEY": "available", "OPENROUTER_API_KEY": "available"},
    )

    tool = SkillTool(tmp_path, registry)
    args: dict[str, object] = {"name": "provider-probe"}
    assert "environment_access" not in tool.call(args)["data"]
    ssh = tool.call(
        args, allowed_tools=("skill", "bash"), ssh_directory=SshDirectory("host", "/work")
    )
    assert "env_keys" not in ssh["data"]["environment_access"]
    assert "OPENAI_API_KEY" not in ssh["data"]["environment_access"]
    assert not any(block["type"] == "notice" for block in tool.details(args, ssh))
    result = tool.call(args, allowed_tools=("skill", "bash"))

    assert result["data"]["content"] == "# Provider Probe\n\nCall the provider API."
    # The user sees the instructions and that credentials reach shell commands.
    assert tool.details({"name": "provider-probe"}, result) == [
        {
            "type": "text",
            "label": "content",
            "source": {"from": "result", "path": ["data", "content"]},
        },
        {
            "type": "notice",
            "level": "info",
            "text": "This Skill makes additional environment credentials available to shell "
            "commands.",
        },
    ]
    guidance = result["data"]["environment_access"]
    assert "Loading this Skill makes these additional environment credentials" in guidance
    assert "- `OPENAI_API_KEY`" in guidance
    assert "- `OPENROUTER_API_KEY`" in guidance
    assert f"`env_keys` array of every `{SHELL_MODEL_NAME}` call" in guidance
    assert "<environment_access>" not in guidance


def test_unknown_skill_rescans_once_then_fails(tmp_path: Path) -> None:
    # A name hand-dropped just before the call gets one rescan before the miss is final.
    refreshes: list[None] = []
    tool = SkillTool(
        tmp_path,
        SkillRegistry.load(debugging_skills(tmp_path)),
        lambda: refreshes.append(None),
    )

    result = tool.call({"name": "missing"})

    assert result == tool_failure(
        "skill_not_found", "Skill not found: missing. Available Skills: debugging."
    )
    assert len(refreshes) == 1


def _archived(
    name: str,
    reason: str,
    absorbed_into: str | None = None,
    *,
    holder: str | None = None,
    holder_since: str | None = None,
) -> ArchivedSkill:
    """An archived Skill; without ``holder``, an absorbing Skill still holds it."""
    archived_at = "2026-09-30T08:00:00.000000Z"
    return ArchivedSkill(
        archive_id=f"{name}_0000",
        name=name,
        archived_at=archived_at,
        reason=reason,
        absorbed_into=absorbed_into,
        archived_by="reflection",
        origin="agent",
        description="",
        holder=holder or absorbed_into,
        holder_since=holder_since or (archived_at if absorbed_into else None),
    )


@pytest.mark.parametrize(
    ("archived", "arguments", "expected"),
    [
        pytest.param(
            _archived("debug-notes", "absorbed", "debugging"),
            {"name": "debug-notes"},
            "Skill 'debug-notes' was merged into Skill 'debugging' on 2026-09-30; these are "
            "the instructions of 'debugging'.",
            id="merged-loads-its-target",
        ),
        pytest.param(
            _archived(
                "debug-notes",
                "absorbed",
                "debug-tips",
                holder="debugging",
                holder_since="2026-10-01T09:00:00.000000Z",
            ),
            {"name": "debug-notes"},
            "Skill 'debug-notes' was merged into Skill 'debugging' on 2026-10-01; these are "
            "the instructions of 'debugging'.",
            id="merged-on-loads-the-skill-holding-it-now",
        ),
        pytest.param(
            _archived("debug-notes", "absorbed", "debugging"),
            {"name": "debug-notes", "file_path": "references/guide.md"},
            "Skill 'debug-notes' was merged into Skill 'debugging' on 2026-09-30 and has no "
            "files of its own anymore. Load 'debugging' with skill and read its files instead.",
            id="merged-file-read",
        ),
        pytest.param(
            _archived("old-notes", "deleted"),
            {"name": "old-notes"},
            "Skill 'old-notes' was deleted on 2026-09-30 and cannot be loaded. The user can "
            "restore it in the Skill controls. Call skill without arguments to list the "
            "available Skills.",
            id="deleted",
        ),
        pytest.param(
            _archived("old-notes", "absorbed", "hidden"),
            {"name": "old-notes"},
            "Skill 'old-notes' was merged into Skill 'hidden' on 2026-09-30 and cannot be "
            "loaded. The user can restore it in the Skill controls. Call skill without "
            "arguments to list the available Skills.",
            id="merged-into-a-skill-this-agent-cannot-load",
        ),
    ],
)
def test_archived_names_load_their_merged_skill_or_explain_the_archive(
    tmp_path: Path, archived: ArchivedSkill, arguments: dict[str, object], expected: str
) -> None:
    lookups: list[tuple[str | None, str]] = []

    def resolve(agent_id: str | None, name: str) -> ArchivedSkill | None:
        lookups.append((agent_id, name))
        return archived if name == archived.name else None

    recorder = ActivationRecorder()
    tool = SkillTool(tmp_path, SkillRegistry.load(debugging_skills(tmp_path)), archived=resolve)

    result = tool.call(arguments, activation_hook=recorder)

    if result["ok"]:
        assert (result["data"]["name"], result["data"]["note"]) == ("debugging", expected)
        assert list(recorder.activations) == ["debugging"]
    else:
        assert result == tool_failure("skill_not_found", expected)
        assert recorder.activations == {}
    # Only after a real miss, with the identity Agent whose own home it searches.
    assert lookups == [("coder", archived.name)]
    assert tool.call({"name": "debugging"})["ok"] is True
    assert len(lookups) == 1


def test_package_addresses_follow_merges_only_for_instruction_loads(tmp_path: Path) -> None:
    root = debugging_skills(tmp_path)
    write_skill(root, "notes", "---\nname: notes\ndescription: My notes.\n---\nOriginal.")
    (root / "notes/references").mkdir()
    (root / "notes/references/guide.md").write_text("Original guide.")
    service = SkillAuthoringService()
    tool = SkillTool(
        tmp_path,
        lambda _p, _a: SkillRegistry.load(root),
        archived=lambda _a, name: service.archived_skill(root, name),
    )
    assert tool.call({"name": "notes/SKILL.md"})["data"]["content"] == "Original."
    path = "notes/references/guide.md"
    assert tool.call({"file_path": path})["data"]["content"] == "Original guide."
    service.delete(root, "notes", writer=HUMAN_WRITER, reason="absorbed", absorbed_into="debugging")
    merged = tool.call({"name": "notes"})
    assert merged["data"]["name"] == "debugging"
    for address in ("notes/SKILL.md", ".agents/skills/notes/SKILL.md", r"skills\notes\SKILL.md"):
        assert tool.call({"name": address}) == merged
    refused = tool.call({"name": "notes", "file_path": "references/guide.md"})
    assert refused["error"]["code"] == "skill_not_found"
    recorder = ActivationRecorder()
    for call in (
        {"name": path},
        {"file_path": path},
        {"file_path": "notes/SKILL.md"},
        {"name": "notes/debugging/SKILL.md"},
    ):
        assert tool.call(dict(call), activation_hook=recorder) == refused
    assert not tool.call({"name": "missing/debugging/SKILL.md"}, activation_hook=recorder)["ok"]
    assert not tool.call({"name": "notes/SKILL.md"}, allowed_skills=[], activation_hook=recorder)[
        "ok"
    ]
    assert recorder.activations == {}


@pytest.mark.parametrize(
    ("args", "status"),
    [({"name": "debugging"}, "loaded"), ({"file_path": "debugging/SKILL.md"}, "file_loaded")],
)
def test_rescan_makes_a_newly_dropped_skill_loadable(
    tmp_path: Path, args: dict[str, object], status: str
) -> None:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    state = {"registry": SkillRegistry.load(skills_dir)}

    def refresh() -> None:
        debugging_skills(tmp_path)
        state["registry"] = SkillRegistry.load(skills_dir)

    tool = SkillTool(tmp_path, lambda _project_id, _agent_id: state["registry"], refresh)

    result = tool.call(args)

    assert (result["data"]["name"], result["data"]["status"]) == ("debugging", status)
    if status == "file_loaded":
        assert result["data"]["content"].startswith("---")


def test_registry_is_resolved_per_project_and_only_identity_runs_pass_their_agent(
    tmp_path: Path,
) -> None:
    # A project run's config-agent slug must reach the resolver as None, so a
    # same-named identity Agent's private home never leaks past the project whitelist.
    global_registry = SkillRegistry.load(debugging_skills(tmp_path))
    write_skill(
        tmp_path / "project-skills",
        "proj-skill",
        "---\nname: proj-skill\ndescription: Project scoped.\n---\n\nBody.\n",
    )
    project_registry = SkillRegistry.load(
        tmp_path / "project-skills", origins=[project_skill_origin("vbot")]
    )
    calls: list[tuple[str | None, str | None]] = []

    def resolver(project_id: str | None, identity_agent_id: str | None) -> SkillRegistry:
        calls.append((project_id, identity_agent_id))
        return project_registry if project_id == "vbot" else global_registry

    tool = SkillTool(tmp_path, resolver)

    project_result = tool.call({"name": "proj-skill"}, project_id="vbot")
    identity_result = tool.call({"name": "proj-skill"})

    assert project_result["ok"] is True
    assert identity_result == tool_failure(
        "skill_not_found", "Skill not found: proj-skill. Available Skills: debugging."
    )
    # The identity miss resolves again after its one rescan.
    assert calls == [("vbot", None), (None, "coder"), (None, "coder")]


def test_unavailable_skill_fails_with_missing_requirements(tmp_path: Path) -> None:
    write_skill(
        tmp_path / "skills",
        "openai-helper",
        "---\nname: openai-helper\ndescription: Use OpenAI.\n"
        "metadata:\n  vbot:\n    requirements:\n      env: OPENAI_API_KEY\n---\n\n"
        "# OpenAI Helper\n",
    )
    registry = SkillRegistry.load(tmp_path / "skills", environment={})

    tool = SkillTool(tmp_path, registry)
    for allowed in (("skill",), ("skill", "skill_manage")):
        message = tool.call({"name": "other"}, allowed_tools=allowed)["error"]["message"]
        assert "openai-helper" not in message
        assert ("skill_manage" in message) == ("skill_manage" in allowed)
        with pytest.raises(ToolContractError) as create:
            tool.call(
                {"name": "other", "action": "create", "content": "..."}, allowed_tools=allowed
            )
        assert ("skill_manage" in str(create.value)) == ("skill_manage" in allowed)
    result = tool.call({"name": "openai-helper"})

    assert result["ok"] is False
    assert result["error"]["code"] == "skill_unavailable"
    assert "OPENAI_API_KEY" in result["error"]["message"]


def test_already_active_skill_is_not_loaded_again(tmp_path: Path) -> None:
    tool = debugging_tool(tmp_path)
    result = tool.call({"name": "debugging"}, activation_hook=ActivationRecorder(accept=False))

    assert result["ok"] is True
    assert result["data"] == {
        "name": "debugging",
        "status": "already_active",
        "message": (
            "Skill 'debugging' is already active in this session; "
            "its instructions are already in context."
        ),
    }
    assert tool.details({"name": "debugging"}, result) == [
        {
            "type": "notice",
            "level": "info",
            "text": "The Skill was already active; it was not loaded again.",
        }
    ]
    repeated = tool.call(
        {"name": "debugging"}, activation_hook=ActivationRecorder(accept=False), programmatic=True
    )["data"]
    assert repeated["status"] == "already_active"
    assert repeated["content"] == "# Debugging\n\nInvestigate failures methodically."


@pytest.mark.parametrize(
    ("arguments", "file_path"),
    [
        ({"name": "debugging", "file_path": "references/guide.md"}, "references/guide.md"),
        ({"name": "debugging", "file_path": "scripts/run.py"}, "scripts/run.py"),
        # The absolute script path from the activation's resource list.
        ({"name": "debugging", "file_path": "{directory}/scripts/run.py"}, "scripts/run.py"),
        ({"name": "debugging/references/guide.md"}, "references/guide.md"),
        (
            {"name": "debugging/references/guide.md", "file_path": "debugging/references/guide.md"},
            "references/guide.md",
        ),
        ({"file_path": "debugging/references/guide.md"}, "references/guide.md"),
        (
            {"name": "debugging", "file_path": "debugging/references/guide.md"},
            "references/guide.md",
        ),
        ({"name": "debugging", "file_path": "./references/guide.md"}, "references/guide.md"),
        ({"skill": "debugging", "path": "references\\guide.md"}, "references/guide.md"),
    ],
)
def test_file_reads_return_the_named_file_without_activation(
    tmp_path: Path, arguments: dict[str, str], file_path: str
) -> None:
    tool = debugging_tool(tmp_path)
    directory = debugging_directory(tmp_path)
    recorder = ActivationRecorder()
    call: dict[str, object] = {
        key: value.format(directory=directory) for key, value in arguments.items()
    }

    result = tool.call(call, activation_hook=recorder)

    assert result["data"] == {
        "name": "debugging",
        "status": "file_loaded",
        "file_path": file_path,
        "content": {"references/guide.md": GUIDE, "scripts/run.py": SCRIPT}[file_path],
    }
    assert recorder.activations == {}
    assert directory not in str(result)


_STEPS = "\n".join(f"step {number}" for number in range(1, 2501))
_LONG_LINE = "x" * 60_000 + "END"


def _next_call(content: str) -> dict[str, Any]:
    """The arguments of the call a cut-off page names at its end."""
    call = re.search(r"Continue with skill\((.*)\)\.\]$", content)
    assert call is not None, content[-200:]
    return {key: json.loads(value) for key, value in re.findall(r'(\w+)=("[^"]*"|\d+)', call[1])}


@pytest.mark.parametrize(
    ("first_call", "text", "rest"),
    [
        # A filled-in offset of 0 still loads the Skill from its start.
        ({"name": "long", "offset": 0}, _STEPS, _STEPS.split("step 2000\n")[1]),
        (
            {"name": "long", "file_path": "references/long.md"},
            _STEPS + "\n",
            _STEPS.split("step 2000\n")[1] + "\n",
        ),
        ({"name": "long", "file_path": "references/long.md"}, _LONG_LINE, None),
    ],
    ids=["instructions", "file-lines", "file-long-line"],
)
def test_long_text_arrives_in_pages_that_end_with_the_next_call(
    tmp_path: Path, first_call: dict[str, object], text: str, rest: str | None
) -> None:
    skill_dir = tmp_path / "skills" / "long"
    (skill_dir / "references").mkdir(parents=True)
    instructions = text if "file_path" not in first_call else "Read references/long.md."
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: long\ndescription: Long text.\n---\n\n{instructions}\n", encoding="utf-8"
    )
    (skill_dir / "references" / "long.md").write_text(text, encoding="utf-8", newline="")
    tool = SkillTool(tmp_path, SkillRegistry.load(tmp_path / "skills"))
    if "offset" in first_call:
        bounded_calls: tuple[dict[str, object], ...] = (
            {"name": "long", "limit": "2"},
            {"name": "long", "offset": 1, "file_path": "SKILL.md", "limit": 2},
            {"name": "long", "offset": "2", "limit": 2},
        )
        for args in bounded_calls:
            bounded = tool.call(args)["data"]
            assert _next_call(bounded["content"])["limit"] == 2
            assert _next_call(bounded["content"])["offset"] == (
                "4" if args.get("offset") == "2" else "3"
            )
        beyond = tool.call({"name": "long", "offset": "2:15"})["data"]
        assert "step 15\n" in beyond["content"] and "step 16\n" not in beyond["content"]
        capped = tool.call({"name": "long", "offset": "2:2400"})["data"]
        assert _next_call(capped["content"])["offset"] == "2002"
    first_recorder = ActivationRecorder()

    first = tool.call(first_call, activation_hook=first_recorder)["data"]

    content = first["content"]
    assert len(content.encode("utf-8")) <= 51 * 1024
    if "file_path" in first_call:
        assert first["status"] == "file_loaded"
        assert first_recorder.activations == {}
    else:
        # The loaded instructions say up front that they continue.
        assert first["status"] == "loaded"
        assert content.startswith(f"{SKILL_PARTIAL_INSTRUCTIONS_NOTE}\n\nstep 1\n")
        assert "step 2000\n" in first_recorder.activations["long"]
        assert "step 2001" not in first_recorder.activations["long"]
    next_call = _next_call(content)
    [definition] = tool.tools.provider_definitions(["skill"])
    Draft202012Validator(definition["parameters"]).validate(next_call)
    assert {key: value for key, value in next_call.items() if key != "offset"} == {
        key: value for key, value in first_call.items() if key != "offset"
    }
    later_recorder = ActivationRecorder()

    later = tool.call(next_call, activation_hook=later_recorder)["data"]

    assert later["status"] == ("file_loaded" if "file_path" in first_call else "continued")
    assert later_recorder.activations == {}
    if rest is not None:
        assert later["content"] == rest
    else:
        assert later["content"].endswith("END")
        assert "END" not in content

    # The script receives the requested text. The Session gets the same
    # bounded activation as a direct call, with the same continuation.
    script_recorder = ActivationRecorder()
    full = tool.call(first_call, activation_hook=script_recorder, programmatic=True)["data"]
    assert full["content"] == text
    assert script_recorder.activations == first_recorder.activations
    selected = tool.call({**first_call, "offset": "1:2", "limit": 1}, programmatic=True)["data"]
    assert selected["content"] == text.splitlines(keepends=True)[0][1:]


def test_programmatic_skill_over_the_wire_limit_does_not_activate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = debugging_tool(tmp_path)
    recorder = ActivationRecorder()
    monkeypatch.setattr(bridge, "MAX_RESPONSE_BYTES", 100)
    result = tool.call({"name": "debugging"}, activation_hook=recorder, programmatic=True)
    assert result["error"]["code"] == "code_result_too_large"
    assert recorder.activations == {}


@pytest.mark.parametrize(
    "arguments",
    [
        {"name": "Debugging"},
        {"name": "debugging", "file_path": "  ", "offset": None},
        {"name": "debugging", "file_path": "./", "offset": "none"},
        {"name": "debugging", "offset": ""},
        {"name": "/debugging"},
        {"name": "$debugging"},
        {"name": "debugging/SKILL.md"},
        {"name": "skills/debugging"},
        {"skill": "debugging"},
        {"command": "/debugging"},
    ],
)
def test_skill_names_differing_only_in_form_load_the_skill(
    tmp_path: Path, arguments: dict[str, object]
) -> None:
    result = debugging_tool(tmp_path).call(arguments)

    assert (result["data"]["name"], result["data"]["status"]) == ("debugging", "loaded")
    assert "note" not in result["data"]


def test_skill_arguments_from_another_harness_are_noted(tmp_path: Path) -> None:
    result = debugging_tool(tmp_path).call({"skill": "debugging", "args": "the flaky test"})

    assert result["data"]["status"] == "loaded"
    assert result["data"]["note"] == (
        "Skills take no arguments; apply the loaded instructions to them yourself."
    )


def test_a_skill_named_skills_does_not_shadow_relative_package_addresses(tmp_path: Path) -> None:
    root = debugging_skills(tmp_path)
    write_skill(root, "skills", "---\nname: skills\ndescription: Skill writing.\n---\nGuide.")
    tool = SkillTool(tmp_path, SkillRegistry.load(root))
    for name in (
        "skills/debugging",
        ".agents/skills/debugging",
        "SKILLS/debugging",
        ".agents/Skills/debugging",
    ):
        recorder = ActivationRecorder()
        result = tool.call({"name": name}, activation_hook=recorder)
        assert result["ok"] and list(recorder.activations) == ["debugging"]
    for name in ("skills", "skills/SKILL.md"):
        assert tool.call({"name": name})["data"]["content"] == "Guide."
    for read in (
        tool.call({"name": "skills", "file_path": "SKILL.md"}),
        tool.call({"file_path": "skills/SKILL.md"}),
    ):
        assert read["data"]["status"] == "file_loaded"
        assert "name: skills" in read["data"]["content"]


def test_contradictory_skill_addresses_are_refused(tmp_path: Path) -> None:
    tool = debugging_tool(tmp_path)

    with pytest.raises(ToolContractError, match="Conflicting values for name"):
        tool.call({"name": "debugging", "skill": "other"})
    result = tool.call(
        {"name": "debugging/references/guide.md", "file_path": "assets/checklist.txt"}
    )

    assert result == tool_failure(
        "invalid_arguments",
        "name points to file 'references/guide.md' but file_path is 'assets/checklist.txt'; "
        'call skill with name "debugging" and the one file_path you mean.',
    )


@pytest.mark.parametrize(
    ("arguments", "allowed_skills", "code"),
    [
        ({"offset": 2}, None, "invalid_arguments"),
        (
            {"file_path": "references/guide.md"},
            None,
            "invalid_arguments",
        ),
        (
            {"name": "debugging", "file_path": "references/missing.md"},
            None,
            "skill_read_error",
        ),
        (
            {"name": "cdebugging"},
            None,
            "skill_not_found",
        ),
        (
            {"name": "debug"},
            None,
            "skill_not_found",
        ),
        (
            {"name": "zzz"},
            None,
            "skill_not_found",
        ),
        # Disallowed Skills are neither resolved nor suggested.
        (
            {"name": "Debugging"},
            [],
            "skill_not_found",
        ),
        ({"name": "debugging"}, [], "skill_not_found"),
    ],
)
def test_failed_lookups_explain_the_miss_without_activation(
    tmp_path: Path,
    arguments: dict[str, object],
    allowed_skills: list[str] | None,
    code: str,
) -> None:
    recorder = ActivationRecorder()

    result = debugging_tool(tmp_path).call(
        arguments, activation_hook=recorder, allowed_skills=allowed_skills
    )

    assert result["ok"] is False
    assert result["error"]["code"] == code
    assert recorder.activations == {}


def test_missing_file_suggests_a_readable_path_without_reading_it(tmp_path: Path) -> None:
    tool = debugging_tool(tmp_path)
    recorder = ActivationRecorder()

    (Path(debugging_directory(tmp_path)) / "references/guide.md").write_text(
        "one\ntwo\nthree\n", encoding="utf-8"
    )
    addresses: list[dict[str, object]] = [
        {"name": "debugging", "file_path": "references/guid.md"},
        {"name": "debuggin", "file_path": "references/guide.md"},
        {"name": "debuggin/references/guide.md"},
    ]
    for address in addresses:
        result = tool.call({**address, "offset": 2, "limit": 1}, activation_hook=recorder)
        assert not result["ok"]
        assert recorder.activations == {}
        assert GUIDE not in result["error"]["message"]
        corrected = re.search(r"\bskill\((.*?)\)", result["error"]["message"])
        assert corrected
        args = {
            key: json.loads(value)
            for key, value in re.findall(r'(\w+)=("[^"]*"|\d+)', corrected[1])
        }
        fixed = tool.call(args, activation_hook=recorder)
        assert fixed["data"]["content"].startswith("two\n")
        assert "three" not in fixed["data"]["content"]
        assert recorder.activations == {}

    listing = tool.call({"name": "debugging", "file_path": "references"})["error"]["message"]
    assert "directory" in listing and "references/guide.md" in listing
    assert "scripts/run.py" not in listing
    asset = Path(debugging_directory(tmp_path)) / "assets/diagram.png"
    asset.write_bytes(b"\x89PNG\r\n\x1a\n")
    binary = tool.call({"name": "debugging", "file_path": "assets/diagra.png"})
    assert asset.as_posix() in binary["error"]["message"]
    assert "skill(" not in binary["error"]["message"]
    missing = tool.call({"name": "debugging", "file_path": "references/access.md"})["error"][
        "message"
    ]
    assert "skill(" not in missing and "references/guide.md" in missing
    write_skill(tmp_path / "empty", "solo", "---\nname: solo\ndescription: Solo.\n---\nGuide.")
    solo = SkillTool(tmp_path, SkillRegistry.load(tmp_path / "empty"))
    missing = solo.call({"name": "solo", "file_path": "references/skills.md"})["error"]["message"]
    assert "SKILL.md" in missing and "file_path" not in missing


@pytest.mark.parametrize("mode", ["load", "continue", "file"])
@pytest.mark.parametrize("fault", ["permission", "encoding", "io", "locked"])
def test_unreadable_skill_text_fails_without_raw_host_errors_or_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deny_access, mode: str, fault: str
) -> None:
    tool = debugging_tool(tmp_path)
    relative = "references/guide.md" if mode == "file" else "SKILL.md"
    target = Path(debugging_directory(tmp_path)) / relative
    arguments: dict[str, object] = {"name": "debugging"}
    if mode == "file":
        arguments["file_path"] = relative
    elif mode == "continue":
        arguments["offset"] = 2
    recorder = ActivationRecorder()
    if fault == "permission":
        deny_access(target)
    elif fault == "encoding":
        target.write_bytes(b"\xff")
    else:
        original = Path.read_text
        error = OSError("PRIVATE-HOST-DIAGNOSTIC")
        if fault == "locked":
            monkeypatch.setattr(error, "winerror", 32, raising=False)

        def fail_read(path: Path, *args, **kwargs) -> str:
            if path == target:
                raise error
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fail_read)

    result = tool.call(arguments, activation_hook=recorder)

    assert result["ok"] is False
    assert result["error"]["code"] == "skill_read_error"
    message = result["error"]["message"]
    assert relative in message
    assert "PRIVATE-HOST-DIAGNOSTIC" not in message
    assert "codec can't decode" not in message
    assert "file not found" not in message
    assert recorder.activations == {}


def test_names_matching_several_skills_in_form_are_not_guessed(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    for directory, name in (("one", "deploy-app"), ("two", "deploy_app")):
        write_skill(root, directory, f"---\nname: {name}\ndescription: Deploy.\n---\n\nBody.\n")

    result = SkillTool(tmp_path, SkillRegistry.load(root)).call({"name": "Deploy-App"})

    assert result == tool_failure(
        "skill_not_found",
        'Skill not found: Deploy-App. Did you mean one of: "deploy-app", "deploy_app"?',
    )


def test_absolute_skill_address_uses_the_registered_package(tmp_path: Path) -> None:
    root = debugging_skills(tmp_path / "project")
    write_skill(root, "other-folder", "---\nname: project\ndescription: Project.\n---\nProject.")
    tool = SkillTool(tmp_path, SkillRegistry.load(root))
    result = tool.call({"file_path": (root / "debugging" / "SKILL.md").as_posix()})
    assert result["data"]["name"] == "debugging"
    assert result["data"]["status"] == "file_loaded"
    assert result["data"]["content"].startswith("---")
    unregistered = tmp_path / "another" / "debugging" / "SKILL.md"
    assert not tool.call({"file_path": unregistered.as_posix()})["ok"]


@pytest.mark.parametrize(
    "relative",
    [
        "../outside",
        "/absolute",
        "references/../../outside",
        "C:/outside",
        ".vbot-install.json",
        ".git/config",
        "templates/NUL.txt",
    ],
)
def test_file_reads_stay_inside_the_package_and_skip_internal_files(
    tmp_path: Path, relative: str
) -> None:
    result = debugging_tool(tmp_path).call({"name": "debugging", "file_path": relative})

    assert result["ok"] is False


def test_skill_document_removed_after_loading_is_a_read_error(tmp_path: Path) -> None:
    skills_dir = debugging_skills(tmp_path)
    tool = SkillTool(tmp_path, SkillRegistry.load(skills_dir))
    (skills_dir / "debugging" / "SKILL.md").unlink()

    result = tool.call({"name": "debugging"})

    assert (result["ok"], result["error"]["code"]) == (False, "skill_read_error")


@pytest.mark.parametrize("arguments", [{}, {"name": "  "}])
def test_call_without_a_name_lists_the_live_grouped_catalog(
    tmp_path: Path, arguments: dict[str, object]
) -> None:
    write_skill(tmp_path / "agent", "mine", "---\nname: mine\ndescription: Mine.\n---\n\nBody.\n")
    registry = SkillRegistry.load(
        tmp_path / "agent", extra_dirs=[debugging_skills(tmp_path)], origins=["agent", "global"]
    )
    tool = SkillTool(tmp_path, registry)

    result = tool.call(arguments)

    # Same groups, order and labels as the System Prompt catalog.
    assert result["data"] == {
        "count": 2,
        "content": (
            "Your global skills:\n- debugging: Debug failures.\nYour own skills:\n- mine: Mine."
        ),
    }
    display = tool.tools.display_for_call(SKILL_TOOL_NAME, arguments, result=result)
    assert display["facts"] == [{"kind": "count", "value": 2, "unit": "results", "at_least": False}]


_BACKGROUND_LIST = (
    "Your global skills:\n- debugging: Debugging.\nYour own skills:\n- mine: Mine.\n"
    "- pinned: Pinned. (read-only here: pinned by the user)\n- unreadable: "
    "Unreadable. (read-only here: its history cannot be read)"
)
_BACKGROUND_NOTES = {
    "pinned": "Skill 'pinned' is read-only here: pinned by the user. Do not change "
    "it; name a needed change in your reply.",
    "debugging": "Skill 'debugging' is read-only here. Do not change it; name a "
    "needed change in your reply.",
}


# A Librarian Session (``skill_agent_id``) works on its Agent's Skills like a pass,
# also in a Run of the user.
@pytest.mark.parametrize(
    ("run_kind", "skill_agent_id", "listed", "notes"),
    [
        pytest.param(
            RunKind.SKILL_REFLECTION, None, _BACKGROUND_LIST, _BACKGROUND_NOTES, id="background"
        ),
        pytest.param(
            RunKind.USER, "subject", _BACKGROUND_LIST, _BACKGROUND_NOTES, id="librarian-session"
        ),
        pytest.param(
            RunKind.USER,
            None,
            "Your global skills:\n- debugging: Debugging.\nYour own skills:\n- mine: Mine.\n"
            "- pinned: Pinned.\n- unreadable: Unreadable.",
            {},
            id="attended",
        ),
    ],
)
def test_background_runs_see_which_skills_they_cannot_change(
    tmp_path: Path,
    run_kind: RunKind,
    skill_agent_id: str | None,
    listed: str,
    notes: dict[str, str],
) -> None:
    for root, name in (
        ("agent", "mine"),
        ("agent", "pinned"),
        ("agent", "unreadable"),
        ("global", "debugging"),
    ):
        write_skill(
            tmp_path / root,
            name,
            f"---\nname: {name}\ndescription: {name.title()}.\n---\n\nBody.\n",
        )
    asked: list[tuple[str, list[str]]] = []

    def protection(agent_id: str, names: list[str]) -> dict[str, str]:
        asked.append((agent_id, names))
        return {"pinned": "pinned", "unreadable": "unknown"}

    registry = SkillRegistry.load(
        tmp_path / "agent", extra_dirs=[tmp_path / "global"], origins=["agent", "global"]
    )
    owners: set[str | None] = set()

    def resolve(_project_id: str | None, agent_id: str | None) -> SkillRegistry:
        owners.add(agent_id)
        return registry

    tool = SkillTool(tmp_path, resolve, protection=protection)

    result = tool.call({}, run_kind=run_kind, skill_agent_id=skill_agent_id)
    # A load opens with the note, so a Run that skips the list still learns it
    # before writing; a Skill it can change loads without one.
    loads = {
        name: tool.call({"name": name}, run_kind=run_kind, skill_agent_id=skill_agent_id)["data"]
        for name in ("mine", "pinned", "debugging")
    }
    owner = skill_agent_id or "coder"

    assert result["data"]["content"] == listed
    assert {name: data["note"] for name, data in loads.items() if "note" in data} == notes
    assert all(
        list(data).index("note") < list(data).index("content")
        for data in loads.values()
        if "note" in data
    )
    assert owners == {owner}
    assert asked[:1] == ([(owner, ["mine", "pinned", "unreadable"])] if notes else [])


def test_agent_own_skill_loads_despite_an_empty_allowlist(tmp_path: Path) -> None:
    write_skill(
        tmp_path / "agent-skills",
        "private",
        "---\nname: private\ndescription: Agent only.\n---\n\nSecret steps.\n",
    )
    registry = SkillRegistry.load(tmp_path / "agent-skills", always_allowed=frozenset({"private"}))

    result = SkillTool(tmp_path, registry).call({"name": "private"}, allowed_skills=[])

    assert result["data"]["name"] == "private"


@pytest.mark.parametrize("name", ["Daily Review", "my.skill", "ümlaut", "long-" * 20])
def test_loaded_nontriggerable_name_is_addressable_through_dispatch(
    tmp_path: Path, name: str
) -> None:
    package = tmp_path / "skills" / "package"
    write_skill(
        package.parent,
        "package",
        f"---\nname: {name}\ndescription: A test Skill.\n---\nUse the sentinel procedure.",
    )
    (package / "reference.txt").write_text("Reference sentinel", encoding="utf-8")
    tool = SkillTool(tmp_path, SkillRegistry.load(package.parent))

    activated = tool.call({"name": name})
    reference = tool.call({"name": name, "file_path": "reference.txt"})
    denied = tool.call({"name": name}, allowed_skills=[])

    assert activated["data"]["name"] == name
    assert activated["data"]["content"] == "Use the sentinel procedure."
    assert reference["data"]["content"] == "Reference sentinel"
    assert denied["ok"] is False


def test_installed_package_exposes_nonconventional_resources(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "templates").mkdir(parents=True)
    (source / "SKILL.md").write_text(
        "---\nname: imported\ndescription: Imported guide\n---\n"
        "Read GUIDE.md and templates/example.md.\n"
    )
    resources = {
        "GUIDE.md": "The complete guide.",
        "'GUIDE.md'": "Literal apostrophes.",
        "`GUIDE.md`": "Literal backticks.",
        "Jonny's GUIDE.md": "An internal apostrophe.",
        "templates/example.md": "Example text.",
    }
    for relative, text in resources.items():
        (source / relative).write_text(text)
    SkillAuthoringService().install(tmp_path / "skills", str(source))
    tool = SkillTool(tmp_path, SkillRegistry.load(tmp_path / "skills"))

    for programmatic in (False, True):
        activated = tool.call({"name": "imported"}, programmatic=programmatic)
        files = activated["data"]["resource_files"]["files"]
        assert files == sorted(resources)
        for relative in files:
            data = tool.call(
                {"name": "imported", "file_path": relative}, programmatic=programmatic
            )["data"]
            assert data["status"] == "file_loaded"
            assert (data["file_path"], data["content"]) == (relative, resources[relative])
    copied = tool.call({"name": "imported", "file_path": "'templates/example.md'"})
    assert copied["data"]["file_path"] == "templates/example.md"


@pytest.mark.parametrize("resource_directory", [None, "/srv/app/.agents/skills/deploy"])
def test_load_skill_content_resolves_base_dir_and_lists_package_files(
    tmp_path: Path, resource_directory: str | None
) -> None:
    skill_dir = tmp_path / "skills" / "deploy"
    files = [
        "scripts/ship.py",
        "scripts/nested/helper.py",
        "scripts/__pycache__/ship.pyc",
        "references/guide.md",
        "assets/template.html",
        "notes/guide.md",
    ]
    for relative in files:
        (skill_dir / relative).parent.mkdir(parents=True, exist_ok=True)
        (skill_dir / relative).write_text("", encoding="utf-8")
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        "---\nname: deploy\ndescription: Ship it.\n---\n\n"
        "Run `python {baseDir}/scripts/ship.py` to deploy.\n",
        encoding="utf-8",
    )

    result = load_skill_content("deploy", skill_file, resource_directory=resource_directory)

    directory = resource_directory or skill_dir.resolve().as_posix()
    assert result["content"] == f"Run `python {directory}/scripts/ship.py` to deploy."
    assert result["resource_files"]["files"] == [
        f"{directory}/scripts/nested/helper.py",
        f"{directory}/scripts/ship.py",
        "references/guide.md",
        "assets/template.html",
        "notes/guide.md",
    ]
    if resource_directory:
        from core.tools._skill_reading import load_skill_file

        windows_path = (resource_directory + "/references/guide.md").replace("/", "\\")
        assert (
            load_skill_file(
                "deploy", skill_file, windows_path, resource_directory=resource_directory
            )["file_path"]
            == "references/guide.md"
        )


def test_load_skill_content_keeps_the_wrapper_out_of_the_content(tmp_path: Path) -> None:
    # Without front matter the whole document is the instructions.
    skill_file = tmp_path / "skills" / "unsafe" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("# Deploy\n\nRun the deploy steps.\n", encoding="utf-8")

    result: dict[str, Any] = load_skill_content('bad" name><tag', skill_file)

    assert result["content"] == "# Deploy\n\nRun the deploy steps."
    assert "resource_files" not in result
    assert "environment_access" not in result
    assert result["activation_content"] == (
        '<skill_content name="bad&quot; name&gt;&lt;tag">\n'
        "# Deploy\n\nRun the deploy steps.\n</skill_content>"
    )

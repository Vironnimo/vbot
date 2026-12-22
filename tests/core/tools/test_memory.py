"""The built-in memory Tool, dispatched through the production executor."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.memory import MemoryService
from core.memory import _files as memory_files
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.projects import ProjectStore
from core.runs import RunKind
from core.tools.memory import MEMORY_TOOL_NAME, register_memory_tool
from core.tools.tools import (
    ToolCall,
    ToolContext,
    ToolExecutionConfig,
    ToolExecutor,
    ToolRegistry,
    is_tool_result_envelope,
)

JsonObject = dict[str, Any]

AGENT = (
    "- Project Atlas uses pytest with xdist.\n"
    "- The staging host is reachable only over the VPN.\n"
    "- Deploys run from the release branch.\n"
)
USER = "- User prefers concise answers.\n- User's name is Sam.\n"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "MEMORY.md").write_bytes(AGENT.encode("utf-8"))
    (root / "USER.md").write_bytes(USER.encode("utf-8"))
    return root


def files(workspace: Path) -> tuple[str, str]:
    return (
        (workspace / "MEMORY.md").read_bytes().decode("utf-8"),
        (workspace / "USER.md").read_bytes().decode("utf-8"),
    )


def memory_registry() -> ToolRegistry:
    registry = ToolRegistry()
    register_memory_tool(registry, MemoryService())
    return registry


def run(
    workspace: Path,
    *calls: JsonObject,
    registry: ToolRegistry | None = None,
    run_id: str = "run-1",
    **context_fields: Any,
) -> list[JsonObject]:
    """Dispatch calls as one Assistant turn through the production executor."""
    registry = registry or memory_registry()
    config = ToolExecutionConfig(
        agent_id=context_fields.pop("agent_id", "main"),
        session_id="session-1",
        run_id=run_id,
        workspace=workspace,
        data_root=workspace.parent,
        vbot_root=workspace.parent,
        allowed_tools=[MEMORY_TOOL_NAME],
        permissions=context_fields.pop("permissions", PermissionBoundary.UNRESTRICTED),
        **context_fields,
    )
    tool_calls = [
        ToolCall(id=f"call-{index}", name=MEMORY_TOOL_NAME, arguments=arguments)
        for index, arguments in enumerate(calls)
    ]
    results = asyncio.run(ToolExecutor(registry).execute_many(tool_calls, config))
    assert all(is_tool_result_envelope(result) for result in results)
    return results


def one(workspace: Path, arguments: JsonObject) -> JsonObject:
    return run(workspace, arguments)[0]


def content(result: JsonObject) -> str:
    assert result["ok"] is True, result
    return str(result["data"]["content"])


def listed_entries(text: str) -> list[str]:
    return [json.loads(line[2:]) for line in text.splitlines() if line.startswith("- ")]


def failure(result: JsonObject, code: str) -> str:
    assert result["ok"] is False, result
    assert result["error"]["code"] == code, result
    assert "retryable" not in result["error"] or result["error"]["retryable"] is False
    return str(result["error"]["message"])


def test_registration_offers_text_addressing_and_orders_calls() -> None:
    registry = memory_registry()

    tool = registry.get(MEMORY_TOOL_NAME)
    definition = registry.provider_definitions([MEMORY_TOOL_NAME])[0]
    parameters = definition["parameters"]

    assert tool.parallel_safe is False
    assert set(parameters["properties"]) == {"action", "scope", "project_id", "content", "old_text"}
    assert parameters["required"] == ["action"]
    assert "entry_id" not in str(definition)
    assert all(
        schema.get("description")
        for name, schema in parameters["properties"].items()
        if name != "project_id"
    )
    assert parameters["properties"]["scope"]["enum"] == ["user", "agent", "project"]
    added = registry.display_for_call(
        MEMORY_TOOL_NAME,
        {"action": "add", "scope": "user", "content": "private"},
        result={"ok": True, "data": {"content": "Added"}, "error": None, "artifacts": []},
    )
    assert added["facts"] == []
    assert "private" not in str(added)


def test_list_renders_scopes_like_the_memory_block(workspace: Path) -> None:
    both = one(workspace, {"action": "list"})
    agent = one(workspace, {"action": "list", "scope": "agent"})

    assert "# Agent Memory (121/4000 chars used)" in content(both)
    assert "# User Profile (48/3000 chars used)" in content(both)
    assert listed_entries(content(both)) == [line[2:] for line in (AGENT + USER).splitlines()]
    assert set(both["data"]) == {"content"}
    assert listed_entries(content(agent)) == [line[2:] for line in AGENT.splitlines()]
    agent_only, wrong_scope, no_match, missing = run(
        workspace,
        {"action": "list", "scope": "both"},
        {"action": "add", "scope": "user", "content": "Personal preference."},
        {"action": "remove", "old_text": "Sam"},
        {"action": "add", "content": "Personal preference."},
        memory_prompt_mode="agent",
    )
    assert content(agent_only) == content(agent)
    assert '"agent"' in failure(wrong_scope, "memory_unavailable")
    assert "# User Profile" not in failure(no_match, "memory_no_match")
    assert '"user"' not in failure(missing, "invalid_arguments")
    assert files(workspace) == (AGENT, USER)


def test_personal_memory_works_under_file_denies(workspace: Path) -> None:
    rules = normalize_permission_rules(
        {"deny": ["Read({workspace}/USER.md)", "Edit({workspace}/MEMORY.md)"]}
    )
    context = BoundaryContext(
        workdir=workspace,
        home=workspace.parent,
        data_dir=workspace.parent / "data",
        workspace=workspace,
    )
    listed, added, removed = run(
        workspace,
        {"action": "list"},
        {"action": "add", "scope": "user", "content": "New preference."},
        {"action": "remove", "old_text": "Project Atlas"},
        permissions=PermissionBoundary.build(rules, context),
    )

    assert listed_entries(content(listed)) == [line[2:] for line in (AGENT + USER).splitlines()]
    assert added["ok"] and removed["ok"]
    assert files(workspace) == (AGENT.split("\n", 1)[1], USER + "- New preference.\n")


def test_project_memory_is_shared_and_keeps_personal_memory_separate(workspace: Path) -> None:
    projects = ProjectStore(workspace.parent / "data")
    projects.create("atlas", "Atlas", workspace.parent)
    service = MemoryService(project_history_root=projects.data_dir / "projects")
    registry = ToolRegistry()
    register_memory_tool(registry, service, projects)
    fields: JsonObject = {
        "working_project_id": "atlas",
        "project_memory_enabled": True,
        "permissions": PermissionBoundary.build(
            normalize_permission_rules({"write": "work_area"}),
            BoundaryContext(
                workdir=workspace.parent,
                home=workspace.parent,
                data_dir=projects.data_dir,
                workspace=workspace,
            ),
        ),
    }

    added = run(
        workspace,
        {"action": "add", "scope": "project", "content": "Review changes before deployment."},
        registry=registry,
        **fields,
    )[0]
    listed, replaced, removed = run(
        workspace,
        {"action": "list", "scope": "project"},
        {
            "action": "replace",
            "scope": "project",
            "old_text": "before deployment",
            "content": "User approval is required before deployment.",
        },
        {"action": "remove", "scope": "project", "old_text": "User approval"},
        registry=registry,
        agent_id="reviewer",
        **fields,
    )

    assert added["ok"] is True
    assert listed["data"]["project_id"] == "atlas"
    assert listed_entries(content(listed)) == ["Review changes before deployment."]
    assert replaced["ok"] is True
    assert removed["ok"] is True
    assert service.list_entries(projects.memory_workspace("atlas"), "project") == []
    assert files(workspace) == (AGENT, USER)


@pytest.mark.parametrize("agent_enabled", [False, True])
@pytest.mark.parametrize("project_enabled", [False, True])
def test_project_memory_requires_both_switches(
    workspace: Path, agent_enabled: bool, project_enabled: bool
) -> None:
    projects = ProjectStore(workspace.parent / "data")
    projects.create("atlas", "Atlas", workspace.parent)
    projects.update("atlas", memory_enabled=project_enabled)
    registry = ToolRegistry()
    service = MemoryService()
    register_memory_tool(registry, service, projects)

    result = run(
        workspace,
        {"action": "add", "scope": "project", "content": "Keep release approval explicit."},
        registry=registry,
        working_project_id="atlas",
        project_memory_enabled=agent_enabled,
    )[0]

    enabled = agent_enabled and project_enabled
    assert result["ok"] is enabled
    assert bool(service.list_entries(projects.memory_workspace("atlas"), "project")) is enabled
    if not enabled:
        failure(result, "memory_unavailable")
    assert files(workspace) == (AGENT, USER)


def test_project_target_is_explicit_when_loaded_and_working_projects_differ(
    workspace: Path,
) -> None:
    projects = ProjectStore(workspace.parent / "data")
    for project_id in ("atlas", "other", "unloaded"):
        repo = workspace.parent / project_id
        repo.mkdir()
        projects.create(project_id, project_id, repo)
    registry = ToolRegistry()
    service = MemoryService()
    register_memory_tool(registry, service, projects)
    add = {"action": "add", "scope": "project", "content": "Keep release approval explicit."}

    ambiguous, foreign, chosen, incomplete = run(
        workspace,
        add,
        {**add, "project_id": "unloaded"},
        {"action": "add", "projectName": " other ", "content": add["content"]},
        {
            "action": "replace",
            "scope": "project",
            "project_id": "other",
            "old_text": "Keep release",
        },
        registry=registry,
        working_project_id="atlas",
        skill_project_id="other",
        project_memory_enabled=True,
    )

    failure(ambiguous, "memory_project_ambiguous")
    assert "atlas, other" in failure(foreign, "memory_project_unavailable")
    assert chosen["ok"] is True
    assert chosen["data"]["project_id"] == "other"
    assert '"project_id": "other"' in failure(incomplete, "invalid_arguments")
    assert service.list_entries(projects.memory_workspace("atlas"), "project") == []
    assert service.list_entries(projects.memory_workspace("unloaded"), "project") == []
    assert [
        entry.content
        for entry in service.list_entries(projects.memory_workspace("other"), "project")
    ] == [add["content"]]


def test_project_only_agent_never_reads_or_writes_personal_files(workspace: Path) -> None:
    projects = ProjectStore(workspace.parent / "data")
    projects.create("atlas", "Atlas", workspace.parent)
    registry = ToolRegistry()
    service = MemoryService()
    register_memory_tool(registry, service, projects)

    omitted, personal, shared, all_scopes = run(
        workspace,
        {"action": "list"},
        {"action": "add", "scope": "agent", "content": "Must not be written."},
        {"action": "add", "scope": "project", "content": "Keep release approval explicit."},
        {"action": "list", "scope": "all"},
        registry=registry,
        working_project_id="atlas",
        project_memory_enabled=True,
        memory_prompt_mode="off",
    )

    failure(omitted, "memory_unavailable")
    failure(personal, "memory_unavailable")
    assert shared["ok"] is True
    assert listed_entries(content(all_scopes)) == ["Keep release approval explicit."]
    assert files(workspace) == (AGENT, USER)
    error = run(
        workspace,
        {"action": "list"},
        registry=registry,
        memory_prompt_mode="off",
        project_memory_enabled=True,
    )[0]
    assert "No Project Context" in failure(error, "memory_unavailable")
    missing, conflict, empty_id, literal_id, all_scopes = run(
        workspace,
        {"action": "add", "content": "Fact."},
        {"action": "add", "scope": "user", "project_id": "atlas", "content": "Fact."},
        {"action": "list", "scope": "project", "project_id": "  "},
        {"action": "list", "scope": "project", "project_id": "none"},
        {"action": "list", "scope": "all"},
        registry=registry,
        working_project_id="atlas",
        project_memory_enabled=True,
    )
    assert '"project"' in failure(missing, "invalid_arguments")
    assert "atlas" in failure(conflict, "invalid_arguments")
    assert empty_id["data"]["project_id"] == "atlas" and "atlas" not in content(empty_id)
    assert "none" in failure(literal_id, "memory_project_unavailable")
    assert "project" in failure(all_scopes, "invalid_arguments")


def test_add_confirms_compactly_and_writes_lf(workspace: Path) -> None:
    result = one(workspace, {"action": "add", "scope": "user", "content": "User works in UTC+2."})

    assert "68/3000" in content(result)
    assert set(result["data"]) == {"content"}
    assert files(workspace) == (AGENT, USER + "- User works in UTC+2.\n")


def test_duplicate_add_changes_nothing(workspace: Path) -> None:
    result = one(
        workspace, {"action": "add", "scope": "user", "content": "User  prefers concise answers."}
    )

    assert "nothing changed" in content(result)
    assert files(workspace) == (AGENT, USER)


def test_unpaired_unicode_is_refused_without_affecting_valid_unicode(workspace: Path) -> None:
    result = one(workspace, {"action": "add", "scope": "user", "content": "\ud800"})
    failure(result, "invalid_arguments")
    assert files(workspace) == (AGENT, USER)

    result = one(workspace, {"action": "add", "scope": "user", "content": "Uses 😀 as a code."})
    assert result["ok"] is True
    assert files(workspace) == (AGENT, USER + "- Uses 😀 as a code.\n")


def test_storage_errors_report_whether_a_change_can_be_confirmed(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (workspace / "MEMORY.md").write_bytes(b"- \xff\n")
    error = failure(one(workspace, {"action": "list"}), "memory_error")
    assert "UTF-8" in error and str(workspace) not in error
    original_write = memory_files.atomic_write_bytes

    def write_then_fail(path: Path, data: bytes) -> None:
        original_write(path, data)
        raise OSError("host-specific error")

    monkeypatch.setattr(memory_files, "atomic_write_bytes", write_then_fail)
    error = failure(
        one(workspace, {"action": "add", "scope": "user", "content": "New."}), "memory_error"
    )
    assert "list" in error and "Nothing was changed" not in error
    assert "host-specific" not in error
    assert (workspace / "USER.md").read_bytes() == (USER + "- New.\n").encode()


def test_replace_and_remove_address_entries_by_text(workspace: Path) -> None:
    replaced, removed = run(
        workspace,
        {
            "action": "replace",
            "scope": "agent",
            "old_text": "staging host",
            "content": "The staging host needs VPN and an SSH key.",
        },
        {"action": "remove", "scope": "agent", "old_text": "Deploys run from the release branch."},
    )

    assert "115/4000" in content(
        replaced
    ) and '"The staging host is reachable only over the VPN."' in content(replaced)
    assert "79/4000" in content(removed) and '"Deploys run from the release branch."' in content(
        removed
    )
    assert files(workspace) == (
        "- Project Atlas uses pytest with xdist.\n- The staging host needs VPN and an SSH key.\n",
        USER,
    )
    merged = one(
        workspace,
        {
            "action": "replace",
            "scope": "agent",
            "old_text": "staging host",
            "content": "Project Atlas uses pytest\nwith xdist.",
        },
    )
    assert "Merged" in content(merged) and "one line" in content(merged)
    assert files(workspace)[0] == "- Project Atlas uses pytest with xdist.\n"


@pytest.mark.parametrize("programmatic", [False, True])
def test_memory_confirmation_quotes_full_entries_for_python(
    workspace: Path, programmatic: bool
) -> None:
    first = "a" * 250
    added, removed = run(
        workspace,
        {"action": "add", "scope": "agent", "content": first + "\nlast"},
        {"action": "remove", "scope": "agent", "old_text": first},
        programmatic=programmatic,
    )
    for result in (added, removed):
        assert ("a" * 150) in content(result)
        assert (first + " last" in content(result)) is programmatic


def test_the_user_sees_each_changed_entry_and_its_memory_revision(
    workspace: Path, tmp_path: Path
) -> None:
    (tmp_path / "agents" / "main").mkdir(parents=True)
    registry = ToolRegistry()
    service = MemoryService(history_root=tmp_path / "agents")
    register_memory_tool(registry, service)

    def details(arguments: JsonObject) -> list[JsonObject]:
        context = ToolContext(
            agent_id="main",
            session_id="session-1",
            run_id="run-1",
            tool_call_id="call-1",
            tool_name=MEMORY_TOOL_NAME,
            tool_call_index=0,
            workspace=workspace,
            vbot_root=workspace.parent,
            data_root=workspace.parent,
            run_kind=RunKind.MEMORY_REFLECTION,
            permissions=PermissionBoundary.UNRESTRICTED,
        )
        result = asyncio.run(registry.dispatch(context, arguments, [MEMORY_TOOL_NAME]))
        display = registry.display_for_call(
            MEMORY_TOOL_NAME, arguments, context=context, result=result
        )
        if arguments["action"] == "list":
            assert [(fact["value"], fact["unit"]) for fact in display["facts"]] == [(5, "results")]
        return list(display["details"])

    added = details({"action": "add", "scope": "user", "content": "User works in UTC+2."})
    replaced = details(
        {"action": "replace", "scope": "user", "old_text": "UTC+2", "content": "User is in UTC+1."}
    )
    removed = details({"action": "remove", "scope": "user", "old_text": "UTC+1"})
    unchanged = details(
        {"action": "add", "scope": "agent", "content": "Deploys run from the release branch."}
    )
    listed = details({"action": "list"})

    # Revision 1 records the entries that existed before the first change.
    assert added == [
        {
            "type": "memory_changes",
            "scope": "user",
            "changes": [{"op": "added", "text": "User works in UTC+2."}],
            "revision": 2,
        }
    ]
    assert replaced[0]["changes"] == [
        {"op": "replaced", "text": "User is in UTC+1.", "previous": "User works in UTC+2."}
    ]
    assert (removed[0]["changes"], removed[0]["revision"]) == (
        [{"op": "removed", "text": "User is in UTC+1."}],
        4,
    )
    assert unchanged == [
        {
            "type": "notice",
            "level": "info",
            "text": "This entry already exists; nothing changed.",
            "subject": "Agent Memory",
        }
    ]
    # A list call shows its result itself.
    assert listed == []
    # Each Tool revision names the Run that made it, including its Run kind.
    tool_revisions = [r for r in service.history(workspace, "main") if r.actor == "tool"]
    assert {(r.run_id, r.run_kind) for r in tool_revisions} == {("run-1", "memory_reflection")}


def test_replace_without_scope_uses_the_only_matching_scope(workspace: Path) -> None:
    result = one(
        workspace,
        {"action": "replace", "old_text": "concise answers", "content": "User wants code first."},
    )

    assert "User Profile" in content(result)
    assert files(workspace) == (AGENT, "- User wants code first.\n- User's name is Sam.\n")


def test_old_text_matching_both_scopes_changes_nothing(workspace: Path) -> None:
    message = failure(one(workspace, {"action": "remove", "old_text": "s"}), "memory_ambiguous")

    assert "User Profile" in message and "Agent Memory" in message
    assert "Set scope" in message
    assert files(workspace) == (AGENT, USER)


@pytest.mark.parametrize(
    "old_text",
    [
        "User's name is Sam.",
        "- User's name is Sam.",
        "  User's   name is Sam.  ",
        "User’s name is Sam.",
        "user's NAME is sam",
        "name is Sam",
    ],
)
def test_copied_entry_text_variants_remove_the_same_entry(workspace: Path, old_text: str) -> None:
    content(one(workspace, {"action": "remove", "scope": "user", "old_text": old_text}))

    assert files(workspace) == (AGENT, "- User prefers concise answers.\n")


def test_exact_match_wins_over_loose_equivalents(workspace: Path) -> None:
    (workspace / "USER.md").write_bytes("- User's name is Sam.\n- User’s name is Sam.\n".encode())

    content(
        one(workspace, {"action": "remove", "scope": "user", "old_text": "User's name is Sam."})
    )
    assert files(workspace)[1] == "- User’s name is Sam.\n"

    content(one(workspace, {"action": "remove", "scope": "user", "old_text": "user's name"}))
    assert files(workspace)[1] == ""

    (workspace / "USER.md").write_bytes(b'- Use "v2" on <prod>.\n- Use "v3" on <prod>.\n')
    bad, ambiguous, copied = run(
        workspace,
        {"action": "remove", "scope": "user", "old_text": r"\"v4\""},
        {"action": "remove", "scope": "user", "old_text": r"\u003cprod\u003e"},
        {"action": "remove", "scope": "user", "old_text": r"“use \"v2\" on \u003cprod\u003e.”"},
    )
    failure(bad, "memory_no_match")
    failure(ambiguous, "memory_ambiguous")
    content(copied)
    assert files(workspace)[1] == '- Use "v3" on <prod>.\n'


def test_loose_whole_matches_of_different_entries_are_ambiguous(workspace: Path) -> None:
    (workspace / "USER.md").write_bytes(b"- Uses tabs.\n- uses TABS.\n")

    message = failure(
        one(workspace, {"action": "remove", "scope": "user", "old_text": "USES tabs."}),
        "memory_ambiguous",
    )

    assert listed_entries(message) == ["Uses tabs.", "uses TABS."]
    assert files(workspace)[1] == "- Uses tabs.\n- uses TABS.\n"


def test_ambiguous_and_unmatched_text_show_what_can_be_addressed(workspace: Path) -> None:
    ambiguous = one(workspace, {"action": "remove", "scope": "agent", "old_text": "the"})
    unmatched = one(
        workspace,
        {"action": "replace", "scope": "agent", "old_text": "Postgres", "content": "Postgres 16."},
    )

    assert listed_entries(failure(ambiguous, "memory_ambiguous")) == [
        line[2:] for line in AGENT.splitlines()[1:]
    ]
    assert listed_entries(failure(unmatched, "memory_no_match")) == [
        line[2:] for line in AGENT.splitlines()
    ]
    assert files(workspace) == (AGENT, USER)


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "replace", "target": "memory", "old_text": "release", "new_text": "Main."},
        {
            "request": {
                "operation": "update",
                "scope": "agent",
                "old_string": "release",
                "text": "Main.",
            }
        },
        {"action": "Edit", "scope": "Agent", "match": "release", "content": "Main."},
        {"action": "Edit", "Target": "Agent Memory", "oldString": "release", "New-Text": "Main."},
        {"replace": {"scope": "MEMORY.md", "old_text": "release", "new_string": "Main."}},
    ],
)
def test_other_memory_dialects_replace_the_same_entry(
    workspace: Path, arguments: JsonObject
) -> None:
    content(one(workspace, arguments))

    assert files(workspace) == (
        AGENT.replace("Deploys run from the release branch.", "Main."),
        USER,
    )


def test_conflicting_replacement_spellings_fail_before_writing(workspace: Path) -> None:
    result = one(
        workspace,
        {
            "action": "replace",
            "scope": "agent",
            "old_text": "release",
            "content": "A",
            "new_text": "B",
        },
    )

    assert result["ok"] is False
    assert "content" in result["error"]["message"]
    assert files(workspace) == (AGENT, USER)


def test_remove_accepts_the_entry_text_as_content(workspace: Path) -> None:
    content(
        one(
            workspace,
            {"action": "remove", "scope": "User Memory", "content": "User's name is Sam."},
        )
    )

    assert files(workspace) == (AGENT, "- User prefers concise answers.\n")
    content(
        one(
            workspace,
            {
                "action": "remove",
                "scope": "user",
                "old_text": "concise",
                "content": "concise",
                "project_id": None,
            },
        )
    )
    assert files(workspace)[1] == ""


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            {"action": "remove", "scope": "agent", "old_text": "release", "content": "Main."},
            '{"action": "replace", "scope": "agent", "old_text": "release", "content": "Main."}',
        ),
        (
            {"action": "replace", "scope": "agent", "old_text": "release"},
            '{"action": "remove", "scope": "agent", "old_text": "release"}',
        ),
        ({"action": "replace", "scope": "agent", "content": "Main."}, "# Agent Memory"),
        ({"action": "add", "content": "User likes tea."}, '"user"'),
        ({"action": "add", "scope": "user", "content": "a" * 2001}, "2001"),
        (
            {"action": "replace", "scope": "agent", "content": "  ", "old_text": "release"},
            '"action": "remove"',
        ),
        ({"action": "remove", "scope": "agent", "old_text": "- "}, "# Agent Memory"),
        (
            {"action": "remove", "scope": "agent", "entry_id": 2, "content": "New text"},
            "Omit content",
        ),
        (
            {"action": "add", "scope": "agent", "old_text": "release", "content": "Main."},
            "use action replace",
        ),
    ],
)
def test_unclear_mutations_name_the_corrected_call_and_change_nothing(
    workspace: Path, arguments: JsonObject, expected: str
) -> None:
    message = failure(one(workspace, arguments), "invalid_arguments")

    assert expected in message
    assert files(workspace) == (AGENT, USER)


def test_entry_id_from_older_results_is_refused_with_the_entry_text(workspace: Path) -> None:
    positional = one(workspace, {"action": "remove", "scope": "agent", "entry_id": 2})
    missing = one(workspace, {"action": "remove", "scope": "agent", "entry_id": 9})
    unscoped = one(workspace, {"action": "remove", "entry_id": 2})

    assert AGENT.splitlines()[1][2:] in failure(positional, "invalid_arguments")
    assert "entry_id 9" in failure(missing, "invalid_arguments")
    malformed, incomplete = run(
        workspace,
        {"action": "remove", "scope": "agent", "id": "abc"},
        {"action": "replace", "scope": "agent", "entry_id": 1},
    )
    assert listed_entries(failure(malformed, "invalid_arguments"))
    assert (
        "content" in failure(incomplete, "invalid_arguments")
        and '{"action":' not in incomplete["error"]["message"]
    )
    assert "# User Profile" in failure(unscoped, "invalid_arguments")
    assert files(workspace) == (AGENT, USER)


@pytest.mark.parametrize("action", ["remove", "replace"])
def test_entry_id_correction_targets_the_rendered_entry(workspace: Path, action: str) -> None:
    memory = workspace / "MEMORY.md"
    memory.write_bytes(b"- - Blue note\n- Blue note\n")
    call: JsonObject = {"action": action, "scope": "agent", "entry_id": 1}
    if action == "replace":
        call["content"] = "Updated"
    message = failure(one(workspace, call), "invalid_arguments")
    assert files(workspace)[0] == "- - Blue note\n- Blue note\n"
    correction, _ = json.JSONDecoder().raw_decode(message[message.index("{") :])
    failure(one(workspace, {**correction, "old_text": "- Blue note"}), "memory_ambiguous")
    assert files(workspace)[0] == "- - Blue note\n- Blue note\n"
    content(one(workspace, correction))
    expected = "- Updated\n" if action == "replace" else ""
    assert files(workspace) == (expected + "- Blue note\n", USER)

    repeated = b"- Blue note\n- Between\n- Blue note\n"
    memory.write_bytes(repeated)
    call["entry_id"] = 3
    assert '{"action":' not in failure(one(workspace, call), "invalid_arguments")
    call["old_text"] = '- "Blue note"'
    assert '{"action":' not in failure(one(workspace, call), "invalid_arguments")
    assert memory.read_bytes() == repeated


def test_entry_id_agreeing_with_old_text_executes(workspace: Path) -> None:
    agreeing = one(
        workspace, {"action": "remove", "scope": "agent", "entry_id": "3", "old_text": "release"}
    )
    disagreeing = one(
        workspace, {"action": "remove", "scope": "agent", "entry_id": 1, "old_text": "VPN"}
    )

    content(agreeing)
    message = failure(disagreeing, "invalid_arguments")
    assert all(line[2:] in message for line in AGENT.splitlines()[:2])
    assert files(workspace) == (AGENT.replace("- Deploys run from the release branch.\n", ""), USER)


def test_full_scope_names_the_excess_and_shows_entries(workspace: Path) -> None:
    big = "x" * 1990
    content(one(workspace, {"action": "add", "scope": "user", "content": big}))

    message = failure(
        one(workspace, {"action": "add", "scope": "user", "content": big + "y"}), "memory_full"
    )

    assert "4029/3000" in message and "1029" in message
    assert "User prefers concise answers." in listed_entries(message)
    assert files(workspace)[1] == USER + f"- {big}\n"


def test_one_turn_can_free_space_and_then_add(workspace: Path) -> None:
    big = "y" * 1990
    content(one(workspace, {"action": "add", "scope": "user", "content": big}))

    removed, added = run(
        workspace,
        {"action": "remove", "scope": "user", "old_text": big},
        {"action": "add", "scope": "user", "content": "z" * 1990},
    )

    content(removed)
    content(added)
    assert files(workspace)[1] == USER + "- " + "z" * 1990 + "\n"


def test_shrinking_an_over_budget_scope_is_allowed(workspace: Path) -> None:
    (workspace / "USER.md").write_bytes((f"- {'a' * 1900}\n- {'b' * 1900}\n").encode())

    result = one(
        workspace, {"action": "replace", "scope": "user", "old_text": "a" * 50, "content": "short"}
    )

    content(result)
    assert files(workspace)[1] == f"- short\n- {'b' * 1900}\n"


# The 4th consecutive failed mutation in a Run is cut off.
_FAILURES_BEFORE_CUT_OFF = 3
_FAILING = {"action": "remove", "scope": "agent", "old_text": "Postgres"}


def test_thrash_guard_cuts_off_repeated_mutation_failures_within_a_run(workspace: Path) -> None:
    registry = memory_registry()

    *failed, cut_off = run(
        workspace, *[_FAILING] * (_FAILURES_BEFORE_CUT_OFF + 1), registry=registry
    )
    [other_run] = run(workspace, _FAILING, registry=registry, run_id="run-2")

    for result in failed:
        failure(result, "memory_no_match")
    error = cut_off["error"]
    assert error["code"] == "memory_error"
    assert error["retryable"] is False
    assert "Stop retrying" in error["message"]
    assert error["attempts_made"] == _FAILURES_BEFORE_CUT_OFF + 1
    failure(other_run, "memory_no_match")

    *invalid, ordinary = run(
        workspace,
        *[{"action": "replace", "scope": "agent", "old_text": "VPN", "content": " "}] * 4,
        _FAILING,
        registry=registry,
        run_id="malformed",
    )
    assert all(r["error"]["code"] == "invalid_arguments" for r in invalid)
    failure(ordinary, "memory_no_match")


def test_thrash_guard_resets_on_successful_mutation(workspace: Path) -> None:
    registry = memory_registry()
    success = {"action": "add", "scope": "agent", "content": "x"}

    *_, added, after_success = run(
        workspace, *[_FAILING] * _FAILURES_BEFORE_CUT_OFF, success, _FAILING, registry=registry
    )

    content(added)
    failure(after_success, "memory_no_match")

"""CLI grammar for Agents and Projects."""

from __future__ import annotations

import argparse

from cli._parser_common import (
    AGENT_HELP,
    AREA_HELP,
    PERMANENT_DELETE_HELP,
    PROJECT_HELP,
    THINKING_EFFORTS,
    _add_command_parser,
    _add_ssh_directory,
    _add_text_file_argument,
    _json_array_argument,
    _json_object_argument,
    permissions_argument,
)
from core.memory import MEMORY_PROMPT_MODES

# The Identity Agent a fresh installation creates first.
DEFAULT_CHAT_AGENT = "main"


def _add_agent_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    agent_parser = subparsers.add_parser(
        "agent",
        help=AREA_HELP["agent"],
        description=AREA_HELP["agent"],
    )
    agent_subparsers = agent_parser.add_subparsers(dest="command", required=True)

    _add_command_parser(agent_subparsers, "list", AGENT_HELP["list"], example="agent list")

    show_parser = _add_command_parser(
        agent_subparsers, "show", AGENT_HELP["show"], example="agent show assistant"
    )
    show_parser.add_argument("id", metavar="<agent-id>", help="Agent id to show")

    soul_help = "Read or replace an Identity Agent's SOUL.md from the user's terminal"
    soul_parser = agent_subparsers.add_parser("soul", help=soul_help, description=soul_help)
    soul_commands = soul_parser.add_subparsers(dest="soul_command", required=True)
    soul_get = _add_command_parser(
        soul_commands, "get", "Read SOUL.md and its revision", example="agent soul get coder"
    )
    soul_set = _add_command_parser(
        soul_commands,
        "set",
        "Replace SOUL.md if it still has the revision you read",
        example="agent soul set coder --revision <revision> --file SOUL.md",
    )
    for command in (soul_get, soul_set):
        command.add_argument("id", metavar="<agent-id>", help="Identity Agent id")
    soul_set.add_argument(
        "--revision", required=True, help="Revision token from agent soul get for this Agent"
    )
    source = soul_set.add_mutually_exclusive_group(required=True)
    _add_text_file_argument(source, content="the replacement SOUL.md")
    source.add_argument("--stdin", action="store_true", help="Read the replacement as piped UTF-8")

    create_parser = _add_command_parser(
        agent_subparsers,
        "create",
        AGENT_HELP["create"],
        example='agent create coder "Coding Agent" --model openrouter/anthropic/claude-sonnet-4',
    )
    create_parser.add_argument("id", metavar="<agent-id>", help="Id for the new agent")
    create_parser.add_argument("name", metavar="<name>", help="Display name for the new agent")
    _add_agent_change_arguments(
        create_parser,
        include_name=False,
        include_session=False,
        include_location=False,
    )

    update_parser = _add_command_parser(
        agent_subparsers,
        "update",
        AGENT_HELP["update"],
        example="agent update assistant --thinking-effort high",
    )
    update_parser.add_argument("id", metavar="<agent-id>", help="Agent id to update")
    _add_agent_change_arguments(
        update_parser,
        include_name=True,
        include_session=True,
        include_location=True,
    )

    rename_parser = _add_command_parser(
        agent_subparsers,
        "rename",
        AGENT_HELP["rename"],
        example="agent rename assistant researcher",
    )
    rename_parser.add_argument("id", metavar="<agent-id>", help="Current Identity Agent id")
    rename_parser.add_argument(
        "new_id",
        metavar="<new-agent-id>",
        help="New Identity Agent id",
    )

    delete_parser = _add_command_parser(
        agent_subparsers, "delete", AGENT_HELP["delete"], example="agent delete coder"
    )
    delete_parser.add_argument("id", metavar="<agent-id>", help="Agent id to delete")
    delete_parser.add_argument("--permanent", action="store_true", help=PERMANENT_DELETE_HELP)
    delete_parser.add_argument(
        "--yes", action="store_true", help="Confirm a permanent deletion (with --permanent)"
    )

    reorder_parser = _add_command_parser(
        agent_subparsers,
        "reorder",
        AGENT_HELP["reorder"],
        example="agent reorder researcher assistant coder",
    )
    reorder_parser.add_argument(
        "ids",
        nargs="+",
        metavar="<agent-id>",
        help=(
            "Agent ids in the desired order; agents not listed keep their "
            "relative order after the listed ones"
        ),
    )


def _add_agent_change_arguments(
    parser: argparse.ArgumentParser,
    *,
    include_name: bool,
    include_session: bool,
    include_location: bool,
) -> None:
    if include_name:
        parser.add_argument("--name", help="New display name")
    parser.add_argument(
        "--description",
        help=(
            "What the agent is for, in one short line; other agents see it when they "
            'choose a sub-agent. "" clears it'
        ),
    )
    parser.add_argument("--model", help="Primary model as <provider>/<model-id>")
    parser.add_argument(
        "--fallback-models",
        action="append",
        help="Ordered fallback model as <provider>/<model-id>; repeat for priority order",
    )
    if include_name:
        parser.add_argument(
            "--clear-model", action="store_true", help="Clear the primary model override"
        )
        parser.add_argument(
            "--clear-fallback-models", action="store_true", help="Clear the fallback chain"
        )
    parser.add_argument(
        "--temperature",
        type=float,
        help="Sampling temperature (0.0-2.0); unset leaves it to the Provider",
    )
    parser.add_argument(
        "--clear-temperature",
        action="store_true",
        help="Clear the temperature override and inherit the default",
    )
    parser.add_argument(
        "--top-p",
        type=float,
        help="Nucleus sampling top_p (0.0-1.0); unset leaves it to the Provider",
    )
    parser.add_argument(
        "--clear-top-p",
        action="store_true",
        help="Clear the top_p override and inherit the default",
    )
    parser.add_argument(
        "--thinking-effort",
        choices=THINKING_EFFORTS,
        help="Reasoning effort",
    )
    parser.add_argument(
        "--clear-thinking-effort",
        action="store_true",
        help="Clear the thinking-effort override and inherit the default",
    )
    parser.add_argument(
        "--memory-prompt-mode",
        choices=MEMORY_PROMPT_MODES,
        help="Which workspace memory files become prompt-visible",
    )
    parser.add_argument(
        "--project-memory",
        choices=("true", "false"),
        help="Use shared Memory from enabled Projects; independent of workspace Memory",
    )
    parser.add_argument(
        "--custom-system-prompt",
        choices=("true", "false"),
        help="Enable or disable the agent's own editable prompt fragments",
    )
    parser.add_argument(
        "--librarian",
        choices=("true", "false"),
        help=(
            "Whether Librarian passes curate the agent's own skills (default true); "
            "librarian.enabled still switches scheduled passes off for every agent"
        ),
    )
    parser.add_argument(
        "--tool-access-mode",
        choices=("all", "selected", "none"),
        help="Replace the complete Tool policy; repeat selections and denials to preserve them",
    )
    parser.add_argument(
        "--tool-allow",
        nargs="*",
        help="Requires --tool-access-mode selected; omitted or empty selects no direct Tools",
    )
    parser.add_argument(
        "--tool-deny",
        nargs="*",
        help="Requires --tool-access-mode; omitted or empty clears denials in the replacement",
    )
    parser.add_argument(
        "--tools-on-demand",
        choices=("on", "off", "default"),
        help=(
            "Replace the agent's own On-demand Tools setting: on keeps only the always-loaded "
            "Tools in the Tool list and lets the agent load the others when it needs them; "
            "default follows the shared default (defaults.agent.tool_loading)"
        ),
    )
    parser.add_argument(
        "--always-loaded",
        nargs="*",
        metavar="<tool>",
        help=(
            "Requires --tools-on-demand; the Tools that stay in the Tool list (empty for "
            "none); omitted follows the shared default"
        ),
    )
    parser.add_argument(
        "--permission-profile",
        metavar="<name>",
        help="Use the named profile from 'vbot permission-profiles list'. "
        "Changes to that profile apply to every Agent using it.",
    )
    parser.add_argument(
        "--permissions",
        type=permissions_argument,
        metavar="<preset|json-object>",
        help=(
            "Set the agent's own Permission Rules. work-dir: read and change files only in the "
            "working directory; work-dir-read-only: read there, write only to the "
            "conversation's scratch folder; full-access: no limits, even where the shared "
            "default restricts (--clear-permissions follows the default instead). work-dir and "
            "work-dir-read-only keep the agent's own allow and deny rules; full-access and a "
            "JSON object replace the whole rule set. Setting individual rules replaces a "
            "selected shared profile on this Agent."
        ),
    )
    parser.add_argument(
        "--allow-rule",
        action="append",
        metavar="<rule>",
        help=(
            'Add an allow rule, for example "Read(~/Documents/**)", "Edit({project}/docs/**)", '
            '"Shell(npm test)" or "Web(docs.python.org)"; repeat for more. The agent\'s own '
            "allow list then replaces the one it inherits"
        ),
    )
    parser.add_argument(
        "--deny-rule",
        action="append",
        metavar="<rule>",
        help=(
            'Add a deny rule, for example "Read({workdir}/secrets/**)" or "Shell(git push *)"; '
            "repeat for more. The agent's own deny list then replaces the one it inherits"
        ),
    )
    if include_name:
        parser.add_argument(
            "--clear-permissions",
            action="store_true",
            help=(
                "Remove the agent's selected profile and own rules to follow the shared default "
                "(defaults.agent.permission_rules), full access when none is set"
            ),
        )
    parser.add_argument(
        "--allowed-skills",
        nargs="*",
        help=(
            "Replace allowed shared/global/bundled Skills; private and active "
            "Project Skills remain allowed"
        ),
    )
    parser.add_argument(
        "--excluded-skills",
        nargs="*",
        help=(
            "Replace Skills turned off for this Agent: withheld from --allowed-skills "
            "(also from *) and from its private Skills; active Project Skills stay "
            "allowed; empty clears the exclusions"
        ),
    )
    parser.add_argument(
        "--subagent-allow",
        nargs="*",
        metavar="<agent-id>",
        help=(
            "Replace additional delegation targets; empty keeps self and automatic private targets"
        ),
    )
    parser.add_argument(
        "--placement",
        choices=("chat", "helper", "private"),
        help=(
            "Place the Agent in chat, as a Helper, or privately under an owner. "
            "Omit for chat on create, or to keep its placement on update"
        ),
    )
    parser.add_argument(
        "--owner",
        metavar="<agent-id>",
        help="Chat Agent that owns this Private Agent. Required exactly with --placement private",
    )
    parser.add_argument(
        "--compaction-policy",
        type=_json_object_argument,
        metavar="<json-object>",
        help="Replace the full Agent Policy override as JSON",
    )
    if include_name:
        parser.add_argument(
            "--clear-compaction-policy",
            action="store_true",
            help="Clear the Agent Policy override and inherit the global policy",
        )
        parser.add_argument(
            "--context-commands",
            nargs="*",
            metavar="<command>",
            help=(
                "Replace the commands that run in the Workspace when one of the agent's "
                "Sessions starts there; their output reaches the agent with its first "
                "message. Quote each command; without values it clears the list"
            ),
        )
    if include_location:
        parser.add_argument(
            "--workspace",
            help="Move the identity and Memory home to this absolute path",
        )
        parser.add_argument(
            "--default-workspace",
            action="store_true",
            help="Move the identity and Memory home back to the agent's default Workspace",
        )
        parser.add_argument(
            "--copy-workspace-files",
            action="store_true",
            help="Copy SOUL.md, USER.md, and MEMORY.md when changing Workspace",
        )
        parser.add_argument(
            "--project",
            metavar="<project-id>",
            help=(
                "Set the default Project: new Sessions of the Agent work in it; "
                "existing Sessions keep their Project"
            ),
        )
        parser.add_argument(
            "--clear-project",
            action="store_true",
            help=(
                "Clear the default Project: new Sessions work in the Agent's Workspace; "
                "existing Sessions keep their Project"
            ),
        )
    if include_session:
        parser.add_argument("--current-session-id", help="Switch the agent's current session")


def _add_project_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    project_parser = subparsers.add_parser(
        "project",
        help=AREA_HELP["project"],
        description=AREA_HELP["project"],
    )
    project_subparsers = project_parser.add_subparsers(dest="command", required=True)

    add_parser = _add_command_parser(
        project_subparsers,
        "add",
        PROJECT_HELP["add"],
        example="project add ./my-repo --name vbot --default-agent orchestrator",
    )
    location = add_parser.add_mutually_exclusive_group(required=True)
    location.add_argument(
        "cwd", nargs="?", metavar="<path>", help="Repository directory on the vBot server"
    )
    _add_ssh_directory(location)
    add_parser.add_argument("--name", metavar="<display-name>", help="Project display name")
    add_parser.add_argument("--default-agent", metavar="<agent-id>", help="Project default agent")
    add_parser.add_argument(
        "--default-model",
        metavar="<provider/model-id>",
        help="Project default model as <provider>/<model-id>",
    )
    add_parser.add_argument(
        "--default-temperature",
        type=float,
        metavar="<0.0-2.0>",
        help="Project default sampling temperature (0.0-2.0)",
    )
    add_parser.add_argument(
        "--clear-default-temperature",
        action="store_true",
        help="Clear the project default temperature (fall through to the global default)",
    )
    add_parser.add_argument(
        "--default-top-p",
        type=float,
        metavar="<0.0-1.0>",
        help="Project default nucleus sampling top_p (0.0-1.0)",
    )
    add_parser.add_argument(
        "--clear-default-top-p",
        action="store_true",
        help="Clear the project default top_p (fall through to the global default)",
    )
    add_parser.add_argument(
        "--default-thinking-effort",
        choices=THINKING_EFFORTS,
        help="Project default reasoning effort",
    )
    add_parser.add_argument(
        "--clear-default-thinking-effort",
        action="store_true",
        help="Clear the project default thinking effort (fall through to the global default)",
    )
    add_parser.add_argument(
        "--sources",
        type=_json_array_argument,
        help="Ordered source selections as JSON [{id, enabled}]",
    )
    add_parser.add_argument(
        "--model-mappings",
        type=_json_object_argument,
        help="Model wish to vBot Model mapping as JSON",
    )
    add_parser.add_argument(
        "--auto-load",
        nargs="*",
        metavar="<file>",
        help="Additional repository files loaded into the Project's prompts after the main "
        "instruction file",
    )
    _add_project_instruction_arguments(add_parser, default="on")
    _add_project_capability_arguments(add_parser)

    _add_command_parser(project_subparsers, "list", PROJECT_HELP["list"], example="project list")

    reorder_parser = _add_command_parser(
        project_subparsers, "reorder", PROJECT_HELP["reorder"], example="project reorder docs vbot"
    )
    reorder_parser.add_argument(
        "ids",
        nargs="+",
        metavar="<project-id>",
        help="Project ids to move to the front in this order. Unlisted Projects keep their order.",
    )

    show_parser = _add_command_parser(
        project_subparsers, "show", PROJECT_HELP["show"], example="project show vbot"
    )
    show_parser.add_argument("id", metavar="<project-id>", help="Project id to show")

    set_parser = _add_command_parser(
        project_subparsers,
        "set",
        PROJECT_HELP["set"],
        example="project set vbot --default-agent builder",
    )
    set_parser.add_argument("id", metavar="<project-id>", help="Project id to update")
    location = set_parser.add_mutually_exclusive_group()
    _add_ssh_directory(location)
    location.add_argument(
        "--cwd", metavar="<path>", help="Re-point the repo directory of the project"
    )
    set_parser.add_argument("--name", metavar="<display-name>", help="New project display name")
    set_parser.add_argument(
        "--default-agent", metavar="<agent-id>", help="New project default agent"
    )
    set_parser.add_argument(
        "--clear-default-agent",
        action="store_true",
        help="Clear the project default agent",
    )
    set_parser.add_argument(
        "--default-model",
        metavar="<provider/model-id>",
        help="New project default model as <provider>/<model-id>",
    )
    set_parser.add_argument(
        "--clear-default-model",
        action="store_true",
        help="Clear the project default model (fall through to the global default)",
    )
    set_parser.add_argument(
        "--default-temperature",
        type=float,
        metavar="<0.0-2.0>",
        help="New project default sampling temperature (0.0-2.0)",
    )
    set_parser.add_argument(
        "--clear-default-temperature",
        action="store_true",
        help="Clear the project default temperature (fall through to the global default)",
    )
    set_parser.add_argument(
        "--default-top-p",
        type=float,
        metavar="<0.0-1.0>",
        help="New project default nucleus sampling top_p (0.0-1.0)",
    )
    set_parser.add_argument(
        "--clear-default-top-p",
        action="store_true",
        help="Clear the project default top_p (fall through to the global default)",
    )
    set_parser.add_argument(
        "--default-thinking-effort",
        choices=THINKING_EFFORTS,
        help="New project default reasoning effort",
    )
    set_parser.add_argument(
        "--clear-default-thinking-effort",
        action="store_true",
        help="Clear the project default thinking effort (fall through to the global default)",
    )
    set_parser.add_argument(
        "--sources",
        type=_json_array_argument,
        help="Ordered source selections as JSON [{id, enabled}]",
    )
    set_parser.add_argument(
        "--model-mappings",
        type=_json_object_argument,
        help="Model wish to vBot Model mapping as JSON",
    )
    set_parser.add_argument(
        "--auto-load",
        nargs="*",
        metavar="<file>",
        help="Replace the list of additional files loaded after the main instruction file; "
        "without values it clears the list",
    )
    set_parser.add_argument(
        "--context-commands",
        nargs="*",
        metavar="<command>",
        help="Replace the commands that run in the Project folder when a Session starts in "
        "it; their output reaches the Agent with its first message. Quote each command; "
        "without values it clears the list",
    )
    _add_project_instruction_arguments(set_parser, default=None)
    _add_project_capability_arguments(set_parser)

    set_override_parser = _add_command_parser(
        project_subparsers,
        "set-override",
        PROJECT_HELP["set-override"],
        example="project override set vbot builder model openrouter/openai/gpt-5",
    )
    set_override_parser.add_argument("id", metavar="<project-id>", help="Project id")
    set_override_parser.add_argument("agent", metavar="<agent-id>", help="Team agent id")
    set_override_parser.add_argument(
        "field",
        choices=(
            "model",
            "temperature",
            "top_p",
            "thinking_effort",
            "compaction_policy",
            "tool_access",
            "tool_loading",
            "permission_profile",
            "permission_rules",
            "project_memory_enabled",
        ),
        help="Override field",
    )
    set_override_parser.add_argument(
        "value",
        metavar="<value>",
        help=(
            "Field value; compaction_policy, tool_access and tool_loading take a JSON object; "
            "permission_profile takes a name from 'vbot permission-profiles list'; "
            "permission_rules takes a JSON object or the preset full-access, work-dir or "
            "work-dir-read-only"
        ),
    )

    clear_override_parser = _add_command_parser(
        project_subparsers,
        "clear-override",
        PROJECT_HELP["clear-override"],
        example="project override clear vbot builder model",
    )
    clear_override_parser.add_argument("id", metavar="<project-id>", help="Project id")
    clear_override_parser.add_argument("agent", metavar="<agent-id>", help="Team agent id")
    clear_override_parser.add_argument(
        "field",
        choices=(
            "model",
            "temperature",
            "top_p",
            "thinking_effort",
            "compaction_policy",
            "tool_access",
            "tool_loading",
            "permission_profile",
            "permission_rules",
            "project_memory_enabled",
        ),
        help="Override field to clear",
    )

    rm_parser = _add_command_parser(
        project_subparsers, "rm", PROJECT_HELP["rm"], example="project remove vbot"
    )
    rm_parser.add_argument("id", metavar="<project-id>", help="Project id to remove")
    rm_parser.add_argument(
        "--copy-rooted-agent-files",
        action="store_true",
        help=(
            "Copy SOUL.md, USER.md, and MEMORY.md from custom Workspaces before "
            "Identity Agents with this default Project are reset to their default Workspace"
        ),
    )
    rm_parser.add_argument("--permanent", action="store_true", help=PERMANENT_DELETE_HELP)
    rm_parser.add_argument(
        "--yes", action="store_true", help="Confirm a permanent deletion (with --permanent)"
    )

    detect = _add_command_parser(
        project_subparsers,
        "detect",
        PROJECT_HELP["detect"],
        example="project detect C:/Development/projects/vBot",
    ).add_mutually_exclusive_group()
    _add_ssh_directory(detect)
    detect.add_argument(
        "cwd",
        nargs="?",
        metavar="<path>",
        help="Directory on the server; omission inspects the server working directory",
    )


def _add_project_instruction_arguments(
    parser: argparse.ArgumentParser, *, default: str | None
) -> None:
    omitted = "Omit for on." if default == "on" else "Omit to keep the current setting."
    parser.add_argument(
        "--memory",
        choices=("on", "off"),
        help="Allow Agents to use this Project's shared Memory. " + omitted,
    )
    parser.add_argument(
        "--auto-instructions",
        choices=("on", "off"),
        help="Load the repository's main instruction file on its own: AGENTS.md, else the "
        "first of CLAUDE.md, .claude/CLAUDE.md, GEMINI.md, .github/copilot-instructions.md. "
        + omitted,
    )
    parser.add_argument(
        "--folder-instructions",
        choices=("on", "off"),
        help="Give Agents the AGENTS.md, CLAUDE.md or GEMINI.md of a subfolder once they "
        "work in it. " + omitted,
    )


def _add_project_capability_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--disabled-project-skills",
        nargs="*",
        metavar="<skill>",
        help="Replace the denylist for Skills discovered in this Project",
    )

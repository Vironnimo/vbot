"""CLI grammar for Agents, Projects, Sessions, the archive, and chat."""

from __future__ import annotations

import argparse
import math

from cli._pagination import decode_cursor
from cli._parser_approvals import add_session_permission_parsers
from cli._parser_common import (
    AGENT_HELP,
    ARCHIVE_HELP,
    AREA_HELP,
    PERMANENT_DELETE_HELP,
    PROJECT_HELP,
    SESSION_HELP,
    THINKING_EFFORTS,
    _add_command_parser,
    _add_target_arguments,
    _add_text_file_argument,
    _json_array_argument,
    _json_object_argument,
    permissions_argument,
)
from core.memory import MEMORY_PROMPT_MODES
from core.providers.reasoning import THINKING_EFFORT_ORDER
from core.sessions import ARCHIVE_KINDS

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


def _add_ssh_directory(parser: argparse._ActionsContainer) -> None:
    parser.add_argument(
        "--ssh",
        nargs=2,
        metavar=("<host>", "<absolute-path>"),
        help=(
            "Work in this directory on an SSH host known to the vBot server. "
            "An SSH Run requires explicit Full Access for its Agent or Session. "
            "An inherited restriction blocks the Run."
        ),
    )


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


def _wait_seconds(value: str) -> float:
    try:
        seconds = float(value)
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"expected finite seconds of 0 or more, got {value!r}")


def _add_wait_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--wait",
        type=_wait_seconds,
        metavar="SECONDS",
        help="Wait this many seconds after the Run is confirmed. Use 0 for its current state. "
        "If still pending, exit 0 with a read-only continuation. Omit to wait until it ends.",
    )


def _add_session_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    session_parser = subparsers.add_parser(
        "session",
        help=AREA_HELP["session"],
        description=AREA_HELP["session"],
    )
    session_subparsers = session_parser.add_subparsers(dest="command", required=True)
    add_session_permission_parsers(session_subparsers)

    wait_parser = _add_command_parser(session_subparsers, "wait", SESSION_HELP["wait"])
    wait_parser.add_argument("session", metavar="<session-id>", help="Session from the chat result")
    wait_parser.add_argument("--run", required=True, help="Exact Run id from the chat result")
    wait_parser.add_argument(
        "--agent",
        default=DEFAULT_CHAT_AGENT,
        help=f"Session owner as agent or agent@project. Omit for {DEFAULT_CHAT_AGENT}.",
    )
    _add_wait_argument(wait_parser)
    wait_parser.add_argument(
        "--json", action="store_true", help="Print the Run outcome as one JSON object"
    )

    list_parser = _add_command_parser(
        session_subparsers, "list", SESSION_HELP["list"], example="session list --limit 5"
    )
    list_parser.add_argument("agent", nargs="?", help=argparse.SUPPRESS)

    list_parser.add_argument(
        "--limit",
        type=int,
        default=40,
        help="Maximum Sessions per page. Omit for 40; the server validates the range",
    )
    list_parser.add_argument(
        "--cursor",
        type=decode_cursor,
        metavar="<cursor>",
        help=(
            "Continue from the exact cursor returned by the preceding page. Omit for the first page"
        ),
    )
    list_parser.add_argument(
        "--json",
        action="store_true",
        help="Print complete Session records and paging as one JSON object",
    )
    list_parser.add_argument(
        "--all", action="store_true", help="Fetch every page; output may be large"
    )
    list_parser.add_argument(
        "--agent", dest="agent_filter", help="Filter by agent or agent@project. Omit for all Agents"
    )
    list_parser.add_argument(
        "--project",
        help=(
            "Filter by Working Project id. Omit both Project filters for all Sessions. "
            "Cannot be combined with --no-project, --agent, --parent or --parent-agent"
        ),
    )
    list_parser.add_argument(
        "--no-project",
        action="store_true",
        help=(
            "List Sessions without a registered Working Project, "
            "including Sessions whose Project was removed. "
            "Cannot be combined with --project, --agent, --parent or --parent-agent"
        ),
    )
    list_parser.add_argument(
        "--parent",
        help="List direct Sub-Agent Sessions of this Session id. Omit for every Session type",
    )
    list_parser.add_argument(
        "--parent-agent",
        help="Resolve an ambiguous Parent Session id by its owner. Omit when its id is unique",
    )
    list_parser.add_argument(
        "--no-subagents",
        action="store_true",
        help="Exclude Sub-Agent Sessions. Cannot be combined with --parent",
    )
    list_parser.add_argument(
        "--no-cron",
        action="store_true",
        help="Exclude Cron Automation Sessions",
    )
    list_parser.add_argument(
        "--no-reflections",
        action="store_true",
        help="Exclude Memory and Skill Reflection Sessions",
    )
    list_parser.add_argument(
        "--no-channels",
        action="store_true",
        help="Exclude Channel Sessions",
    )
    show_parser = _add_command_parser(
        session_subparsers,
        "show",
        SESSION_HELP["show"],
        example="session show <session-id> --summary",
    )
    show_parser.add_argument(
        "session",
        metavar="<session-id>",
        help="Exact id from session list or a Summary's Sub-Agent list",
    )
    show_parser.add_argument(
        "--summary",
        action="store_true",
        help=(
            "Show task, latest answer and compact Tool actions/outcomes. "
            "Omit for transcript text and Tool Results"
        ),
    )
    show_parser.add_argument(
        "--agent",
        help=(
            "Resolve an ambiguous id by agent or agent@project. Omit when the Session id is unique"
        ),
    )
    show_parser.add_argument(
        "--run",
        help=("Read only this Run id. Omit for current history, including inherited history"),
    )
    show_parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Entries per page, 1 to 100. Omit for 20; text output can use a smaller page",
    )
    rows = show_parser.add_mutually_exclusive_group()
    rows.add_argument(
        "--all",
        action="store_true",
        help="Read every page of entry previews in chronological order. Use --entry for full text.",
    )
    rows.add_argument(
        "--cursor",
        type=decode_cursor,
        help="Read older entries using the returned cursor. Omit for the newest page",
    )
    rows.add_argument(
        "--entry",
        type=int,
        help="Read one exact entry sequence from the output. Omit to read a page",
    )
    show_parser.add_argument(
        "--offset",
        type=int,
        help=(
            "Character offset in an exact entry. Omit to start at 0; follow Next for remaining text"
        ),
    )
    show_parser.add_argument(
        "--json", action="store_true", help="Return structured data and paging as one JSON object"
    )
    usage_parser = _add_command_parser(
        session_subparsers,
        "usage",
        SESSION_HELP["usage"],
        example="session usage <session-id>",
    )
    usage_parser.add_argument(
        "sessions",
        nargs="+",
        metavar="<session-id>",
        help=(
            "1 to 20 exact ids from session list; "
            "the combined total counts overlapping Sub-Agent trees once"
        ),
    )
    usage_parser.add_argument(
        "--agent",
        help=(
            "Resolve ambiguous ids by agent or agent@project. Omit when the Session ids are unique"
        ),
    )
    usage_parser.add_argument(
        "--json",
        action="store_true",
        help="Return detailed counters, cost provenance and totals as one JSON object",
    )
    for reader in (show_parser, usage_parser):
        reader.epilog = (
            "Exit codes: 0 success, 1 read/RPC failure, 2 usage error. Nothing is changed."
        )
    search = _add_command_parser(
        session_subparsers,
        "search",
        "Find User and Assistant messages in one Session, newest first (read-only)",
        example='session search assistant <session-id> --query "release date"',
    )
    search.add_argument("agent", metavar="<agent>", help="Owning Agent or agent@project")
    search.add_argument("session", metavar="<session-id>", help="Exact id from session list")
    search.epilog = "Read a full match with session show --entry and the displayed entry number."
    search.add_argument("--query", required=True, help="Search text, up to 256 characters")
    search.add_argument("--own", action="store_true", help="Exclude messages inherited from a fork")
    search.add_argument(
        "--limit", type=int, help="Read up to 1–200 matches on a server page; text may show fewer."
    )
    search.add_argument(
        "--cursor", type=decode_cursor, help="Read the next server page with the returned cursor."
    )
    search.add_argument(
        "--all",
        action="store_true",
        help="Read every matching message, including matches beyond the first 200.",
    )
    search.add_argument(
        "--after-entry", type=int, help="Continue after this matching entry from the previous page"
    )
    search.add_argument(
        "--json",
        action="store_true",
        help="Return matching entries with timestamps, Run ids and highlight ranges",
    )
    create_parser = _add_command_parser(
        session_subparsers,
        "create",
        SESSION_HELP["create"],
        example="session create assistant --make-current",
    )
    create_parser.add_argument(
        "agent", metavar="<agent>", help="Agent to create a session for, as agent or agent@project"
    )
    create_parser.add_argument(
        "--id", metavar="<session-id>", help="Explicit session id; omitted means server-generated"
    )
    location = create_parser.add_mutually_exclusive_group()
    _add_ssh_directory(location)
    location.add_argument(
        "--project",
        dest="working_project",
        metavar="<project-id>",
        help="Working Project for this Identity Agent's Session. Omit to use its default",
    )
    location.add_argument(
        "--workspace",
        action="store_true",
        help="Create this Identity Agent's Session in its Workspace",
    )
    _add_session_model_arguments(create_parser, clear=False)
    create_parser.add_argument(
        "--make-current",
        action="store_true",
        help="Make this the Identity Agent's current Session; Project Agents have none",
    )

    delete_parser = _add_command_parser(
        session_subparsers,
        "delete",
        SESSION_HELP["delete"],
        example="session delete assistant <session-id>",
    )
    delete_parser.add_argument(
        "agent", metavar="<agent>", help="Agent owning the session, as agent or agent@project"
    )
    delete_parser.add_argument("session", metavar="<session-id>", help="Session id to delete")
    delete_parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm --permanent deletion. Omit for ordinary archiving",
    )
    delete_parser.add_argument("--permanent", action="store_true", help=PERMANENT_DELETE_HELP)

    fork_parser = _add_command_parser(
        session_subparsers,
        "fork",
        SESSION_HELP["fork"],
        example="session fork assistant <session-id> --target-agent reviewer@vbot",
    )
    fork_parser.add_argument("agent", metavar="<agent>", help="Source agent address")
    fork_parser.add_argument("session", metavar="<session-id>", help="Source session id")
    fork_parser.add_argument(
        "--target-agent",
        metavar="<agent>",
        help="Destination agent address; omitted forks within the source agent",
    )

    rename_parser = _add_command_parser(
        session_subparsers,
        "rename",
        SESSION_HELP["rename"],
        example='session rename assistant <session-id> --title "Research notes"',
    )
    rename_parser.add_argument("agent", metavar="<agent>", help="Agent address")
    rename_parser.add_argument("session", metavar="<session-id>", help="Session id")
    rename_group = rename_parser.add_mutually_exclusive_group(required=True)
    rename_group.add_argument("--title", help="New display title")
    rename_group.add_argument(
        "--clear-title", action="store_true", help="Clear the title and restore automatic display"
    )

    for name, description in (
        ("settings", "Show this Session's saved preferences and execution settings (read-only)"),
        ("pin", "Pin this Session in its Agent and Project lists"),
        ("unpin", "Unpin this Session from its Agent and Project lists"),
        ("fast-mode", "Set this Session's Fast Mode preference for subsequent Model requests"),
        ("notifications", "Choose which Run completions send notifications for this Session"),
        ("model", "Change this Session's Model settings without sending a message"),
    ):
        control = _add_command_parser(session_subparsers, name, description)
        control.add_argument("agent", metavar="<agent>", help="Owning Agent or agent@project")
        control.add_argument("session", metavar="<session-id>", help="Exact id from session list")
        if name == "fast-mode":
            control.add_argument("mode", choices=("on", "off"), help="Requested speed preference")
        elif name == "notifications":
            control.add_argument(
                "policy",
                choices=("all", "errors", "muted"),
                help="Notify on every completion, errors alone, or none",
            )
        elif name == "model":
            _add_session_model_arguments(control, clear=True)
            control.add_argument(
                "--remember",
                action="store_true",
                help="Also use the selected Model or effort for this Agent's new Sessions",
            )

    policy_parser = _add_command_parser(
        session_subparsers,
        "set-compaction-policy",
        SESSION_HELP["set-compaction-policy"],
        example="session policy set assistant <session-id> --clear",
    )
    policy_parser.add_argument("agent", metavar="<agent>", help="Agent address")
    policy_parser.add_argument("session", metavar="<session-id>", help="Session id")
    policy_group = policy_parser.add_mutually_exclusive_group(required=True)
    policy_group.add_argument(
        "--policy",
        type=_json_object_argument,
        metavar="<json-object>",
        help=(
            "Complete Session Policy with enabled, trigger, and strategy; "
            "inspect session list first"
        ),
    )
    policy_group.add_argument(
        "--clear", action="store_true", help="Clear the override and resume live inheritance"
    )

    link_parser = _add_command_parser(
        session_subparsers,
        "link-channel",
        SESSION_HELP["link-channel"],
        example="session channel link assistant <session-id> --channel tg-main --conversation 99",
    )
    link_parser.add_argument("agent", metavar="<agent-id>", help="Agent owning the session")
    link_parser.add_argument("session", metavar="<session-id>", help="Session id to link")
    link_parser.add_argument(
        "--channel", required=True, metavar="<channel-id>", help="Channel config id to link"
    )
    link_parser.add_argument(
        "--conversation",
        required=True,
        metavar="<platform-conv-id>",
        help="Platform conversation id, for example a Telegram chat id",
    )


def _add_session_model_arguments(parser: argparse.ArgumentParser, *, clear: bool) -> None:
    parser.add_argument(
        "--model", metavar="<provider/model-id>", help="Model to use in this Session"
    )
    parser.add_argument("--temperature", type=float, help="Sampling temperature from 0 to 2")
    parser.add_argument("--top-p", type=float, help="Nucleus sampling threshold from 0 to 1")
    parser.add_argument(
        "--thinking-effort",
        choices=THINKING_EFFORT_ORDER,
        help="Reasoning effort",
    )
    if clear:
        for name in ("model", "temperature", "top-p", "thinking-effort"):
            parser.add_argument(
                f"--clear-{name}", action="store_true", help=f"Clear the Session's {name} override"
            )


def _add_archive_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    archive_parser = subparsers.add_parser(
        "archive",
        help=AREA_HELP["archive"],
        description=(
            f"{AREA_HELP['archive']}. Deleting an Agent, Project or Session moves it into "
            "the archive as one archive entry (arc_...), which is restored or deleted "
            "permanently as a unit."
        ),
    )
    archive_subparsers = archive_parser.add_subparsers(dest="command", required=True)

    list_parser = _add_command_parser(
        archive_subparsers, "list", ARCHIVE_HELP["list"], example="archive list --kind agent"
    )
    _add_archive_filter_arguments(list_parser, selects="List")
    list_parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Page size (default: 50; the server accepts 1 to 200)",
    )
    list_parser.add_argument(
        "--cursor",
        type=lambda raw: decode_cursor(raw, scope="archive"),
        metavar="<cursor>",
        help="Continue from the cursor printed by the previous page. Omit for the first page.",
    )
    list_parser.add_argument(
        "--all", action="store_true", help="Fetch every page and print every matching entry"
    )

    show_parser = _add_command_parser(
        archive_subparsers,
        "show",
        ARCHIVE_HELP["show"],
        example="archive show arc_7k2m9q4xw1ab",
    )
    show_parser.add_argument("entry_id", metavar="<entry-id>", help="Archive entry id (arc_...)")
    show_parser.add_argument(
        "--limit", type=int, help="Member Sessions per page, 1–500. Omit for 100."
    )
    show_parser.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Skip this many member Sessions. Omit for the first page.",
    )
    show_parser.add_argument(
        "--all", action="store_true", help="Read every member Session from this offset."
    )

    restore_parser = _add_command_parser(
        archive_subparsers,
        "restore",
        ARCHIVE_HELP["restore"],
        example="archive restore arc_7k2m9q4xw1ab --as coder-2",
    )
    restore_parser.add_argument("entry_id", metavar="<entry-id>", help="Archive entry id (arc_...)")
    restore_parser.add_argument(
        "--as",
        dest="target_id",
        metavar="<new-id>",
        help="Restore under this new Agent, Project or Session id when the original is in use",
    )

    purge_parser = _add_command_parser(
        archive_subparsers,
        "purge",
        ARCHIVE_HELP["purge"],
        example="archive purge arc_7k2m9q4xw1ab --yes",
    )
    purge_parser.add_argument(
        "entry_ids",
        nargs="*",
        metavar="<entry-id>",
        help="Archive entry ids to delete; or use --all",
    )
    purge_parser.add_argument(
        "--all",
        action="store_true",
        help="Delete every archive entry, or with filters every matching one",
    )
    _add_archive_filter_arguments(purge_parser, selects="With --all, delete")
    purge_parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm the permanent deletion; it cannot be undone",
    )


def _add_archive_filter_arguments(parser: argparse.ArgumentParser, *, selects: str) -> None:
    parser.add_argument(
        "--kind", choices=ARCHIVE_KINDS, help=f"{selects} only entries of this kind"
    )
    parser.add_argument(
        "--agent",
        metavar="<agent-id>",
        help=(
            f"{selects} only entries of this Agent: an Identity Agent id, or agent@project "
            "for a Project Agent"
        ),
    )
    parser.add_argument(
        "--project",
        metavar="<project-id>",
        help=f"{selects} only entries of this Project, including the Sessions of its Agents",
    )


def _add_tui_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "tui",
        help=AREA_HELP["tui"],
        description=(
            "Open the full-screen terminal chat for conversations and background activity. "
            "Requires an interactive terminal. Use vbot chat for one message or piped input. "
            "Closing the TUI leaves server Runs running. Example: vbot tui --agent coder@vbot"
        ),
    )
    parser.add_argument(
        "--agent",
        metavar="<agent>",
        help="Agent as agent or agent@project. Omit to select an Agent in the TUI.",
    )
    target = parser.add_mutually_exclusive_group()
    _add_ssh_directory(target)
    target.add_argument(
        "--session",
        metavar="<session-id>",
        help="Open an existing Session. Omit to select or start a conversation in the TUI.",
    )
    target.add_argument(
        "--project",
        metavar="<project-id>",
        help="Working Project for a new conversation. Omit for the Agent's default Project.",
    )
    _add_target_arguments(parser)


def _add_chat_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    chat_parser = subparsers.add_parser(
        "chat",
        help=AREA_HELP["chat"],
        description=(
            f"{AREA_HELP['chat']}. Without -c or --session the message starts a new "
            "Session; the server creates it only for a message it accepts. "
            "--model, --thinking-effort, --temperature and --top-p are saved on the "
            "Session and apply to its later messages too. The answer goes to stdout; "
            "Tool calls and retries are reported on stderr. Without a message in an "
            "interactive terminal, it opens vbot tui for the Agent instead. "
            'Example: vbot chat --agent coder@vbot -c "Continue with the next step"'
        ),
    )
    _add_wait_argument(chat_parser)
    message = chat_parser.add_mutually_exclusive_group()
    message.add_argument(
        "prompt",
        nargs="?",
        metavar="<prompt>",
        help=(
            "Message to send. With - or when omitted, the message is read from piped stdin; "
            "omitted in an interactive terminal, vbot tui opens instead"
        ),
    )
    _add_text_file_argument(message, content="message text", dest="prompt_file")
    chat_parser.add_argument(
        "--command",
        dest="slash_command",
        action="store_true",
        help="Execute the input as a vBot Slash Command, such as /status. In an Agent Run, "
        "omit to send the input as a message.",
    )
    chat_parser.add_argument(
        "--agent",
        default=DEFAULT_CHAT_AGENT,
        metavar="<agent>",
        help=f"Agent as agent or agent@project (default: {DEFAULT_CHAT_AGENT})",
    )
    session_choice = chat_parser.add_mutually_exclusive_group()
    _add_ssh_directory(session_choice)
    session_choice.add_argument(
        "-c",
        "--continue",
        dest="continue_latest",
        action="store_true",
        help=(
            "Continue the Agent's most recently active conversation Session "
            "(a new Session when it has none)"
        ),
    )
    session_choice.add_argument(
        "--session", metavar="<session-id>", help="Continue this Session of the Agent"
    )
    session_choice.add_argument("--resume", dest="session", help=argparse.SUPPRESS)
    session_choice.add_argument(
        "--project",
        dest="working_project",
        metavar="<project-id>",
        help=(
            "Start the new Session in this Project; it keeps working there "
            "(default: the Agent's default Project)"
        ),
    )
    session_choice.add_argument(
        "--workspace",
        action="store_true",
        help="Start the new Session in the Agent's Workspace instead of its default Project",
    )
    chat_parser.add_argument(
        "--ephemeral",
        action="store_true",
        help=(
            "Start a throwaway Session: it never becomes the Agent's current Session, "
            "is not listed, searched or reviewed for learning, gets no generated title, "
            "and is deleted permanently 24 hours after its last message. Continue it "
            "with --session until then. Omit for a normal Session."
        ),
    )
    for alias in ("--temporary", "--temp"):
        chat_parser.add_argument(
            alias, dest="ephemeral", action="store_true", help=argparse.SUPPRESS
        )
    chat_parser.add_argument(
        "--attach",
        dest="attachments",
        action="append",
        default=[],
        metavar="<path>",
        help=(
            "Local file to send with the message, such as an image, a PDF or a text "
            "file; repeat it for several files. Omit to send only text."
        ),
    )
    chat_parser.add_argument(
        "--model",
        metavar="<provider/model-id>",
        help="Model for this Session, as <provider>/<model-id>",
    )
    chat_parser.add_argument(
        "--thinking-effort",
        choices=THINKING_EFFORT_ORDER,
        help="Reasoning effort for this Session",
    )
    chat_parser.add_argument(
        "--temperature",
        type=float,
        metavar="<0.0-2.0>",
        help="Sampling temperature for this Session",
    )
    chat_parser.add_argument(
        "--top-p",
        type=float,
        metavar="<0.0-1.0>",
        help="Nucleus sampling top_p for this Session",
    )
    chat_parser.add_argument(
        "--json",
        action="store_true",
        help="Print one JSON object with the answer, Tool calls and Usage instead of text",
    )
    _add_target_arguments(chat_parser)

"""CLI grammar for Tools, Extensions, prompts, logs, Skills, and Memory."""

from __future__ import annotations

import argparse

from cli._parser_common import (
    AREA_HELP,
    LIBRARIAN_HELP,
    LOG_HELP,
    MEMORY_HELP,
    PROMPT_HELP,
    SKILL_HELP,
    TOOL_HELP,
    _add_command_parser,
    _add_text_file_argument,
    _json_array_argument,
)


def _add_history_paging(parser: argparse.ArgumentParser, *, positions: bool = False) -> None:
    parser.add_argument(
        "--limit", type=int, default=20, metavar="N", help="Revisions per page. Omit for 20."
    )
    cursors = parser.add_mutually_exclusive_group()
    cursors.add_argument(
        "--before",
        type=int,
        metavar="REVISION",
        help="Continue before the revision from the previous page.",
    )
    if positions:
        cursors.add_argument(
            "--before-position",
            type=int,
            metavar="ROW",
            help="Continue before the row returned for an irregularly numbered Memory history.",
        )
    parser.add_argument(
        "--all", action="store_true", help="Read every matching revision, including older pages."
    )


def _add_tool_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    tool_parser = subparsers.add_parser(
        "tool",
        help=AREA_HELP["tool"],
        description=AREA_HELP["tool"],
    )
    tool_subparsers = tool_parser.add_subparsers(dest="command", required=True)
    _add_command_parser(tool_subparsers, "list", TOOL_HELP["list"], example="tool list")
    show = _add_command_parser(
        tool_subparsers,
        "show",
        "Show one public Tool's catalog entry, readiness and activation rules",
        example="tool show web_search",
    )
    show.add_argument("name", metavar="<tool-name>", help="Exact Tool name from tool list")


def _add_extensions_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    extensions_parser = subparsers.add_parser(
        "extensions",
        help=AREA_HELP["extensions"],
        description=(
            "Inspect and manage Extensions. Use an action followed by the Extension name. "
            "Discover managed operations with vbot extensions operations <name>, then use "
            "vbot extensions run <name> <operation> --help. Put vBot target and output options "
            "before the operation; all following arguments belong to it."
        ),
    )
    commands = extensions_parser.add_subparsers(dest="command", required=True)
    for action, description in (
        ("list", "List loaded, failed and disabled Extensions"),
        ("reload", "Reload all Extensions and check their load results"),
        ("enable", "Enable an Extension and verify that it loads"),
        ("disable", "Disable an Extension"),
        ("show", "Show an Extension's settings and schema"),
        ("set", "Set an Extension setting; secret fields go to the Secret Store"),
        ("operations", "List an Extension's managed operations"),
        ("run", "Run an Extension operation; put vBot options before the operation"),
    ):
        leaf = _add_command_parser(commands, action, description)
        leaf.set_defaults(stdin=False, rest=[])
        if action in {"list", "reload", "enable", "disable"}:
            leaf.set_defaults(selector=action)
            if action in {"enable", "disable"}:
                leaf.add_argument(
                    "rest",
                    nargs=1,
                    metavar="<extension-name>",
                    help="Extension name from extensions list",
                )
        else:
            leaf.add_argument(
                "selector", metavar="<extension-name>", help="Extension name from extensions list"
            )
        if action == "set":
            leaf.add_argument("field", help="Setting field from extensions show")
            leaf.add_argument(
                "value", nargs="?", help="New value; with --stdin, read it from stdin"
            )
            leaf.add_argument(
                "--stdin", action="store_true", help="Read the value from UTF-8 stdin"
            )
        elif action == "run":
            leaf.add_argument("operation", help="Operation from extensions operations <name>")
            leaf.add_argument("rest", nargs=argparse.REMAINDER, help="Operation arguments")


def _add_prompt_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    prompt_parser = subparsers.add_parser(
        "prompt",
        help=AREA_HELP["prompt"],
        description=AREA_HELP["prompt"],
    )
    prompt_subparsers = prompt_parser.add_subparsers(dest="command", required=True)

    list_parser = _add_command_parser(
        prompt_subparsers, "list", PROMPT_HELP["list"], example="prompt list"
    )
    _add_prompt_scope_argument(list_parser)
    show = _add_command_parser(
        prompt_subparsers,
        "show",
        "Read one complete prompt block before editing",
        example="prompt show core:tools",
    )
    show.add_argument("block_id", metavar="<block-id>", help="Exact block id from prompt list")
    _add_prompt_scope_argument(show)

    update_parser = _add_command_parser(
        prompt_subparsers,
        "update",
        PROMPT_HELP["update"],
        example="prompt update core:tools --file tools.md",
    )
    update_parser.add_argument(
        "block_id", metavar="<block-id>", help="Editable prompt block id, for example core:tools"
    )
    content_group = update_parser.add_mutually_exclusive_group(required=True)
    content_group.add_argument("--content", help="New block content as inline text")
    _add_text_file_argument(content_group, content="block content")
    _add_prompt_scope_argument(update_parser)

    reset_parser = _add_command_parser(
        prompt_subparsers, "reset", PROMPT_HELP["reset"], example="prompt reset core:tools"
    )
    reset_parser.add_argument(
        "block_id", metavar="<block-id>", help="Editable prompt block id, for example core:tools"
    )
    _add_prompt_scope_argument(reset_parser)

    create_parser = _add_command_parser(
        prompt_subparsers,
        "create",
        PROMPT_HELP["create"],
        example='prompt create project-rules --content "Follow the repo rules."',
    )
    create_parser.add_argument("slug", metavar="<slug>", help="Slug for the new user:<slug> block")
    create_content = create_parser.add_mutually_exclusive_group()
    create_content.add_argument("--content", help="Initial block content as inline text")
    _add_text_file_argument(create_content, content="initial content")
    create_parser.add_argument(
        "--position", type=int, metavar="<index>", help="0-based layout insertion position"
    )
    _add_prompt_scope_argument(create_parser)

    remove_parser = _add_command_parser(
        prompt_subparsers,
        "remove",
        PROMPT_HELP["remove"],
        example="prompt remove user:project-rules",
    )
    remove_parser.add_argument("block_id", metavar="<block-id>", help="Custom user: block id")
    _add_prompt_scope_argument(remove_parser)

    layout_parser = _add_command_parser(
        prompt_subparsers,
        "set-layout",
        PROMPT_HELP["set-layout"],
        example='prompt layout set --layout-json \'[{"id":"core:tools","enabled":true}]\'',
    )
    layout_parser.add_argument(
        "--layout-json",
        required=True,
        type=_json_array_argument,
        metavar="<json-array>",
        help="Ordered [{id, enabled}] layout",
    )
    _add_prompt_scope_argument(layout_parser)

    reset_layout_parser = _add_command_parser(
        prompt_subparsers,
        "reset-layout",
        PROMPT_HELP["reset-layout"],
        example="prompt layout reset --scope agent:assistant",
    )
    _add_prompt_scope_argument(reset_layout_parser)

    preview_parser = _add_command_parser(
        prompt_subparsers, "preview", PROMPT_HELP["preview"], example="prompt preview assistant"
    )
    preview_parser.add_argument(
        "agent",
        metavar="<agent>",
        help="Agent whose system prompt to render, as agent or agent@project",
    )
    _add_prompt_scope_argument(preview_parser, preview=True)
    preview_parser.add_argument(
        "--include-tools",
        action="store_true",
        help="Show callable Tool definitions and token estimates",
    )
    preview_parser.add_argument(
        "--include-blocks",
        action="store_true",
        help="Show block owners, text and inclusion in the prompt",
    )


def _add_prompt_scope_argument(parser: argparse.ArgumentParser, *, preview: bool = False) -> None:
    parser.add_argument(
        "--scope",
        default=None if preview else "default",
        metavar="<default|agent:id>",
        help=(
            "Omit for the Agent's effective prompt. Use --scope default for the defaults."
            if preview
            else "Editable prompt scope (default: default)"
        ),
    )


def _add_log_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    log_parser = subparsers.add_parser(
        "log",
        help=AREA_HELP["log"],
        description=AREA_HELP["log"],
    )
    log_subparsers = log_parser.add_subparsers(dest="command", required=True)
    _add_command_parser(log_subparsers, "list", LOG_HELP["list"], example="log list")
    read_parser = _add_command_parser(
        log_subparsers, "read", LOG_HELP["read"], example="log read 2026-06-11.log"
    )
    read_parser.add_argument("file", metavar="<log-file>", help="Daily log file name from log list")
    read_parser.add_argument(
        "--query",
        help="Match text in the timestamp, level, logger, message or continuation, ignoring case",
    )
    count = read_parser.add_mutually_exclusive_group()
    count.add_argument(
        "--limit",
        type=int,
        help="Print the newest N matching entries. Omit for 100. Zero reads all entries.",
    )
    count.add_argument(
        "--page-size",
        type=int,
        metavar="N",
        help="Show up to N matches on a text-sized page with a continuation for older entries.",
    )
    selection = read_parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--all",
        action="store_true",
        help="Read all matching entries, including full continuations.",
    )
    selection.add_argument(
        "--before",
        type=int,
        metavar="BYTE",
        help="Continue before the byte offset from the previous page.",
    )
    read_parser.add_argument(
        "--cursor",
        metavar="TOKEN",
        help="With --before, verify the file using the previous page's cursor.",
    )
    read_parser.add_argument(
        "--level",
        choices=("debug", "info", "warn", "error", "critical", "unknown"),
        help="Show only this exact log level",
    )


def _add_skill_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    skill_parser = subparsers.add_parser(
        "skill",
        help=AREA_HELP["skill"],
        description=AREA_HELP["skill"],
    )
    skill_subparsers = skill_parser.add_subparsers(dest="command", required=True)
    _add_command_parser(skill_subparsers, "list", SKILL_HELP["list"], example="skill list")

    install = _add_command_parser(
        skill_subparsers,
        "install",
        "Install a complete Skill from an archive, directory or URL",
        example="skill install ./example.skill --scope agent:assistant",
    )
    install.add_argument(
        "source",
        help="Server-local directory/archive, download URL, GitHub, skills.sh or ClawHub link",
    )
    install.add_argument(
        "--scope",
        required=True,
        metavar="<own|global|agent:id>",
        help=(
            "own selects this Run's Identity Agent; global or agent:<id> selects an explicit scope"
        ),
    )
    install.add_argument(
        "--path", help="Exact package directory within the source; use --dry-run to list choices"
    )
    install.add_argument(
        "--ref",
        help="GitHub branch, tag or commit; use the complete value for branches containing '/'",
    )
    install.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect packages and destination conflicts without writing",
    )
    install.add_argument(
        "--replace",
        action="store_true",
        help="Replace an existing package, including local edits; requires --yes",
    )
    install.add_argument(
        "--yes",
        action="store_true",
        help="Confirm complete package replacement when --replace is supplied",
    )

    _add_command_parser(
        skill_subparsers, "inventory", SKILL_HELP["inventory"], example="skill inventory"
    )

    for command in ("disable", "enable"):
        command_parser = _add_command_parser(
            skill_subparsers,
            command,
            SKILL_HELP[command],
            example=f"skill {command} web-research",
        )
        command_parser.add_argument(
            "name",
            metavar="<skill-name-or-id>",
            help="Skill name, or the inventory id when several packages share the name",
        )

    share_parser = _add_command_parser(
        skill_subparsers,
        "share",
        SKILL_HELP["share"],
        example="skill share assistant web-research --to researcher --to coder",
    )
    share_parser.add_argument("agent", metavar="<agent-id>", help="Owning Identity Agent id")
    share_parser.add_argument("name", metavar="<skill-name>", help="Private Skill name to share")
    share_parser.add_argument(
        "--to",
        dest="receivers",
        action="append",
        required=True,
        metavar="<receiver-agent-id>",
        help="Receiver agent id; repeat to share with several agents",
    )

    unshare_parser = _add_command_parser(
        skill_subparsers,
        "unshare",
        SKILL_HELP["unshare"],
        example="skill unshare assistant web-research",
    )
    unshare_parser.add_argument("agent", metavar="<agent-id>", help="Owning Identity Agent id")
    unshare_parser.add_argument("name", metavar="<skill-name>", help="Shared Skill name")

    read_parser = _add_command_parser(
        skill_subparsers, "read", SKILL_HELP["read"], example="skill read --scope global"
    )
    _add_skill_scope_argument(read_parser)
    read_parser.add_argument(
        "name",
        nargs="?",
        metavar="<skill-name>",
        help="Read only this Skill; omission reads the whole editable scope",
    )
    inspect = _add_command_parser(
        skill_subparsers,
        "inspect",
        "Read one exact source package from the inventory",
        example="skill inspect <inventory-id>",
    )
    inspect.add_argument(
        "id",
        metavar="<inventory-id>",
        help="Exact id from skill inventory, including read-only sources",
    )

    for command in ("create", "update"):
        command_parser = _add_command_parser(
            skill_subparsers,
            command,
            SKILL_HELP[command],
            example=f"skill {command} web-research --scope agent:assistant --file SKILL.md",
        )
        command_parser.add_argument("name", metavar="<skill-name>", help="Skill directory name")
        content_group = command_parser.add_mutually_exclusive_group(required=True)
        content_group.add_argument("--content", help="Complete SKILL.md content as inline text")
        _add_text_file_argument(content_group, content="SKILL.md")
        command_parser.add_argument("--source", help="Provenance label")
        _add_skill_scope_argument(command_parser)

    delete_parser = _add_command_parser(
        skill_subparsers,
        "delete",
        SKILL_HELP["delete"],
        example="skill delete web-research --scope global",
    )
    delete_parser.add_argument("name", metavar="<skill-name>", help="Skill directory name")
    _add_skill_scope_argument(delete_parser)

    write_parser = _add_command_parser(
        skill_subparsers,
        "write-file",
        SKILL_HELP["write-file"],
        example=(
            "skill file write web-research references/schema.md --scope global --file schema.md"
        ),
    )
    write_parser.add_argument("name", metavar="<skill-name>", help="Skill directory name")
    write_parser.add_argument("path", metavar="<relative-path>", help="Path inside the Skill")
    write_content = write_parser.add_mutually_exclusive_group(required=True)
    write_content.add_argument("--content", help="File content as inline text")
    _add_text_file_argument(write_content, content="content")
    _add_skill_scope_argument(write_parser)

    remove_file_parser = _add_command_parser(
        skill_subparsers,
        "remove-file",
        SKILL_HELP["remove-file"],
        example="skill file remove web-research references/schema.md --scope global --yes",
    )
    remove_file_parser.add_argument("name", metavar="<skill-name>", help="Skill directory name")
    remove_file_parser.add_argument("path", metavar="<relative-path>", help="Path inside the Skill")
    remove_file_parser.add_argument("--yes", action="store_true", help="Confirm removal")
    _add_skill_scope_argument(remove_file_parser)

    history_parser = _add_command_parser(
        skill_subparsers,
        "history",
        SKILL_HELP["history"],
        example="skill history web-research --scope agent:assistant",
    )
    history_parser.add_argument(
        "name", nargs="?", metavar="<skill-name>", help="Only changes of this Skill"
    )
    _add_history_paging(history_parser)
    _add_skill_scope_argument(history_parser)

    revert_parser = _add_command_parser(
        skill_subparsers,
        "revert",
        SKILL_HELP["revert"],
        example="skill revert 14 --scope agent:assistant",
    )
    revert_parser.add_argument(
        "revisions",
        type=int,
        nargs="+",
        metavar="<revision>",
        help="Revision numbers from the history command",
    )
    _add_skill_scope_argument(revert_parser)

    archived_parser = _add_command_parser(
        skill_subparsers,
        "archived",
        SKILL_HELP["archived"],
        example="skill archived --scope agent:assistant",
    )
    _add_skill_scope_argument(archived_parser)

    restore_parser = _add_command_parser(
        skill_subparsers,
        "restore",
        SKILL_HELP["restore"],
        example="skill restore <archive-id> --scope agent:assistant",
    )
    restore_parser.add_argument(
        "archive_id", metavar="<archive-id>", help="Archive id from skill archived"
    )
    _add_skill_scope_argument(restore_parser)

    purge_parser = _add_command_parser(
        skill_subparsers,
        "purge",
        SKILL_HELP["purge"],
        example="skill purge <archive-id> --scope agent:assistant --yes",
    )
    purge_parser.add_argument(
        "archive_id", metavar="<archive-id>", help="Archive id from skill archived"
    )
    purge_parser.add_argument("--yes", action="store_true", help="Confirm permanent deletion")
    _add_skill_scope_argument(purge_parser)

    for command in ("pin", "unpin"):
        pin_parser = _add_command_parser(
            skill_subparsers,
            command,
            SKILL_HELP[command],
            example=f"skill {command} web-research --scope agent:assistant",
        )
        pin_parser.add_argument("name", metavar="<skill-name>", help="Skill directory name")
        _add_skill_scope_argument(pin_parser)


def _add_skill_scope_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--scope",
        required=True,
        metavar="<global|agent:id>",
        help="Editable global or private Identity Agent Skill scope",
    )


def _add_memory_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    memory_parser = subparsers.add_parser(
        "memory",
        help=AREA_HELP["memory"],
        description=AREA_HELP["memory"],
    )
    memory_subparsers = memory_parser.add_subparsers(dest="command", required=True)

    list_parser = _add_command_parser(
        memory_subparsers, "list", MEMORY_HELP["list"], example="memory list assistant"
    )
    _add_memory_agent_argument(list_parser, scope_default=None)

    add_parser = _add_command_parser(
        memory_subparsers,
        "add",
        MEMORY_HELP["add"],
        example='memory add assistant --scope user --content "Prefers concise answers"',
    )
    _add_memory_agent_argument(add_parser)
    _add_memory_content_arguments(add_parser)

    replace_parser = _add_command_parser(
        memory_subparsers,
        "replace",
        MEMORY_HELP["replace"],
        example='memory replace assistant 3 --content "Updated preference"',
    )
    _add_memory_agent_argument(replace_parser)
    replace_parser.add_argument(
        "entry_id", type=int, metavar="<entry-id>", help="Entry id from memory list"
    )
    _add_memory_content_arguments(replace_parser)

    remove_parser = _add_command_parser(
        memory_subparsers,
        "remove",
        MEMORY_HELP["remove"],
        example="memory remove assistant 3",
    )
    _add_memory_agent_argument(remove_parser)
    remove_parser.add_argument(
        "entry_id", type=int, metavar="<entry-id>", help="Entry id from memory list"
    )

    history_parser = _add_command_parser(
        memory_subparsers,
        "history",
        MEMORY_HELP["history"],
        example="memory history assistant --limit 10",
    )
    _add_memory_owner_argument(history_parser)
    history_parser.add_argument(
        "--scope", choices=("agent", "user", "project"), help="Only changes of this memory scope"
    )
    _add_history_paging(history_parser, positions=True)

    show_parser = _add_command_parser(
        memory_subparsers, "show", MEMORY_HELP["show"], example="memory show assistant 12"
    )
    _add_memory_owner_argument(show_parser)
    show_parser.add_argument(
        "revision", type=int, metavar="<revision>", help="Revision number from memory history"
    )

    diff_parser = _add_command_parser(
        memory_subparsers, "diff", MEMORY_HELP["diff"], example="memory diff assistant 12"
    )
    _add_memory_owner_argument(diff_parser)
    diff_parser.add_argument(
        "from_revision",
        type=int,
        metavar="<from-revision>",
        help="Revision number from memory history",
    )
    diff_parser.add_argument(
        "to_revision",
        type=int,
        nargs="?",
        metavar="<to-revision>",
        help="Compare with this revision instead of the current entries",
    )

    revert_parser = _add_command_parser(
        memory_subparsers, "revert", MEMORY_HELP["revert"], example="memory revert assistant 14"
    )
    _add_memory_owner_argument(revert_parser)
    revert_parser.add_argument(
        "revisions",
        type=int,
        nargs="+",
        metavar="<revision>",
        help="Revision numbers from the history command",
    )


def _add_librarian_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    librarian_parser = subparsers.add_parser(
        "librarian",
        help=AREA_HELP["librarian"],
        description=AREA_HELP["librarian"],
    )
    commands = librarian_parser.add_subparsers(dest="command", required=True)
    status_parser = _add_command_parser(
        commands, "status", LIBRARIAN_HELP["status"], example="librarian status assistant"
    )
    status_parser.add_argument(
        "agent",
        nargs="?",
        metavar="<agent-id>",
        help="Identity Agent id; without it, the recent passes over all agents",
    )
    status_parser.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help=(
            "Show up to N retained passes per page. Omit paging flags for the latest 20 "
            "across Agents or all retained passes of the selected Agent."
        ),
    )
    run_parser = _add_command_parser(
        commands, "run", LIBRARIAN_HELP["run"], example="librarian run assistant"
    )
    run_parser.add_argument("agent", metavar="<agent-id>", help="Identity Agent id")
    undo_parser = _add_command_parser(commands, "undo", LIBRARIAN_HELP["undo"])
    undo_parser.add_argument("agent", metavar="<agent-id>", help="Identity Agent id")
    selection = undo_parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--pass-id", metavar="<id>", help="Pass id printed by librarian status")
    selection.add_argument(
        "--started-at",
        metavar="<timestamp>",
        help="Exact ISO 8601 start timestamp from librarian status when it identifies one pass",
    )
    undo_parser.add_argument(
        "--json", action="store_true", help="Print the resulting status as JSON"
    )


def _add_memory_agent_argument(
    parser: argparse.ArgumentParser, *, scope_default: str | None = "agent"
) -> None:
    _add_memory_owner_argument(parser)
    parser.add_argument(
        "--scope",
        choices=("agent", "user", "project"),
        default=None,
        help=(
            "Omit for both personal scopes, or the Project scope with --project."
            if scope_default is None
            else "Memory scope to change. Omit for agent, or for project with --project."
        ),
    )


def _add_memory_owner_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "agent", metavar="<id>", help="Identity Agent id, or Project id with --project"
    )
    parser.add_argument(
        "--project",
        action="store_true",
        help="Select shared Project Memory for this id; the scope is project",
    )


def _add_memory_content_arguments(parser: argparse.ArgumentParser) -> None:
    content_group = parser.add_mutually_exclusive_group(required=True)
    content_group.add_argument("--content", help="Entry text as inline content")
    _add_text_file_argument(content_group, content="entry text")

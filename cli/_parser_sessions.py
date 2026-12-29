"""CLI grammar for Sessions and the archive."""

from __future__ import annotations

import argparse

from cli._pagination import decode_cursor
from cli._parser_agents import DEFAULT_CHAT_AGENT
from cli._parser_approvals import add_session_permission_parsers
from cli._parser_common import (
    ARCHIVE_HELP,
    AREA_HELP,
    PERMANENT_DELETE_HELP,
    SESSION_HELP,
    _add_command_parser,
    _add_ssh_directory,
    _add_wait_argument,
    _json_object_argument,
)
from core.providers.reasoning import THINKING_EFFORT_ORDER
from core.sessions import ARCHIVE_KINDS

# The session.list RPC caps each page independently of the CLI's text budget.
_SESSION_LIST_MAX_LIMIT = 100


def _session_list_limit(value: str) -> int:
    expected = f"expected an integer from 1 to {_SESSION_LIST_MAX_LIMIT}"
    try:
        limit = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(expected) from None
    if not 1 <= limit <= _SESSION_LIST_MAX_LIMIT:
        raise argparse.ArgumentTypeError(
            f"{expected}, got {limit}. Retry with --limit {_SESSION_LIST_MAX_LIMIT}. "
            "If the result includes a cursor, pass it with --cursor for the next page."
        )
    return limit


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
        type=_session_list_limit,
        default=40,
        help=(
            f"Sessions per page, 1 to {_SESSION_LIST_MAX_LIMIT} (default 40). "
            "Text output can use a smaller page."
        ),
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

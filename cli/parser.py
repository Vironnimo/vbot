"""Public CLI parser entrypoint; area builders own their command grammar."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from difflib import get_close_matches
from typing import NoReturn, override

from cli._pagination import add_list_paging, prepare_list_paging
from cli._parser_agent_secrets import _add_agent_secrets_parsers
from cli._parser_agents import _add_agent_parsers, _add_project_parsers
from cli._parser_approvals import _add_approval_parsers, add_permission_profile_parsers
from cli._parser_channels import _add_channel_parsers
from cli._parser_chat import _add_chat_parser, _add_tui_parser
from cli._parser_common import AREA_HELP
from cli._parser_connections import (
    _add_model_parsers,
    _add_provider_parsers,
    _add_task_model_parsers,
)
from cli._parser_content import (
    _add_extensions_parsers,
    _add_librarian_parsers,
    _add_log_parsers,
    _add_memory_parsers,
    _add_prompt_parsers,
    _add_skill_parsers,
    _add_tool_parsers,
)
from cli._parser_data_store import _add_data_store_parsers
from cli._parser_external import add_external_parsers
from cli._parser_lifecycle import (
    _add_application_parsers,
    _add_autostart_parsers,
    _add_desktop_parsers,
    _add_doctor_parsers,
    _add_home_parser,
    _add_server_parsers,
    _add_uninstall_parser,
    _add_update_parsers,
    _add_wakeword_parsers,
)
from cli._parser_operations import (
    _add_config_parsers,
    _add_cron_parsers,
    _add_debug_parsers,
    _add_devices_parsers,
    _add_performance_parsers,
    _add_statistics_parsers,
    add_background_status_parsers,
)
from cli._parser_service import add_service_parser
from cli._parser_sessions import _add_archive_parsers, _add_session_parsers
from cli._parser_setup import add_setup_parser
from cli._progress import color_enabled, status_line
from cli._recovery import format_command, suggest_options
from core.utils.config import DEFAULT_PORT

AREA_ALIASES = {
    "agents": "agent",
    "projects": "project",
    "sessions": "session",
    "archives": "archive",
    "channels": "channel",
    "tools": "tool",
    "prompts": "prompt",
    "logs": "log",
    "providers": "provider",
    "models": "model",
    "skills": "skill",
    "task-models": "task-model",
    "extension": "extensions",
    "device": "devices",
    "perf": "performance",
    "agent-secret": "agent-secrets",
}


class _CliParser(argparse.ArgumentParser):
    """Give discovery and syntax errors the same command-oriented vocabulary."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("allow_abbrev", False)
        if "color" not in kwargs:
            # Help follows the CLI's color rule rather than Python's own, which would
            # also color a pipe under FORCE_COLOR. Subparsers inherit the decision;
            # a GUI process may have no stdout at all.
            kwargs["color"] = sys.stdout is not None and color_enabled(sys.stdout)
        super().__init__(*args, **kwargs)
        self._error_help_path = self.prog
        self._json_errors = False
        self._unknown_options: list[str] = []
        self._selected_parser = self
        self.set_defaults(_command_path=self.prog.removeprefix("vbot "))
        self.add_argument(
            "--output",
            choices=("auto", "human", "plain"),
            default=argparse.SUPPRESS,
            help=(
                "Presentation: auto uses readable terminal output; human also in pipes; "
                "plain preserves data output without progress or extra summaries"
            ),
        )

    @override
    def add_subparsers(self, **kwargs):
        kwargs.setdefault("metavar", "<command>")
        kwargs.setdefault("title", "commands")
        return super().add_subparsers(**kwargs)

    @override
    def error(self, message: str) -> NoReturn:
        help_path = getattr(self, "_error_help_path", self.prog)
        selected = self._selected_parser
        unknown = list(dict.fromkeys(selected._unknown_options))
        if message.startswith("unrecognized arguments:"):
            # Unconsumed values can be credentials. Name the bad flags, not their payloads.
            message = (
                "unrecognized options: " + ", ".join(unknown)
                if unknown
                else ("unexpected extra arguments; check the positional arguments in help")
            )
        hints = []
        for option in unknown[:3]:
            matches = suggest_options(option, selected._option_string_actions)
            if matches:
                hints.append(f"For {option}, did you mean {', '.join(matches)}?")
        details = "\n".join(
            [message, *hints, "No command was executed.", f"Help: {help_path} --help"]
        )
        if self._json_errors:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "invalid_arguments",
                            "message": message,
                            "help": f"{help_path} --help",
                            "hints": hints,
                        },
                    }
                )
            )
        self.exit(2, f"{status_line('error', details, stream=sys.stderr)}\n")

    @override
    def _parse_optional(self, arg_string):
        result = super()._parse_optional(arg_string)
        # A list of (action, option string, separator, explicit argument) interpretations.
        if result is not None and all(item[0] is None for item in result):
            self._unknown_options.append(arg_string.split("=", 1)[0])
        return result

    @override
    def _check_value(self, action, value) -> None:
        if isinstance(action, argparse._SubParsersAction) and value not in action.choices:
            matches = get_close_matches(value, action.choices, n=1)
            hint = f" Did you mean '{matches[0]}'?" if matches else ""
            raise argparse.ArgumentError(action, f"unknown command '{value}'.{hint}")
        try:
            super()._check_value(action, value)
        except argparse.ArgumentError as error:
            choices = [str(choice) for choice in action.choices or ()]
            matches = get_close_matches(str(value), choices, n=3, cutoff=0.7)
            hint = f" Did you mean {', '.join(matches)}?" if matches else ""
            raise argparse.ArgumentError(action, error.message + hint) from None


_AREA_BUILDERS: dict[str, Callable[[argparse._SubParsersAction[argparse.ArgumentParser]], None]] = {
    "server": _add_server_parsers,
    "desktop": _add_desktop_parsers,
    "wakeword": _add_wakeword_parsers,
    "home": _add_home_parser,
    "update": _add_update_parsers,
    "rollback": _add_update_parsers,
    "application": _add_application_parsers,
    "uninstall": _add_uninstall_parser,
    "autostart": _add_autostart_parsers,
    "agent": _add_agent_parsers,
    "project": _add_project_parsers,
    "session": _add_session_parsers,
    "archive": _add_archive_parsers,
    "chat": _add_chat_parser,
    "tui": _add_tui_parser,
    "setup": add_setup_parser,
    "service": add_service_parser,
    "data-store": _add_data_store_parsers,
    "external": add_external_parsers,
    "agent-secrets": _add_agent_secrets_parsers,
    "approvals": _add_approval_parsers,
    "permission-profiles": add_permission_profile_parsers,
    "channel": _add_channel_parsers,
    "tool": _add_tool_parsers,
    "prompt": _add_prompt_parsers,
    "log": _add_log_parsers,
    "provider": _add_provider_parsers,
    "model": _add_model_parsers,
    "task-model": _add_task_model_parsers,
    "skill": _add_skill_parsers,
    "memory": _add_memory_parsers,
    "librarian": _add_librarian_parsers,
    "extensions": _add_extensions_parsers,
    "automation": _add_cron_parsers,
    "devices": _add_devices_parsers,
    "statistics": _add_statistics_parsers,
    "config": _add_config_parsers,
    "debug": _add_debug_parsers,
    "performance": _add_performance_parsers,
    "activity": add_background_status_parsers,
    "recall": add_background_status_parsers,
    "doctor": _add_doctor_parsers,
}


def build_parser() -> argparse.ArgumentParser:
    """Build the complete discoverable command tree without executing commands."""

    return _build_parser(None)


def _build_parser(area: str | None) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = _CliParser(
        prog="vbot",
        description=(
            "Manage vBot: vbot <area> <command> [target] [options]. "
            "Examples: vbot server restart; vbot provider list; vbot provider connect openai. "
            "Commands can have further subcommands. Options refine the action. "
            "Collection names also accept their plural, e.g. vbot providers list."
        ),
        epilog=(
            "Start with vbot <area> --help, then vbot <area> <command> --help. "
            "Use vbot config list [prefix] to discover Settings and vbot config describe <path> "
            "to inspect a setting before changing it. Put --url (or --host and --port) and "
            "--data-dir before the area or after the action, where that command accepts them; "
            "keep the same target on follow-up calls. Read mutation results for saved state "
            "and pending work; exit 0 alone does not prove runtime readiness. "
            "For a script, pass --json before the area, between command names, or at "
            "the action. Help shows which commands support JSON."
        ),
    )
    subparsers = parser.add_subparsers(dest="area", required=True, title="areas", metavar="<area>")
    builder = _AREA_BUILDERS.get(area) if area is not None else None
    root_help_only = area in ("--help", "-h")
    if root_help_only:
        # Keep the full tree's order, without creating unused command parsers.
        for name in _AREA_BUILDERS:
            subparsers.add_parser(name, help=AREA_HELP[name])
    elif builder is None:
        # Full discovery and unknown areas need every command for suggestions.
        # Some builders register two areas (update/rollback and activity/recall).
        for register in dict.fromkeys(_AREA_BUILDERS.values()):
            register(subparsers)
    else:
        builder(subparsers)
    help_parser = subparsers.add_parser("help", help="Show help for any command path")
    help_parser.add_argument("path", nargs="*", help="Command path, e.g. skill create")
    if not root_help_only:
        add_list_paging(parser)
        _add_json_output(parser)
    return parser


def _add_json_output(parser: argparse.ArgumentParser) -> None:
    """Register machine output at command leaves, preserving existing JSON formats."""
    group = next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)
    if group is not None:
        for child in dict.fromkeys(group.choices.values()):
            _add_json_output(child)
    elif (
        parser.prog
        not in {
            "vbot desktop",
            "vbot help",
            "vbot tui",
            "vbot application tray",
            "vbot devices pair",
        }
        and "--json" not in parser._option_string_actions
    ):
        parser.add_argument(
            "--json",
            action="store_true",
            dest="_structured_output",
            help="Print one JSON result for scripts (ok, result or error).",
        )


def _json_in_options(parser: argparse.ArgumentParser, operands: list[str]) -> bool:
    """Recognize JSON before a literal -- or an Extension operation's own arguments."""
    positionals = 0
    index = 0
    while index < len(operands):
        token = operands[index]
        if token == "--json":
            return True
        if token == "--":
            break
        if parser.prog == "vbot extensions run":
            name, separator, _ = token.partition("=")
            action = parser._option_string_actions.get(name)
            if action is not None:
                if (
                    not separator
                    and action.nargs != 0
                    and index + 1 < len(operands)
                    and not operands[index + 1].startswith("-")
                ):
                    index += 1
            elif not token.startswith("-"):
                positionals += 1
                if positionals == 2:
                    break
        index += 1
    return False


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse vBot CLI arguments without prompting for input."""
    tokens = list(sys.argv[1:] if argv is None else argv)
    root_output, root_target, root_error = _take_root_options(tokens)
    help_request = bool(tokens and tokens[0] == "help")
    if help_request:
        tokens.pop(0)
    if tokens and tokens[0] in AREA_ALIASES:
        tokens[0] = AREA_ALIASES[tokens[0]]
    _normalize_extension_operation(tokens)
    parser = _build_parser(tokens[0] if tokens else "--help")
    path, command_end = _select_command(parser, tokens, root_target)
    selected = path[-1]
    machine_errors = "--json" in root_target or _json_in_options(selected, tokens[command_end:])
    for error_parser in path:
        if isinstance(error_parser, _CliParser):
            error_parser._json_errors = machine_errors
    if isinstance(parser, _CliParser) and isinstance(selected, _CliParser):
        parser._error_help_path = selected.prog
        parser._selected_parser = selected
    if root_error:
        parser.error(root_error)
    if tokens and tokens[0] in {"--server", "--restart", "--start", "--stop"}:
        parser.error(
            "Use an area followed by an action, for example: vbot server restart. "
            f"Put target options before the area or after the action (e.g. --port {DEFAULT_PORT}). "
            "Server lifecycle commands run on the machine that owns the server."
        )
    is_group = any(isinstance(action, argparse._SubParsersAction) for action in selected._actions)
    if is_group and tokens[command_end : command_end + 1] == ["--"]:
        selected.error("Place -- after the command path, before the command's positional values.")
    if help_request:
        # A leaf can own a REMAINDER (Extension operations). Never dispatch a help request.
        if is_group and command_end < len(tokens) and tokens[command_end] not in {"--help", "-h"}:
            children = next(
                a for a in selected._actions if isinstance(a, argparse._SubParsersAction)
            )
            token = tokens[command_end]
            matches = get_close_matches(token, children.choices, n=1)
            selected.error(
                "Unknown command in the requested help path."
                + (f" Did you mean '{matches[0]}'?" if matches else "")
            )
        selected.print_help()
        selected.exit()
    if command_end == len(tokens) and is_group:
        if machine_errors:
            selected.error("Choose a command to return a JSON result.")
        tokens.append("--help")
    # Let the selected command own validation and defaults. Inserting before its
    # positionals also keeps Extension operation payloads after their own boundary.
    if tokens[command_end : command_end + 1] in (["--help"], ["-h"]):
        command_end += 1
    if not is_group:
        tokens[command_end:command_end] = root_target
    args = parser.parse_args(tokens)
    prepare_list_paging(selected, args, tokens)
    if getattr(args, "port", None) is not None and not 1 <= args.port <= 65535:
        parser.error("--port requires a number from 1 to 65535")
    if getattr(args, "area", None) == "extensions":
        action = getattr(args, "command", None)
        if action == "set":
            args.rest = ["set", args.field] + ([] if args.value is None else [args.value])
        elif action == "run":
            args.rest = [args.operation, *args.rest]
    if root_output is not None and not hasattr(args, "output"):
        args.output = root_output
    explicit_target = getattr(args, "_target_arguments", {})
    for field, upper in (
        ("temperature", 2),
        ("top_p", 1),
        ("default_temperature", 2),
        ("default_top_p", 1),
    ):
        number = getattr(args, field, None)
        if number is not None and not 0 <= number <= upper:
            parser.error(f"--{field.replace('_', '-')} requires a number from 0 to {upper}")
    if hasattr(args, "address"):
        _take_server_address(parser, args, explicit_target)
    if getattr(args, "url", None) is not None and {"host", "port"} & explicit_target.keys():
        parser.error("the server address already names the host and port; drop --host and --port")
    for clear, value in (
        ("clear_model", "model"),
        ("clear_fallback_models", "fallback_models"),
        ("clear_temperature", "temperature"),
        ("clear_top_p", "top_p"),
        ("clear_thinking_effort", "thinking_effort"),
        ("clear_compaction_policy", "compaction_policy"),
        ("default_workspace", "workspace"),
        ("clear_project", "project"),
        ("clear_default_agent", "default_agent"),
        ("clear_default_model", "default_model"),
        ("clear_default_temperature", "default_temperature"),
        ("clear_default_top_p", "default_top_p"),
        ("clear_default_thinking_effort", "default_thinking_effort"),
    ):
        if getattr(args, clear, False) and getattr(args, value, None) is not None:
            parser.error(
                f"--{clear.replace('_', '-')} cannot be combined with --{value.replace('_', '-')}"
            )
    if getattr(args, "ssh", None) and "@" in (getattr(args, "agent", None) or ""):
        parser.error(
            "--ssh selects a directory for an Identity Agent; a Project Agent uses its Project"
        )
    if getattr(args, "area", None) == "chat":
        _check_chat_arguments(parser, args)
    if (
        (args.area == "tui" and args.project is not None)
        or (args.area == "chat" and args.open_tui and args.working_project is not None)
    ) and "@" in (args.agent or ""):
        parser.error(
            "A Project Agent works in its own Project. Omit --project or choose an Identity Agent."
        )
    if args.area == "wakeword" and args.command == "set":
        has_target = any(value is not None for value in (args.agent, args.session, args.session_id))
        if args.reset and has_target:
            parser.error("--reset cannot be combined with --agent, --session or --session-id")
        if not args.reset and not has_target:
            parser.error("wakeword set needs --session, --session-id, --agent or --reset")
    if args.area == "session" and args.command == "search":
        if args.limit is not None and not 1 <= args.limit <= 200:
            parser.error("session search --limit must be between 1 and 200")
        if args.after_entry is not None and (
            args.all or args.limit is not None or args.cursor is not None
        ):
            parser.error(
                "--after-entry continues a legacy search. Use the returned --cursor with "
                "--limit, or start with --all."
            )
        if args.all and args.cursor is not None:
            parser.error(
                "--all starts at the beginning. Omit --cursor or continue one page without --all."
            )
    if machine_errors and args.area == "uninstall" and (not args.uninstall_mode or not args.yes):
        parser.error("uninstall --json requires one removal mode and --yes")
    if machine_errors and args.area == "devices" and args.command == "approve" and not args.yes:
        parser.error(
            "inspect the device with devices pending <code>, then pass --yes to approve it "
            "with --json"
        )
    if args.area == "setup":
        if args.browser and args.command != "open":
            parser.error("--browser is only available with vbot setup or vbot setup open")
        if args.if_needed and args.command != "open":
            parser.error("--if-needed is only available with vbot setup or vbot setup open")
        if args.json and args.command == "open":
            parser.error("--json is only available with vbot setup status or vbot setup finish")
    if getattr(args, "area", None) == "archive" and args.command == "purge":
        _check_archive_purge_selection(parser, args)
    if args.area == "automation" and args.command in {"overview", "activity", "events"}:
        if args.limit is not None and not 1 <= args.limit <= 40:
            parser.error("--limit takes 1 to 40 text rows per page")
        if args.all and args.cursor is not None:
            parser.error("--all starts at the beginning. Omit --cursor to read every row.")
        if args.json and args.limit is not None:
            parser.error("--limit selects text rows. Omit --limit for the full JSON report.")
    if (
        args.area == "automation"
        and args.command == "runs"
        and args.all
        and args.before is not None
    ):
        parser.error("--all starts with the newest Run. Omit --before to read every matching Run.")
    if args.area in {"update", "rollback", "application"}:
        from cli._parser_lifecycle import check_application_arguments

        check_application_arguments(parser, args)
    return args


def _take_server_address(
    parser: argparse.ArgumentParser, args: argparse.Namespace, explicit: Mapping[str, object]
) -> None:
    """Make the ``<url>`` of ``devices pair`` and ``devices logout`` the command's target.

    ``--url`` names the same target; both may be given when they agree. Without
    either, ``VBOT_SERVER_URL`` or ``--host``/``--port`` must name the server.
    """
    from cli._server_target import parse_server_url, selected_server_url

    address = args.address
    del args.address
    if address is None:
        if selected_server_url(args) is None and not {"host", "port"} & explicit.keys():
            parser.error(
                "name the server's address, for example: "
                f"vbot {args._command_path} https://vbot.example.com"
            )
        return
    if (
        args.url is not None
        and parse_server_url(args.url).origin != parse_server_url(address).origin
    ):
        parser.error("<url> and --url name different servers. Pass the intended server once.")
    args.url = address
    args._target_arguments = {**explicit, "url": address}


def _take_root_options(
    tokens: list[str],
) -> tuple[str | None, list[str], str | None]:
    """Defer errors until the selected command's output mode is known."""
    output = None
    error = None
    target: list[str] = []
    while tokens:
        option, separator, value = tokens[0].partition("=")
        if tokens[0] == "--json":
            target.append(tokens.pop(0))
            continue
        if option not in {"--output", "--host", "--port", "--url", "--data-dir"}:
            break
        tokens.pop(0)
        if not separator:
            if not tokens or tokens[0].startswith("--"):
                error = error or f"{option} requires a value"
                continue
            value = tokens.pop(0)
        if option == "--output":
            if value not in {"auto", "human", "plain"}:
                error = error or "--output requires auto, human, or plain"
            output = value
        else:
            target.extend([f"{option}={value}"] if separator else [option, value])
    return output, target, error


def _check_archive_purge_selection(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """A purge names its entries or selects them with --all, never both.

    The errors never offer an --all command: deleting a whole selection stays the
    caller's explicit choice, so they point to the list and to deleting by id.
    """
    filters = [
        option
        for name in ("kind", "agent", "project")
        if getattr(args, name) is not None
        for option in (f"--{name}", getattr(args, name))
    ]
    # The suggested commands reach the server this one named.
    target = tuple(
        item
        for name, value in getattr(args, "_target_arguments", {}).items()
        for item in (f"--{name.replace('_', '-')}", str(value))
    )
    listing = format_command(("vbot", "archive", "list", *filters, *target))
    by_ids = (
        format_command(("vbot", "archive", "purge", *args.entry_ids, "--yes", *target))
        if args.entry_ids
        else " ".join(("vbot archive purge <entry-id>... --yes", format_command(target))).strip()
    )
    if args.all and args.entry_ids:
        parser.error(
            f"archive purge takes entry ids or --all, not both; to delete the named entries, "
            f"run '{by_ids}'"
        )
    if not args.all and not args.entry_ids:
        shown = "the matching entries" if filters else "the entries"
        parser.error(
            f"archive purge needs entry ids or --all; '{listing}' shows {shown} and their "
            f"ids, then run '{by_ids}'"
        )
    if filters and not args.all:
        parser.error(
            f"{', '.join(filters[::2])} only apply with --all; to delete the named entries, "
            f"run '{by_ids}'"
        )


def _check_chat_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Refuse contradicting chat options; decide whether a message-less call opens the TUI.

    Without any message source on an interactive terminal, ``vbot chat`` opens
    the TUI (``args.open_tui``) when its options mean something there: the
    Agent, ``-c``, ``--session`` or ``--project``. Attachments alone are a message.
    """
    if args.slash_command and args.attachments:
        parser.error("--command takes text only. To send files in a message, omit --command")
    if args.ephemeral and args.continue_latest:
        parser.error(
            "--ephemeral starts a new Session, -c continues one; use one of them. "
            "Continue an Ephemeral Session with --session"
        )
    args.open_tui = False
    if args.prompt is not None or args.prompt_file is not None or args.attachments:
        return
    from cli._input import stdin_is_terminal

    if not stdin_is_terminal():
        return
    tui_options = not (
        args.slash_command
        or args.wait is not None
        or args.json
        or args.workspace
        or args.ephemeral
        or args.model is not None
        or args.thinking_effort is not None
        or args.temperature is not None
        or args.top_p is not None
    )
    if tui_options and sys.stdout is not None and sys.stdout.isatty():
        args.open_tui = True
        return
    parser.error("chat needs a message: pass <prompt>, use --file, or pipe it on stdin")


def _select_command(
    parser: argparse.ArgumentParser, tokens: list[str], leaf_options: list[str]
) -> tuple[list[argparse.ArgumentParser], int]:
    """Locate the command through the shared presentation options of its groups."""
    index = 0
    path = [parser]
    while index < len(tokens):
        commands = next(
            (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None
        )
        if commands is None:
            break
        token = tokens[index]
        if token in commands.choices:
            parser = commands.choices[token]
            path.append(parser)
            index += 1
        elif token == "--json":
            leaf_options.append(tokens.pop(index))
        elif token == "--output":
            index += 2 if index + 1 < len(tokens) and not tokens[index + 1].startswith("-") else 1
        elif token.startswith("--output="):
            index += 1
        else:
            break
    return path, index


def _normalize_extension_operation(tokens: list[str]) -> None:
    """Route name-first calls through the same opaque argument boundary as ``run``."""
    if not tokens or tokens[0] != "extensions":
        return
    actions = {
        "list",
        "reload",
        "enable",
        "disable",
        "show",
        "set",
        "operations",
        "run",
    }
    positionals: list[int] = []
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--json":
            index += 1
            continue
        option, separator, _value = token.partition("=")
        if option in {"--host", "--port", "--url", "--data-dir", "--output"}:
            index += 1 if separator else 2
            continue
        if token.startswith("-"):
            break
        positionals.append(index)
        if len(positionals) == 2:
            break
        index += 1
    if not positionals or tokens[positionals[0]] in actions:
        return
    action = "show"
    if len(positionals) == 2:
        operation_index = positionals[1]
        operation = tokens[operation_index]
        action = operation if operation in {"set", "operations"} else "run"
        if action != "run":
            del tokens[operation_index]
    tokens.insert(1, action)

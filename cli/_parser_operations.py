"""CLI grammar for automation, statistics, Settings, and diagnostics."""

from __future__ import annotations

import argparse
from functools import partial

from cli._pagination import decode_cursor
from cli._parser_common import (
    AREA_HELP,
    CONFIG_HELP,
    CRON_DELIVERY_KINDS,
    CRON_HELP,
    CRON_STATUSES,
    DEBUG_HELP,
    DEVICES_HELP,
    PERFORMANCE_HELP,
    STATISTICS_HELP,
    STATISTICS_SECTIONS,
    THINKING_EFFORTS,
    _add_command_parser,
    _add_text_file_argument,
    permissions_argument,
    server_url_argument,
)
from cli.device_pairing import PAIR_WAIT_SECONDS
from core.performance import (
    DEFAULT_ALLOCATION_SECONDS,
    DEFAULT_HEAP_TOP,
    DEFAULT_RECORDING_SECONDS,
    DEFAULT_REPORT_HOURS,
    HISTORY_RETENTION_DAYS,
    MAX_ALLOCATION_SECONDS,
    MAX_HEAP_TOP,
    MAX_LABEL_LENGTH,
    MAX_RECORDING_SECONDS,
)
from core.utils.config import DEFAULT_HOST


def add_background_status_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    for area, command in (("activity", "list"), ("recall", "status")):
        description = AREA_HELP[area]
        group = subparsers.add_parser(area, help=description, description=description)
        actions = group.add_subparsers(dest="command", required=True)
        parser = _add_command_parser(actions, command, description, example=f"{area} {command}")
        parser.add_argument("--json", action="store_true", help="Print the result or error as JSON")
        if area == "activity":
            parser.add_argument("--all", action="store_true", help="Show every reported activity.")
            position = parser.add_mutually_exclusive_group()
            position.add_argument(
                "--cursor",
                type=partial(decode_cursor, scope="activity"),
                help="Continue from the previous page while the activity order still matches.",
            )
            parser.add_argument(
                "--limit", type=int, default=20, help="Activities per page, 1-100. Omit for 20."
            )
            position.add_argument(
                "--offset",
                type=int,
                default=0,
                help="Activities to skip in the current list. Omit for 0.",
            )


def _add_automation_report_options(parser: argparse.ArgumentParser) -> None:
    view = parser.add_mutually_exclusive_group()
    view.add_argument(
        "--json", action="store_true", help="Print the complete server report as JSON"
    )
    view.add_argument(
        "--cursor",
        type=partial(decode_cursor, scope="Automation report"),
        help="Continue the text report after the last shown row. Omit for the first page.",
    )
    size = parser.add_mutually_exclusive_group()
    size.add_argument(
        "--all",
        action="store_true",
        help="Return every report row without shortening. Output can be large.",
    )
    size.add_argument(
        "--limit",
        type=int,
        help="Text rows per page, 1 to 40. Omit for 40.",
    )


def _add_cron_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    cron_parser = subparsers.add_parser(
        "automation",
        help=AREA_HELP["automation"],
        description=AREA_HELP["automation"],
    )
    cron_subparsers = cron_parser.add_subparsers(dest="command", required=True)

    _add_command_parser(cron_subparsers, "list", CRON_HELP["list"], example="automation list")
    show = _add_command_parser(
        cron_subparsers,
        "show",
        "Show an Automation’s trigger, Session rule and saved configuration",
        example="automation show <job-id>",
    )
    show.add_argument("id", metavar="<job-id>", help="Exact id from automation list")

    for action, description in (
        ("activity", "Show unread Automation notifications and their read markers"),
        ("overview", "Show day and week Run counts and upcoming Automation fires"),
    ):
        report = _add_command_parser(
            cron_subparsers, action, description, example=f"automation {action}"
        )
        _add_automation_report_options(report)
    events = _add_command_parser(
        cron_subparsers,
        "events",
        "Find Calendar event ids for an event-triggered Automation",
        example="automation events 2026-12-01 2026-12-07",
    )
    _add_automation_report_options(events)
    events.add_argument(
        "start", metavar="<from>", help="Inclusive start as an ISO date or date-time."
    )
    events.add_argument(
        "end", metavar="<to>", help="End as an ISO date (inclusive) or date-time (exclusive)."
    )
    runs = _add_command_parser(
        cron_subparsers, "runs", "List Automation Runs newest first", example="automation runs"
    )
    runs.add_argument(
        "id",
        nargs="?",
        metavar="<job-id>",
        help="Show this Automation's Runs, including active ones. "
        "Omit for completed Runs across all Automations.",
    )
    runs.add_argument(
        "--failed",
        action="store_true",
        help="Show failed and interrupted Runs across all Automations. Omit for all outcomes.",
    )
    runs.add_argument("--limit", type=int, default=20, help="Runs per page, 1-50. Omit for 20.")
    runs.add_argument(
        "--all", action="store_true", help="Read every page of matching Runs, newest first."
    )
    runs.add_argument(
        "--before",
        type=int,
        help="Continue from the preceding page's next_before. Omit for the newest page.",
    )
    runs.add_argument(
        "--json", action="store_true", help="Print Run records and next_before as JSON"
    )
    mark = _add_command_parser(
        cron_subparsers,
        "mark-read",
        "Mark notifications for one Automation as read",
        example="automation mark-read <job-id> --through 8",
    )
    mark.add_argument("id", metavar="<job-id>", help="Exact id from automation list")
    mark.add_argument(
        "--through",
        type=int,
        help="Mark Run notifications through this run_key from automation runs. "
        "Omit to mark only an alert.",
    )
    mark.add_argument(
        "--alert-at",
        help="Acknowledge the matching unread_alert.at from automation show. "
        "Omit to mark only Runs.",
    )
    convert = _add_command_parser(
        cron_subparsers,
        "convert-to-reminder",
        "Create a Calendar reminder and bind the existing Automation to it",
        example="automation convert-to-reminder <job-id>",
    )
    convert.add_argument(
        "id",
        metavar="<job-id>",
        help="Exact Automation id. In automation show, can_convert_to_reminder "
        "indicates an eligible schedule. For recurring jobs, reminder_fixed_timezone "
        "is the time zone the reminder keeps if the application time zone changes.",
    )

    create_parser = _add_command_parser(
        cron_subparsers,
        "create",
        CRON_HELP["create"],
        example=(
            'automation create builder@vbot --name "Morning news" '
            '--prompt "Check the news" --cron "0 9 * * *"'
        ),
    )
    create_parser.add_argument(
        "agent", metavar="<agent>", help="Agent that runs the job, as agent or agent@project"
    )
    create_parser.add_argument(
        "--name",
        help="Human-readable job name; defaults to the first useful prompt line",
    )
    create_prompt = create_parser.add_mutually_exclusive_group()
    create_prompt.add_argument(
        "--prompt", help="Instruction for the Agent, required except for --task"
    )
    _add_text_file_argument(create_prompt, content="prompt text", dest="prompt_file")
    create_schedule_group = create_parser.add_mutually_exclusive_group(required=True)
    _add_cron_schedule_arguments(create_schedule_group)
    _add_cron_event_time_argument(create_parser)
    create_parser.add_argument(
        "--repeat",
        type=int,
        metavar="<count>",
        help="Maximum future fires; recurring schedules are unlimited when omitted",
    )
    _add_cron_session_argument(create_parser.add_mutually_exclusive_group())
    _add_cron_execution_arguments(create_parser, update=False)
    _add_cron_delivery_arguments(create_parser, update=False)
    _add_cron_email_filter_arguments(create_parser, update=False)
    create_parser.add_argument("--watch", metavar="<command-or-url>", help=_CRON_WATCH_HELP)
    create_parser.add_argument(
        "--watch-runs",
        choices=_CRON_WATCH_RUNS,
        help="When a job with --watch runs: on_change only when the output changed, always at "
        "every due time with the output and the change. Omit for on_change",
    )

    update_parser = _add_command_parser(
        cron_subparsers,
        "update",
        CRON_HELP["update"],
        example='automation update <job-id> --prompt "Check status and report"',
    )
    update_parser.add_argument("id", metavar="<job-id>", help="Automation id to update")
    update_parser.add_argument(
        "--agent", metavar="<agent>", help="Agent that runs the job, as agent or agent@project"
    )
    update_parser.add_argument("--name", help="Replace the human-readable job name")
    update_prompt = update_parser.add_mutually_exclusive_group()
    update_prompt.add_argument(
        "--prompt", help="Replace the instruction for the Agent. Omit to keep it."
    )
    _add_text_file_argument(update_prompt, content="prompt text", dest="prompt_file")
    update_schedule_group = update_parser.add_mutually_exclusive_group()
    _add_cron_schedule_arguments(update_schedule_group)
    _add_cron_event_time_argument(update_parser)
    repeat_group = update_parser.add_mutually_exclusive_group()
    repeat_group.add_argument(
        "--repeat",
        type=int,
        metavar="<count>",
        help="Replace the number of remaining fires",
    )
    repeat_group.add_argument(
        "--clear-repeat",
        action="store_true",
        help="Remove the remaining Run limit from a recurring Automation.",
    )
    session_group = update_parser.add_mutually_exclusive_group()
    _add_cron_session_argument(session_group)
    session_group.add_argument(
        "--clear-session", action="store_true", help="Create a fresh Session for each future fire"
    )
    update_parser.add_argument(
        "--status", choices=CRON_STATUSES, help="Set the job status directly"
    )
    _add_cron_execution_arguments(update_parser, update=True)
    _add_cron_delivery_arguments(update_parser, update=True)
    _add_cron_email_filter_arguments(update_parser, update=True)
    watch_group = update_parser.add_mutually_exclusive_group()
    watch_group.add_argument(
        "--watch",
        metavar="<command-or-url>",
        help=f"{_CRON_WATCH_HELP.removesuffix('. Omit for none')}. Omit to keep the current one",
    )
    watch_group.add_argument(
        "--clear-watch",
        action="store_true",
        help="Remove the watch, so every due time starts a Run",
    )
    update_parser.add_argument(
        "--watch-runs",
        choices=_CRON_WATCH_RUNS,
        help="When the watched job runs: on_change only when the output changed, always at "
        "every due time with the output and the change. Omit to keep the current mode",
    )

    for command in ("delete", "enable", "disable"):
        command_parser = _add_command_parser(
            cron_subparsers, command, CRON_HELP[command], example=f"automation {command} <job-id>"
        )
        command_parser.add_argument("id", metavar="<job-id>", help=f"Automation id to {command}")

    retry_parser = _add_command_parser(
        cron_subparsers,
        "retry-delivery",
        "Retry retained messages after checking the chat for an uncertain send",
        example="automation retry-delivery <job-id>",
    )
    retry_parser.epilog = (
        "With --channel and --chat, select a destination for pending messages blocked by an "
        "unknown or changed platform, including completed jobs. Other messages and the job's "
        "future destination stay unchanged. Without a destination, retry the original targets; "
        "check the chat first because an uncertain send may already be visible. "
        "Prints the retry request and retained counts. Exit 0 on acceptance, 1 on refusal."
    )
    retry_parser.add_argument(
        "id", metavar="<job-id>", help="Automation id from vbot automation list"
    )
    _add_cron_chat_arguments(retry_parser)
    retry_parser.add_argument(
        "--json", action="store_true", help="Print the complete result as JSON"
    )

    secret_parser = _add_command_parser(
        cron_subparsers, "secret", CRON_HELP["secret"], example="automation secret <job-id>"
    )
    secret_parser.epilog = (
        "Prints the URL, secret and request authentication for a webhook event or program task. "
        "Exit 0 when shown or replaced, 1 when the Automation has no request URL or is missing."
    )
    secret_parser.add_argument(
        "id", metavar="<job-id>", help="Exact id of a webhook or program Automation"
    )
    secret_parser.add_argument(
        "--rotate",
        action="store_true",
        help=(
            "Replace the secret; requests that send the old one are refused from then on. "
            "Omit to show the current secret"
        ),
    )


def _add_cron_schedule_arguments(group: argparse._MutuallyExclusiveGroup) -> None:
    group.add_argument(
        "--task",
        action="store_true",
        help="A program sends its own prompt and receives a result for each request",
    )
    group.add_argument(
        "--on-startup",
        choices=("once", "always"),
        help="Run on the next server start or on every start",
    )
    group.add_argument(
        "--cron",
        metavar="<cron-expression>",
        help=(
            "Recurring schedule as exactly five cron fields (minimum one minute), for example "
            '"0 9 * * *"'
        ),
    )
    group.add_argument(
        "--every",
        type=int,
        metavar="<minutes>",
        help="Recurring fixed interval in whole minutes",
    )
    group.add_argument(
        "--at",
        metavar="<iso-datetime>",
        help="One-time schedule as an ISO 8601 datetime",
    )
    group.add_argument(
        "--event",
        metavar="<event-id>",
        help="Run at each occurrence of the event. Find event ids with vbot automation events",
    )
    group.add_argument(
        "--webhook",
        action="store_true",
        help=(
            "Run whenever a request reaches the job's webhook URL; each Run gets the request's "
            "headers and body. The output shows the URL and the secret requests send"
        ),
    )
    group.add_argument(
        "--email",
        metavar="<channel-id>",
        help=(
            "Run whenever this email Channel of the Agent receives a mail; each Run gets the "
            "mail. Narrow it with --email-from and --email-subject; vbot channel list shows "
            "the Channels"
        ),
    )


def _add_cron_email_filter_arguments(parser: argparse.ArgumentParser, *, update: bool) -> None:
    """Which mails start the Runs of an --email job."""
    keep = "Omit to keep the current filter" if update else None
    senders = parser.add_mutually_exclusive_group() if update else parser
    senders.add_argument(
        "--email-from",
        action="append",
        metavar="<address-or-@domain>",
        help=(
            "For --email jobs: match a From header address or domain such as @example.com. "
            "Repeat for several. When trusted authentication servers are configured, they "
            "must also verify the From domain. A From header alone can be forged. "
            + (keep or "Omit for any sender")
        ),
    )
    subject = parser.add_mutually_exclusive_group() if update else parser
    subject.add_argument(
        "--email-subject",
        metavar="<text>",
        help=(
            "For --email jobs: start Runs only for mails whose subject contains this text, "
            "ignoring case. " + (keep or "Omit for any subject")
        ),
    )
    if update:
        senders.add_argument(
            "--clear-email-from", action="store_true", help="Start Runs for mails from any sender"
        )
        subject.add_argument(
            "--clear-email-subject", action="store_true", help="Start Runs for any subject"
        )


_CRON_WATCH_HELP = (
    "Before each Run, run this command or read this page, and start the Run only when its "
    "output changed since the last check (see --watch-runs); the Run gets the change. An "
    "http:// or https:// "
    "address is read as a page; anything else runs in the host shell (PowerShell on Windows, "
    "bash elsewhere). Only for --cron and --every jobs. Omit for none"
)
_CRON_WATCH_RUNS = ("on_change", "always")


def _add_cron_execution_arguments(parser: argparse.ArgumentParser, *, update: bool) -> None:
    """Explicit working context and Run-only overrides, shared by create and update."""
    parser.add_argument(
        "--notification-policy",
        choices=("all", "errors", "muted"),
        help="Choose which Automation results need attention in vBot",
    )
    project = parser.add_mutually_exclusive_group()
    project.add_argument(
        "--working-project",
        metavar="<project-id>",
        help="Fix the Project for new Sessions of an Identity Agent. "
        + (
            "Omit to keep the choice"
            if update
            else "Omit to fix the Agent's current default Project"
        ),
    )
    project.add_argument(
        "--no-project",
        action="store_true",
        help="Run new Sessions of an Identity Agent in its Workspace; the choice stays fixed",
    )
    model = parser.add_mutually_exclusive_group()
    model.add_argument(
        "--model",
        metavar="<provider/model>",
        help="Model for this job's Runs only. "
        + ("Omit to keep the override" if update else "Omit to inherit the Session or Agent Model"),
    )
    if update:
        model.add_argument(
            "--clear-model", action="store_true", help="Inherit the Session or Agent Model again"
        )
    thinking = parser.add_mutually_exclusive_group()
    thinking.add_argument(
        "--thinking-effort",
        choices=THINKING_EFFORTS,
        help="Reasoning for this job's Runs only. "
        + ("Omit to keep the override" if update else "Omit to inherit Session or Agent Reasoning"),
    )
    if update:
        thinking.add_argument(
            "--clear-thinking-effort",
            action="store_true",
            help="Inherit Session or Agent Reasoning again",
        )
    permissions = parser.add_mutually_exclusive_group()
    permissions.add_argument(
        "--permissions",
        type=permissions_argument,
        metavar="<preset|json-object>",
        help=(
            "Permission Rules for this job's Runs, replacing the Agent's per part: work-dir, "
            "work-dir-read-only, full-access or a JSON rule set. Automation Runs never ask for "
            "approval, so whatever these rules do not allow is refused. Only the user can set "
            "them. "
            + ("Omit to keep the current rules" if update else "Omit to use the Agent's rules")
        ),
    )
    if update:
        permissions.add_argument(
            "--clear-permissions",
            action="store_true",
            help="Use the Agent's Permission Rules again",
        )


def _add_cron_delivery_arguments(parser: argparse.ArgumentParser, *, update: bool) -> None:
    omit = "Omit to keep the current one" if update else "Omit for none"
    parser.add_argument(
        "--deliver",
        choices=CRON_DELIVERY_KINDS,
        help=(
            "Where each Run's final answer goes: app (the Run's Session shows as unread in vBot "
            "and the user gets a notification), chat (a Channel chat named by --channel and "
            f"--chat) or none (the answer stays in the Run's Session). {omit}"
        ),
    )
    _add_cron_chat_arguments(parser)


def _add_cron_chat_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--channel",
        metavar="<channel-id>",
        help="For chat delivery: the Channel, by its id from vbot channel list",
    )
    parser.add_argument(
        "--chat",
        metavar="<chat-id>",
        help="For chat delivery: the chat on that Channel, such as one of its allowed_chat_ids",
    )
    parser.add_argument(
        "--thread",
        metavar="<thread-id>",
        help="For chat delivery: a thread or topic in that chat. Omit to post in the chat itself",
    )


def _add_cron_event_time_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--event-time",
        metavar="<event-time>",
        help=(
            "When a job bound to a calendar event runs at each occurrence: start or end, "
            "optionally + or - minutes (m), hours (h) or days (d) up to 31 days, for example "
            '"start - 30m"; defaults to start'
        ),
    )


def _add_cron_session_argument(parser: argparse._MutuallyExclusiveGroup) -> None:
    parser.add_argument(
        "--same-session",
        action="store_true",
        help="Continue the conversation this Automation starts on its first Run",
    )
    parser.add_argument(
        "--session",
        metavar="<session-id>",
        help="Run in this existing Session; creation defaults to a fresh Session per fire",
    )


def _add_devices_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    devices_parser = subparsers.add_parser(
        "devices",
        help=AREA_HELP["devices"],
        description=(
            f"{AREA_HELP['devices']}. Devices sign in only in the access mode "
            "'With login (internet)'; see vbot application access show."
        ),
    )
    commands = devices_parser.add_subparsers(dest="command", required=True)
    _add_command_parser(commands, "list", DEVICES_HELP["list"], example="devices list")
    pending = _add_command_parser(
        commands, "pending", DEVICES_HELP["pending"], example="devices pending K7QM-4XPA"
    )
    pending.add_argument("code", metavar="<code>", help="The code the new device shows")
    approve = _add_command_parser(
        commands, "approve", DEVICES_HELP["approve"], example="devices approve K7QM-4XPA"
    )
    approve.add_argument("code", metavar="<code>", help="The code the new device shows")
    approve.add_argument(
        "--yes", action="store_true", help="Approve without showing the device and asking"
    )
    deny = _add_command_parser(
        commands, "deny", DEVICES_HELP["deny"], example="devices deny K7QM-4XPA"
    )
    deny.add_argument("code", metavar="<code>", help="The code the device shows")
    rename = _add_command_parser(
        commands, "rename", DEVICES_HELP["rename"], example='devices rename <id> "Work laptop"'
    )
    rename.add_argument("id", metavar="<device-id>", help="Exact id from devices list")
    rename.add_argument("name", metavar="<name>", help="New device name")
    revoke = _add_command_parser(
        commands, "revoke", DEVICES_HELP["revoke"], example="devices revoke <id>"
    )
    revoke.add_argument("id", metavar="<device-id>", help="Exact id from devices list")
    pair = _add_command_parser(
        commands, "pair", DEVICES_HELP["pair"], example="devices pair https://vbot.example.com"
    )
    pair.epilog = (
        "Shows a code that the user approves in the WebUI of a signed-in device (Settings > "
        "Access & devices > Add device) or on the server's computer with vbot devices approve "
        "<code>. In a terminal the command waits until the code is approved, denied or expired; "
        f"otherwise it waits {int(PAIR_WAIT_SECONDS)} seconds and then reports that the code "
        "still waits: run the same command again to keep waiting for that code. Afterwards, "
        "commands reach the server with --url and its address. Exit 0 when signed in, already "
        "signed in, no sign-in needed or still waiting; 1 when denied, expired or refused."
    )
    _add_server_address(pair, "The server's https:// address, as the browser opens it")
    logout = _add_command_parser(
        commands,
        "logout",
        DEVICES_HELP["logout"],
        example="devices logout https://vbot.example.com",
    )
    logout.epilog = (
        "Deletes the local sign-in even without a server reply. If revocation is unconfirmed, "
        "check the Device in the WebUI under Settings > Access & devices."
    )
    _add_server_address(logout, "The server's address, as vbot devices pair got it")


def _add_server_address(parser: argparse.ArgumentParser, help_text: str) -> None:
    """The positional server address of ``devices pair`` and ``devices logout``.

    The address is their whole target: the target options stay accepted (``--url``
    names the same server) but leave the help, so that it shows one way.
    """
    for action in parser._actions:
        if action.dest in {"host", "port", "url", "data_dir"}:
            action.help = argparse.SUPPRESS
    parser.add_argument(
        "address",
        nargs="?",
        type=server_url_argument,
        metavar="<url>",
        help=f"{help_text}. Omit to use VBOT_SERVER_URL",
    )


def _add_statistics_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    statistics_parser = subparsers.add_parser(
        "statistics",
        help=AREA_HELP["statistics"],
        description=AREA_HELP["statistics"],
    )
    statistics_subparsers = statistics_parser.add_subparsers(dest="command", required=True)
    overlap = _add_command_parser(
        statistics_subparsers,
        "run-activity",
        "List Runs that overlap an exact time interval",
        example="statistics run-activity --since 2026-06-01T14:00Z --until 2026-06-01T14:10Z",
    )
    overlap.add_argument(
        "--since", required=True, help="Interval start as an ISO timestamp with offset"
    )
    overlap.add_argument(
        "--until", required=True, help="Exclusive interval end as an ISO timestamp with offset"
    )
    overlap.add_argument(
        "--json",
        action="store_true",
        help="Print the interval and its complete retained Run details as JSON",
    )
    overlap.set_defaults(period=False)
    overlap.add_argument("--limit", type=int, help="Runs per page, 1–200. Omit for 200.")
    overlap.add_argument("--offset", type=int, default=0, help="Number of matching Runs to skip.")
    overlap.add_argument(
        "--all", action="store_true", help="Read every overlapping Run in the interval."
    )
    for action, description in (
        ("show", "Show the start of the shared measurement period"),
        ("start", "Set the shared measurement start to the server's current time"),
        ("clear", "Remove the shared measurement start and keep all usage history"),
    ):
        _add_command_parser(
            statistics_subparsers,
            f"period-{action}",
            description,
            example=f"statistics period {action}",
        )
    for section in STATISTICS_SECTIONS:
        section_parser = _add_command_parser(
            statistics_subparsers,
            section,
            STATISTICS_HELP[section],
            example=f"statistics {section} --since 2026-06-01T00:00:00Z",
        )
        _add_statistics_window_arguments(section_parser)


def _add_statistics_window_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the complete requested report section and its window as JSON",
    )
    parser.add_argument(
        "--period",
        action="store_true",
        help="Use the shared measurement start, or all time if unset. Omit --since and --until.",
    )
    parser.add_argument(
        "--since",
        metavar="<iso-datetime>",
        help=(
            "Count activity at or after this ISO 8601 time with an explicit offset, "
            "rounded down to a full hour"
        ),
    )
    parser.add_argument(
        "--until",
        metavar="<iso-datetime>",
        help=(
            "Count activity before this ISO 8601 time with an explicit offset, "
            "rounded up to a full hour"
        ),
    )


def _add_config_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    config_parser = subparsers.add_parser(
        "config",
        help=AREA_HELP["config"],
        description=AREA_HELP["config"],
    )
    config_subparsers = config_parser.add_subparsers(dest="command")
    config_parser.set_defaults(host=DEFAULT_HOST, port=None, data_dir=None)

    _add_command_parser(
        config_subparsers,
        "effective",
        CONFIG_HELP["effective"],
        example="config effective",
    )

    _add_command_parser(
        config_subparsers,
        "raw",
        CONFIG_HELP["raw"],
        example="config raw",
    )

    list_parser = _add_command_parser(
        config_subparsers,
        "list",
        CONFIG_HELP["list"],
        example="config list web_search",
    )
    list_parser.add_argument(
        "prefix",
        nargs="?",
        help="Public path prefix, for example web_search",
    )

    describe_parser = _add_command_parser(
        config_subparsers,
        "describe",
        CONFIG_HELP["describe"],
        example="config describe web_search.provider",
    )
    describe_parser.add_argument("path", metavar="<path>", help="Public Settings path")

    get_parser = _add_command_parser(
        config_subparsers,
        "get",
        CONFIG_HELP["get"],
        example="config get web_search.provider",
    )
    get_parser.add_argument("path", metavar="<path>", help="Public Settings path")
    get_parser.add_argument(
        "--details",
        action="store_true",
        help="Include configured value, source, default, type, and application lifecycle",
    )

    set_parser = _add_command_parser(
        config_subparsers,
        "set",
        CONFIG_HELP["set"],
        example="config set web_search.provider searxng",
    )
    set_parser.add_argument("path", metavar="<path>", help="Public Settings path")
    value_source = set_parser.add_mutually_exclusive_group(required=True)
    value_source.add_argument(
        "value", nargs="?", metavar="<value>", help="JSON value or plain text"
    )
    value_source.add_argument(
        "--stdin", action="store_true", help="Read an exact JSON value from UTF-8 stdin"
    )

    unset_parser = _add_command_parser(
        config_subparsers,
        "unset",
        CONFIG_HELP["unset"],
        example="config unset defaults.agent.temperature",
    )
    unset_parser.add_argument("path", metavar="<path>", help="Public Settings path")

    patch_parser = _add_command_parser(
        config_subparsers,
        "patch",
        CONFIG_HELP["patch"],
        example=(
            "config patch --set web_search.provider searxng "
            "--set web_search.searxng.base_url https://searxng.example"
        ),
    )
    patch_parser.add_argument(
        "--set",
        dest="set_values",
        action="append",
        nargs=2,
        default=[],
        metavar=("<path>", "<value>"),
        help="Set one path; repeat for multiple atomic changes",
    )
    patch_parser.add_argument(
        "--unset",
        dest="unset_paths",
        action="append",
        default=[],
        metavar="<path>",
        help="Unset one path; repeat for multiple atomic changes",
    )


def _add_debug_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    debug_parser = subparsers.add_parser(
        "debug",
        help=AREA_HELP["debug"],
        description=AREA_HELP["debug"],
    )
    debug_subparsers = debug_parser.add_subparsers(dest="command", required=True)

    _add_command_parser(debug_subparsers, "status", DEBUG_HELP["status"], example="debug status")
    _add_command_parser(debug_subparsers, "traces", DEBUG_HELP["traces"], example="debug traces")
    speech_list = _add_command_parser(
        debug_subparsers,
        "speech-list",
        "List retained speech recordings, newest first",
        example="debug speech list",
    )
    speech_list.add_argument("--all", action="store_true", help="Show every retained recording.")
    speech_list.add_argument(
        "--limit", type=int, default=20, help="Rows per page, 1-100. Omit for 20."
    )
    position = speech_list.add_mutually_exclusive_group()
    position.add_argument(
        "--offset", type=int, default=0, help="Rows to skip in the current list. Omit for 0."
    )
    position.add_argument(
        "--cursor",
        type=partial(decode_cursor, scope="speech recording"),
        help="Continue after the last recording on the previous page.",
    )
    speech_show = _add_command_parser(
        debug_subparsers,
        "speech-show",
        "Read one speech recording's metadata and transcript or error",
        example="debug speech show <recording-id>",
    )
    speech_show.add_argument("recording_id", help="Exact recording id from debug speech list")
    speech_clear = _add_command_parser(
        debug_subparsers,
        "speech-clear",
        "Permanently delete all retained speech recordings and transcripts",
        example="debug speech clear --yes",
    )
    speech_clear.add_argument(
        "--yes", action="store_true", help="Confirm permanent deletion of the recordings"
    )

    trace_parser = _add_command_parser(
        debug_subparsers, "trace", DEBUG_HELP["trace"], example="debug trace <trace-id>"
    )
    trace_parser.add_argument("trace_id", metavar="<trace-id>", help="Trace id to show")

    _add_command_parser(debug_subparsers, "clear", DEBUG_HELP["clear"], example="debug clear")

    probe_parser = _add_command_parser(
        debug_subparsers,
        "probe",
        DEBUG_HELP["probe"],
        example="debug probe openai --connection openai:api-key",
    )
    probe_parser.add_argument("provider", metavar="<provider-id>", help="Provider id to probe")
    probe_parser.add_argument(
        "--connection",
        required=True,
        metavar="<provider:connection-id>",
        help="Compositional connection id used for credentials",
    )


def _add_performance_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    performance_parser = subparsers.add_parser(
        "performance",
        help=AREA_HELP["performance"],
        description=f"{AREA_HELP['performance']}. Alias: vbot perf",
    )
    performance_subparsers = performance_parser.add_subparsers(dest="command", required=True)

    _add_command_parser(
        performance_subparsers,
        "status",
        PERFORMANCE_HELP["status"],
        example="performance status",
    )
    start_parser = _add_command_parser(
        performance_subparsers,
        "record-start",
        PERFORMANCE_HELP["record-start"],
        example="performance record-start --label baseline --max-seconds 120",
    )
    start_parser.add_argument(
        "--label",
        metavar="<text>",
        help=f"Short label stored with the recording (at most {MAX_LABEL_LENGTH} characters)",
    )
    start_parser.add_argument(
        "--max-seconds",
        type=int,
        default=DEFAULT_RECORDING_SECONDS,
        metavar="<seconds>",
        help=(
            "Stop automatically after this many seconds "
            f"(1-{MAX_RECORDING_SECONDS}, default: {DEFAULT_RECORDING_SECONDS})"
        ),
    )
    _add_command_parser(
        performance_subparsers,
        "record-stop",
        PERFORMANCE_HELP["record-stop"],
        example="performance record-stop",
    )
    recordings_parser = _add_command_parser(
        performance_subparsers,
        "recordings",
        PERFORMANCE_HELP["recordings"],
        example="performance recordings --limit 5",
    )
    recordings_parser.add_argument(
        "--limit",
        type=int,
        default=20,
        metavar="<count>",
        help="Maximum recordings to list (1-100, default: 20)",
    )
    _add_command_parser(
        performance_subparsers,
        "memory",
        PERFORMANCE_HELP["memory"],
        example="performance memory",
    )
    allocations_parser = _add_command_parser(
        performance_subparsers,
        "allocations-start",
        PERFORMANCE_HELP["allocations-start"],
        example="performance allocations-start --max-seconds 30",
    )
    allocations_parser.add_argument(
        "--max-seconds",
        type=int,
        default=DEFAULT_ALLOCATION_SECONDS,
        metavar="<seconds>",
        help=(
            "Stop sampling automatically after this many seconds "
            f"(1-{MAX_ALLOCATION_SECONDS}, default: {DEFAULT_ALLOCATION_SECONDS})"
        ),
    )
    _add_command_parser(
        performance_subparsers,
        "allocations-stop",
        PERFORMANCE_HELP["allocations-stop"],
        example="performance allocations-stop",
    )
    heap_parser = _add_command_parser(
        performance_subparsers,
        "heap",
        PERFORMANCE_HELP["heap"],
        example="performance heap --top 30",
    )
    heap_parser.add_argument(
        "--top",
        type=int,
        default=DEFAULT_HEAP_TOP,
        metavar="<count>",
        help=f"Rows per list (1-{MAX_HEAP_TOP}, default: {DEFAULT_HEAP_TOP})",
    )
    history_parser = _add_command_parser(
        performance_subparsers,
        "history",
        PERFORMANCE_HELP["history"],
        example='performance history --at "2026-09-28 16:40"',
    )
    window = history_parser.add_mutually_exclusive_group()
    window.add_argument(
        "--hours",
        type=int,
        default=24,
        metavar="<hours>",
        help=f"How far back to show windows (1-{HISTORY_RETENTION_DAYS * 24}, default: 24)",
    )
    history_parser.add_argument(
        "--metric",
        action="append",
        default=[],
        metavar="<name>",
        help="Show this metric, counter or gauge per window instead (repeatable)",
    )
    window.add_argument(
        "--at",
        metavar="<time>",
        help=(
            "Show the windows containing this ISO 8601 time. Add --metric to select measurements. "
            "Use an offset if it occurs twice locally."
        ),
    )
    report_parser = _add_command_parser(
        performance_subparsers,
        "report",
        PERFORMANCE_HELP["report"],
        example="performance report --hours 48",
    )
    report_parser.add_argument(
        "--hours",
        type=int,
        default=DEFAULT_REPORT_HOURS,
        metavar="<hours>",
        help=(
            f"How far back to report (1-{HISTORY_RETENTION_DAYS * 24}). "
            f"Omit for {DEFAULT_REPORT_HOURS}."
        ),
    )
    report_parser.add_argument(
        "--compare",
        metavar="<build>",
        help=(
            "Compare with all measurements of this vBot build: its version, or at least "
            "7 characters of its revision. Omit to compare with the equally long period before."
        ),
    )
    evidence_parser = _add_command_parser(
        performance_subparsers,
        "evidence",
        PERFORMANCE_HELP["evidence"],
        example="performance evidence",
    )
    evidence_parser.add_argument(
        "evidence_id",
        nargs="?",
        metavar="<id>",
        help="Show this diagnosis in full. Omit to list all of them.",
    )

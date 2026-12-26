"""CLI grammar for Channels and platform setup."""

from __future__ import annotations

import argparse

from cli._parser_common import (
    AREA_HELP,
    CHANNEL_DM_SCOPES,
    CHANNEL_HELP,
    CHANNEL_RESPONSE_MODES,
    _add_command_parser,
)


def _platform_id(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise argparse.ArgumentTypeError("Supply a non-empty platform id.")
    return value


def _add_channel_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    channel_parser = subparsers.add_parser(
        "channel",
        help=AREA_HELP["channel"],
        description=AREA_HELP["channel"],
    )
    channel_subparsers = channel_parser.add_subparsers(dest="command", required=True)

    add_parser = _add_command_parser(
        channel_subparsers,
        "add",
        CHANNEL_HELP["add"],
        example=("channel add tg-main --platform telegram --agent assistant --token-stdin"),
    )
    add_parser.add_argument("id", metavar="<channel-id>", help="Id for the new channel")
    add_parser.add_argument(
        "--platform", required=True, help="Messaging platform id from channel list"
    )
    add_parser.add_argument(
        "--agent", required=True, metavar="<agent-id>", help="Agent that handles channel messages"
    )
    token_group = add_parser.add_mutually_exclusive_group()
    token_group.add_argument(
        "--token-env",
        metavar="<env-var>",
        help="Existing environment variable holding the bot token",
    )
    token_group.add_argument(
        "--token-stdin",
        action="store_true",
        help="Read and manage the bot token from UTF-8 stdin",
    )
    add_parser.add_argument(
        "--dm-scope",
        default="per_conversation",
        choices=CHANNEL_DM_SCOPES,
        help="How direct messages map to Sessions (default: per_conversation)",
    )
    add_parser.add_argument("--app-token-env", help="Slack Socket Mode app-token variable name")
    add_parser.add_argument("--server-url", help="Mattermost server URL")
    add_parser.add_argument(
        "--settings-file", metavar="<path>", help="JSON object with platform settings"
    )
    _add_email_arguments(add_parser)
    add_parser.add_argument(
        "--disabled", action="store_true", help="Save without starting the connection"
    )
    add_parser.add_argument(
        "--allow",
        type=str,
        nargs="*",
        default=[],
        metavar="<chat-id>",
        help="Allowed chat ids; empty denies all inbound chats",
    )
    _add_channel_policy_arguments(add_parser, include_defaults=True)

    _add_command_parser(channel_subparsers, "list", CHANNEL_HELP["list"], example="channel list")

    settings_parser = _add_command_parser(
        channel_subparsers,
        "settings",
        CHANNEL_HELP["settings"],
        example="channel settings team theme label",
    )
    settings_parser.add_argument("id", metavar="<channel-id>", help="Channel id to inspect")
    settings_parser.add_argument(
        "fields", nargs="+", metavar="<field>", help="Top-level platform field from channel list"
    )

    remove_parser = _add_command_parser(
        channel_subparsers, "remove", CHANNEL_HELP["remove"], example="channel remove tg-main"
    )
    remove_parser.add_argument("id", metavar="<channel-id>", help="Channel id to remove")

    update_parser = _add_command_parser(
        channel_subparsers,
        "update",
        CHANNEL_HELP["update"],
        example="channel update tg-main --agent coder",
    )
    update_parser.add_argument("id", metavar="<channel-id>", help="Channel id to update")
    update_parser.add_argument(
        "--platform", help="Replace the messaging platform with an id from channel list"
    )
    update_parser.add_argument(
        "--agent", metavar="<agent-id>", help="Replace the Agent that handles channel messages"
    )
    update_parser.add_argument(
        "--token-env",
        metavar="<env-var>",
        help="Replace the environment variable holding the bot token",
    )
    update_parser.add_argument(
        "--app-token-env",
        metavar="<env-var>",
        help="Replace the Slack Socket Mode app-token variable name",
    )
    update_parser.add_argument(
        "--server-url", metavar="<url>", help="Replace the Mattermost server URL"
    )
    update_parser.add_argument(
        "--settings-file",
        metavar="<path>",
        help="Replace all platform settings from a JSON object file",
    )
    _add_email_arguments(update_parser)
    update_parser.add_argument(
        "--dm-scope",
        choices=CHANNEL_DM_SCOPES,
        help="Replace how direct messages map to Sessions",
    )
    update_parser.add_argument(
        "--allow",
        type=str,
        nargs="*",
        metavar="<chat-id>",
        help="Replace the full allowed chat-id list",
    )
    update_parser.add_argument(
        "--enabled", choices=("true", "false"), help="Turn the channel listener on or off"
    )
    _add_channel_policy_arguments(update_parser, include_defaults=False)

    set_token_parser = _add_command_parser(
        channel_subparsers,
        "set-token",
        CHANNEL_HELP["set-token"],
        example="channel token set tg-main --stdin",
    )
    set_token_parser.add_argument("id", metavar="<channel-id>", help="Channel id to update")
    set_token_parser.add_argument(
        "--slot",
        choices=("bot", "app"),
        default="bot",
        help="Credential to rotate; app is Slack's Socket Mode token",
    )
    set_token_parser.add_argument(
        "--stdin",
        action="store_true",
        required=True,
        help="Read the new bot token from UTF-8 stdin",
    )

    for command in ("enable", "disable", "status"):
        command_parser = _add_command_parser(
            channel_subparsers,
            command,
            CHANNEL_HELP[command],
            example=f"channel {command} tg-main",
        )
        command_parser.add_argument("id", metavar="<channel-id>", help=f"Channel id to {command}")

    _add_telegram_parsers(channel_subparsers)

    for action in ("setup", "status", "pair"):
        whatsapp = _add_command_parser(
            channel_subparsers,
            f"whatsapp-{action}",
            f"WhatsApp {action}; scan pairing QR codes in Settings > Channels",
            example=f"channel whatsapp-{action} wa-main",
        )
        whatsapp.add_argument(
            "id", metavar="<channel-id>", help="WhatsApp Channel id from channel list"
        )
        if action == "pair":
            whatsapp.add_argument(
                "--reset",
                action="store_true",
                help="Replace the linked device credentials and show a new QR code",
            )

    account = _add_command_parser(
        channel_subparsers,
        "whatsapp-account",
        "Choose the conversation and pending replies for a newly linked WhatsApp account",
        example="channel whatsapp-account wa-main separate --confirmation <confirmation>",
    )
    account.add_argument("id", metavar="<channel-id>", help="WhatsApp Channel id")
    account.add_argument(
        "choice",
        choices=("separate", "transfer"),
        help="separate starts a fresh conversation; transfer sends the previous conversation's "
        "pending replies to the linked account and continues its Session",
    )
    account.add_argument(
        "--confirmation",
        required=True,
        help="Confirmation value for this pending choice from channel whatsapp status",
    )

    identity_parser = _add_command_parser(
        channel_subparsers,
        "identity",
        CHANNEL_HELP["identity"],
        example="channel identity tg-main --user 12345",
    )
    identity_parser.add_argument("id", metavar="<channel-id>", help="Channel config id")
    identity_parser.add_argument(
        "--user",
        type=_platform_id,
        metavar="<user-id>",
        help="Set this previously seen platform user as the Channel account's own identity",
    )

    access_parser = _add_command_parser(
        channel_subparsers,
        "access",
        CHANNEL_HELP["access"],
        example="channel access tg-main --group -100123",
    )
    access_parser.add_argument("id", metavar="<channel-id>", help="Channel config id")
    access_parser.add_argument(
        "--group",
        type=_platform_id,
        dest="access_scope_id",
        metavar="<group-id>",
        help="Show the participants and roles for this group id. Omit to list known group ids.",
    )

    member_tools = _add_command_parser(
        channel_subparsers,
        "set-member-tools",
        "Set which of the Agent's Tools group members can use",
        example="channel member-tools set tg-main selected --tool web_search",
    )
    member_tools.add_argument("id", metavar="<channel-id>", help="Channel id from channel list")
    member_tools.add_argument(
        "mode",
        choices=("all", "none", "selected", "inherit"),
        help="Use selected with --tool. Inherit restores the enclosing default.",
    )
    member_tools.add_argument(
        "--tool",
        dest="tools",
        action="append",
        help="Allowed Tool name in selected mode. Repeat for more names.",
    )
    member_tools.add_argument(
        "--group",
        type=_platform_id,
        dest="access_scope_id",
        metavar="<group-id>",
        help="Group id from channel access. Omit to change the Channel default.",
    )

    for command in ("grant-admin", "revoke-admin"):
        admin_parser = _add_command_parser(
            channel_subparsers,
            command,
            CHANNEL_HELP[command],
            example=f"channel {command} tg-main --group -100123 --user 12345",
        )
        admin_parser.add_argument("id", metavar="<channel-id>", help="Channel config id")
        admin_parser.add_argument(
            "--group",
            type=_platform_id,
            required=True,
            dest="access_scope_id",
            metavar="<group-id>",
            help="Group access-scope id",
        )
        admin_parser.add_argument(
            "--user",
            type=_platform_id,
            required=True,
            dest="user_id",
            metavar="<user-id>",
            help="Stable platform user id",
        )


def _add_telegram_parsers(parsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    def command(action: str, description: str, example: str = "") -> argparse.ArgumentParser:
        return _add_command_parser(
            parsers,
            f"telegram-{action}",
            description,
            example=f"channel telegram {action} {example}".rstrip(),
        )

    def channel_id(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("id", metavar="<channel-id>", help="Telegram Channel from channel list")

    def setup_id(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "setup_id", metavar="<setup-id>", help="Id from setup, invite or rotate"
        )

    def agent(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--agent",
            metavar="<agent-id>",
            help="Replying Identity Agent for a new bot. Omit to keep the setup selection.",
        )

    agent(command("setup", "Start connecting a bot. In a Run, show the setup in this Session"))
    invite = command("invite", "Start an invitation for one more chat", "tg-main --group")
    channel_id(invite)
    invite.add_argument(
        "--group",
        action="store_true",
        help="Let the user choose a group. Omit for a private chat.",
    )
    channel_id(command("rotate", "Start replacing the token of the same bot", "tg-main"))
    channel_id(command("chats", "List allowed people and groups with their chat ids", "tg-main"))
    revoke = command(
        "revoke", "Remove access for one chat and its additional Agents", "tg-main 12345"
    )
    channel_id(revoke)
    revoke.add_argument("chat_id", metavar="<chat-id>", help="Exact id from channel telegram chats")
    for action, description in (
        ("status", "Show progress and the user's next step"),
        ("cancel", "Cancel a pending setup or invitation"),
        ("reset", "Restart a setup and discard its current link (operator only)"),
        ("token", "Enter a bot token at a hidden prompt or via UTF-8 stdin (operator only)"),
    ):
        setup_id(command(action, description, "<setup-id>"))

    create = command(
        "create",
        "Prepare a link to create a bot through an existing bot (operator only)",
        "<setup-id> tg-main --name Finance --username finance_bot",
    )
    setup_id(create)
    create.add_argument("manager_id", metavar="<manager-channel-id>", help="From setup or status")
    create.add_argument("--name", default="vBot", help="Suggested display name (default: vBot)")
    create.add_argument(
        "--username",
        help="5-32 letters, digits or underscores ending in bot. "
        "Omit to suggest a random username.",
    )
    create.add_argument(
        "--enable-management",
        action="store_true",
        help="Allow the manager to retrieve and replace tokens for bots it creates. "
        "This permission stays enabled if you cancel setup.",
    )

    for action, description in (
        ("confirm", "Approve the displayed bot and access change (operator only)"),
        ("relink", "Check the account again without reentering the token (operator only)"),
    ):
        review = command(action, description, "<setup-id> --confirmation=<confirmation>")
        setup_id(review)
        review.add_argument(
            "--confirmation",
            required=True,
            help="Value from status for the choice you reviewed",
        )
        if action == "confirm":
            agent(review)


def _add_email_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group(
        "email account",
        "For --platform email. The account password is the Channel token.",
    )
    group.add_argument("--email-address", metavar="<address>", help="The account's address")
    group.add_argument("--email-username", metavar="<user>", help="Login name if not the address")
    group.add_argument("--imap-host", metavar="<host>", help="IMAP server host name")
    group.add_argument("--imap-port", type=int, metavar="<port>", help="Default 993")
    group.add_argument("--smtp-host", metavar="<host>", help="SMTP server host name")
    group.add_argument("--smtp-port", type=int, metavar="<port>", help="Default 465")
    group.add_argument(
        "--smtp-security",
        choices=("ssl", "starttls"),
        help="Default ssl on port 465, otherwise starttls",
    )
    group.add_argument(
        "--email-folder",
        dest="email_folders",
        nargs="+",
        metavar="<folder>",
        help="Folders to watch; default INBOX",
    )
    group.add_argument(
        "--trusted-authserv-id",
        dest="trusted_authserv_ids",
        nargs="*",
        metavar="<authserv-id>",
        help="Trusted receiving-server Authentication-Results names; no values clears the list. "
        "An empty list authenticates no sender",
    )
    group.add_argument(
        "--require-sender-authentication",
        choices=("true", "false"),
        help="Answer only mails whose sender domain the server verified; default true",
    )
    access = group.add_mutually_exclusive_group()
    access.add_argument(
        "--mailbox-access",
        action="store_true",
        default=None,
        help="Give the owning Agent full mailbox access while the email Channel is enabled. "
        "Omit for no access on add. Changing the Agent or account clears the grant "
        "unless you pass this flag.",
    )
    access.add_argument(
        "--no-mailbox-access",
        dest="mailbox_access",
        action="store_false",
        help="Turn off full mailbox access for the owning Agent. "
        "Omit both access flags to keep the grant on other updates.",
    )


def _add_channel_policy_arguments(
    parser: argparse.ArgumentParser, *, include_defaults: bool
) -> None:
    parser.add_argument(
        "--response-mode",
        choices=CHANNEL_RESPONSE_MODES,
        default="mention" if include_defaults else None,
        help="When group messages trigger a response",
    )
    parser.add_argument(
        "--mention-pattern",
        dest="mention_patterns",
        nargs="*",
        default=[] if include_defaults else None,
        metavar="<pattern>",
        help="Replace explicit mention patterns",
    )
    parser.add_argument(
        "--observe-unaddressed",
        choices=("true", "false"),
        default="false" if include_defaults else None,
        help="Let the agent observe group messages it does not answer",
    )

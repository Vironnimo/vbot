"""CLI grammar for Channels, Providers, Models, and task-model bindings."""

from __future__ import annotations

import argparse

from cli._parser_common import (
    AREA_HELP,
    CHANNEL_DM_SCOPES,
    CHANNEL_HELP,
    CHANNEL_RESPONSE_MODES,
    MODEL_HELP,
    MODEL_TASK_TYPES,
    PROVIDER_HELP,
    TASK_MODEL_HELP,
    TASK_TYPES,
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


def _add_provider_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    provider_parser = subparsers.add_parser(
        "provider",
        help=AREA_HELP["provider"],
        description="Inspect and configure vBot provider connections",
    )
    provider_subparsers = provider_parser.add_subparsers(dest="command", required=True)

    list_parser = _add_command_parser(
        provider_subparsers, "list", PROVIDER_HELP["list"], example="provider list"
    )
    list_parser.add_argument(
        "--details", action="store_true", help="Include all Connection and Account state fields"
    )
    routes = _add_command_parser(
        provider_subparsers,
        "routes",
        "List OpenRouter backend slugs and names for routing settings",
        example="provider routes openrouter",
    )
    routes.add_argument(
        "provider", choices=("openrouter",), help="Provider that offers a backend routing catalog"
    )
    routes.add_argument(
        "--model", help="Exact OpenRouter Model id. Omit to list routing providers for all Models."
    )

    _add_command_parser(
        provider_subparsers,
        "custom-list",
        PROVIDER_HELP["custom-list"],
        example="provider custom list",
    )
    custom_save_parser = _add_command_parser(
        provider_subparsers,
        "custom-save",
        PROVIDER_HELP["custom-save"],
        example=(
            'provider custom save local-ai --name "Local AI" '
            "--base-url http://127.0.0.1:8080/v1 --auth none --model chat-model"
        ),
    )
    custom_show = _add_command_parser(
        provider_subparsers,
        "custom-show",
        "Show a complete secret-free Custom Provider definition and its current status",
        example="provider custom show local-ai",
    )
    custom_show.add_argument(
        "provider", metavar="<provider-id>", help="Exact id from provider custom list"
    )
    custom_save_parser.add_argument(
        "provider",
        metavar="<provider-id>",
        help="Lowercase, hyphen-separated Custom Provider id",
    )
    custom_save_parser.add_argument("--name", required=True, help="Display name")
    custom_save_parser.add_argument(
        "--revision",
        metavar="<revision>",
        help="Require the revision from provider custom show to still match.",
    )
    custom_save_parser.add_argument(
        "--adapter",
        default="openai_compatible",
        choices=("openai_compatible",),
        help="Provider wire adapter",
    )
    custom_save_parser.add_argument(
        "--base-url",
        required=True,
        help="OpenAI-compatible API base URL",
    )
    custom_save_parser.add_argument(
        "--auth",
        choices=("api_key", "none"),
        default="api_key",
        help="Connection authentication type",
    )
    key_source = custom_save_parser.add_mutually_exclusive_group()
    key_source.add_argument("--api-key", help="API key; prefer --api-key-stdin")
    key_source.add_argument(
        "--api-key-stdin", action="store_true", help="Read the optional API key from UTF-8 stdin"
    )
    custom_save_parser.add_argument(
        "--models-endpoint",
        help="Discovery path such as /models",
    )
    model_source = custom_save_parser.add_mutually_exclusive_group()
    model_source.add_argument(
        "--model",
        action="append",
        default=[],
        metavar="<model-id>",
        help="Repeat for multiple ids. Omitting both Model options clears the manual Model list.",
    )
    model_source.add_argument(
        "--models-file",
        metavar="<path>",
        help="Replace all manual Models with a JSON object of Model ids and definitions.",
    )
    custom_save_parser.add_argument(
        "--defaults-file",
        metavar="<path>",
        help="Replace request defaults with a JSON object. Use {} to clear or omit to keep them.",
    )
    wire_source = custom_save_parser.add_mutually_exclusive_group()
    wire_source.add_argument(
        "--wire-file",
        metavar="<path>",
        help=(
            "JSON file with the wire block that replaces the stored one. "
            "Use UTF-8 (with or without BOM) or UTF-16 with BOM."
        ),
    )
    wire_source.add_argument(
        "--clear-wire",
        action="store_true",
        help="Remove the stored wire block",
    )
    custom_delete_parser = _add_command_parser(
        provider_subparsers,
        "custom-delete",
        PROVIDER_HELP["custom-delete"],
        example="provider custom delete local-ai",
    )
    custom_delete_parser.add_argument(
        "provider",
        metavar="<provider-id>",
        help="Custom Provider id to delete",
    )

    status_parser = _add_command_parser(
        provider_subparsers, "status", PROVIDER_HELP["status"], example="provider status openai"
    )
    status_parser.add_argument(
        "provider",
        metavar="<provider-id>",
        help="Provider id to inspect, or one Connection id such as openai:api-key",
    )
    status_parser.add_argument(
        "--connection",
        metavar="<provider:connection-id>",
        help="Narrow to one compositional connection id, for example openai:api-key",
    )

    usage_parser = _add_command_parser(
        provider_subparsers,
        "usage",
        PROVIDER_HELP["usage"],
        example="provider usage --connection openai:subscription",
    )
    usage_parser.add_argument(
        "--connection",
        action="append",
        metavar="<provider:connection-id>",
        help="Probe only this connection; repeat to select multiple connections",
    )

    usage_history_parser = _add_command_parser(
        provider_subparsers,
        "usage-history",
        PROVIDER_HELP["usage-history"],
        example="provider history list --since 2026-08-01T00:00:00Z",
    )
    usage_history_parser.add_argument("--since", help="ISO 8601 lower bound (inclusive)")
    usage_history_parser.add_argument("--until", help="ISO 8601 upper bound (inclusive)")

    usage_history_clear_parser = _add_command_parser(
        provider_subparsers,
        "usage-history-clear",
        PROVIDER_HELP["usage-history-clear"],
        example="provider history clear --yes",
    )
    usage_history_clear_parser.add_argument("--yes", action="store_true", help="Confirm deletion")

    set_key_parser = _add_command_parser(
        provider_subparsers,
        "set-key",
        PROVIDER_HELP["set-key"],
        example="provider key set openai --stdin --refresh-models",
    )
    set_key_parser.description = (
        "Write an API key to the target data directory's Secret Store through the server "
        "RPC contract. "
        "Example: vbot provider key set openai --stdin --refresh-models"
    )
    set_key_parser.add_argument(
        "provider",
        metavar="<provider-id>",
        help="Provider id to configure, or one Connection id such as openai:api-key",
    )
    key_source = set_key_parser.add_mutually_exclusive_group(required=True)
    key_source.add_argument(
        "value",
        nargs="?",
        metavar="<api-key>",
        help="API key; prefer --stdin to keep it out of shell arguments",
    )
    key_source.add_argument(
        "--stdin", action="store_true", help="Read the API key from UTF-8 stdin"
    )
    set_key_parser.add_argument(
        "--connection",
        metavar="<provider:connection-id>",
        help="Required when the provider has multiple API-key connections",
    )
    set_key_parser.add_argument(
        "--account",
        metavar="<account-id>",
        help="Named credential slot on the connection (default: default)",
    )
    set_key_parser.add_argument(
        "--refresh-models",
        action="store_true",
        help="Refresh this provider's model catalog after setting the key",
    )

    unset_key_parser = _add_command_parser(
        provider_subparsers,
        "unset-key",
        PROVIDER_HELP["unset-key"],
        example="provider key unset openai",
    )
    unset_key_parser.description = (
        "Remove an API key from the target data directory's Secret Store through the "
        "server RPC contract. "
        "Process-environment credentials are not touched. Example: vbot provider key unset openai"
    )
    unset_key_parser.add_argument(
        "provider",
        metavar="<provider-id>",
        help="Provider id to clear, or one Connection id such as openai:api-key",
    )
    unset_key_parser.add_argument(
        "--connection",
        metavar="<provider:connection-id>",
        help="Required when the provider has multiple API-key connections",
    )
    unset_key_parser.add_argument(
        "--account",
        metavar="<account-id>",
        help="Named credential slot on the connection (default: default)",
    )

    for command in ("enable", "disable"):
        toggle_parser = _add_command_parser(
            provider_subparsers,
            command,
            PROVIDER_HELP[command],
            example=f"provider {command} ollama",
        )
        toggle_parser.description = (
            f"{PROVIDER_HELP[command]} "
            "Keyless local connections (e.g. Ollama) are disabled until enabled here; "
            "a disabled connection is never probed and offers no models. "
            f"Example: vbot provider {command} ollama"
        )
        toggle_parser.add_argument(
            "provider",
            metavar="<provider-id>",
            help="Provider id to toggle, or one Connection id as provider list shows it",
        )
        toggle_parser.add_argument(
            "--connection",
            metavar="<provider:connection-id>",
            help="Required when the provider has multiple connections, e.g. ollama:local",
        )

    for command in ("connect", "disconnect", "connect-status"):
        command_parser = _add_command_parser(
            provider_subparsers,
            command,
            PROVIDER_HELP[command],
            example=f"provider {command} openai",
        )
        command_parser.add_argument(
            "provider",
            metavar="<provider-id>",
            help="Provider id of the login connection, or that Connection's id",
        )
        command_parser.add_argument(
            "--connection",
            metavar="<provider:connection-id>",
            help=(
                "Choose a login Connection when more than one exists. "
                "Omit to select the Provider's only login Connection."
            ),
        )
        command_parser.add_argument(
            "--account",
            metavar="<account-id>",
            help=(
                "Named credential slot. Omit for default; external program logins use default only."
            ),
        )


def _add_model_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    model_parser = subparsers.add_parser(
        "model",
        help=AREA_HELP["model"],
        description=AREA_HELP["model"],
    )
    model_subparsers = model_parser.add_subparsers(dest="command", required=True)
    list_parser = _add_command_parser(
        model_subparsers,
        "list",
        MODEL_HELP["list"],
        example="model list --task chat --query claude",
    )
    list_parser.add_argument(
        "--query",
        action="append",
        metavar="<text>",
        help=(
            "Text to find in the Model id, name or family, ignoring case; every word must "
            "occur, and a repeated --query adds words. Omit to list Models of any name."
        ),
    )
    # Other CLIs name the same filter --search.
    list_parser.add_argument("--search", dest="query", action="append", help=argparse.SUPPRESS)
    list_parser.add_argument("--provider", dest="provider_id", help="Filter by Provider id")
    list_parser.add_argument(
        "--capability",
        action="append",
        help="Require a capability; repeat for multiple requirements",
    )
    list_parser.add_argument(
        "--task",
        action="append",
        choices=MODEL_TASK_TYPES,
        help="Require a task type; repeat for multiple requirements",
    )
    list_parser.add_argument(
        "--input-modality",
        action="append",
        help="Require an input modality; repeat for multiple requirements",
    )
    list_parser.add_argument(
        "--output-modality",
        action="append",
        help="Require an output modality; repeat for multiple requirements",
    )
    list_parser.add_argument(
        "--min-context-window",
        type=int,
        metavar="<tokens>",
        help="Require at least this many context tokens",
    )
    list_parser.add_argument(
        "--sort",
        choices=("usage", "name"),
        default="usage",
        help=(
            "usage lists the Models with Chat requests in the last 30 days first, most "
            "requests first and each with the Connection the requests used, then unused "
            "Models of the same Providers, then the rest; name orders by Provider and "
            "Model id. Omit for usage."
        ),
    )
    show_parser = _add_command_parser(
        model_subparsers,
        "show",
        MODEL_HELP["show"],
        example="model show openrouter/microsoft/mai-voice-2",
    )
    show_parser.add_argument(
        "model",
        metavar="<provider>/<model-id>",
        help="Exact Model id from model list",
    )
    for verb, purpose in (
        (
            "list",
            "List favorite Models in saved order, including Models outside the current catalog",
        ),
        ("add", "Mark a Model as a favorite across all its Connections"),
        ("remove", "Remove a Model from favorites across all its Connections"),
    ):
        example = f"model favorite {verb}" + (" openai/gpt-5.2" if verb != "list" else "")
        favorite = _add_command_parser(
            model_subparsers, f"favorite-{verb}", purpose, example=example
        )
        if verb != "list":
            favorite.add_argument(
                "model",
                metavar="<model-id>",
                help="Model id from model list or model favorite list",
            )
    refresh_parser = _add_command_parser(
        model_subparsers, "refresh", MODEL_HELP["refresh"], example="model refresh openrouter"
    )
    refresh_parser.add_argument(
        "provider",
        nargs="?",
        metavar="<provider-id>",
        help="Refresh only this provider; omitted means all refreshable providers",
    )
    forget_parser = _add_command_parser(
        model_subparsers,
        "forget-wire-facts",
        MODEL_HELP["forget-wire-facts"],
        example="model forget-wire-facts openrouter/qwen/qwen3.8-max --connection api-key",
    )
    forget_parser.add_argument(
        "model",
        metavar="<provider>[/<model-id>]",
        help="A Provider id (all its Models) or one exact Model",
    )
    forget_parser.add_argument(
        "--connection",
        metavar="<connection-id>",
        help="Only the facts learned on this Connection",
    )


def _add_task_model_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    task_model_parser = subparsers.add_parser(
        "task-model",
        help=AREA_HELP["task-model"],
        description=AREA_HELP["task-model"],
    )
    task_model_subparsers = task_model_parser.add_subparsers(dest="command", required=True)

    for verb, purpose in (
        ("status", "Inspect the installation state of one local engine"),
        (
            "install",
            "Start or join the download and installation of one local engine on the server",
        ),
        ("cancel", "Stop installing one local engine and keep downloaded files"),
        ("memory", "List local Models on the server and show which are loaded or busy"),
        ("unload", "Release an idle local Model from memory and keep it installed"),
    ):
        example = f"task-model local {verb}" + (" local/parakeet" if verb != "memory" else "")
        local = _add_command_parser(
            task_model_subparsers, f"local-{verb}", purpose, example=example
        )
        if verb != "memory":
            local.add_argument(
                "target",
                metavar="<local-target-id>",
                help="Exact local/ target id from task-model local memory",
            )

    _add_command_parser(
        task_model_subparsers, "list", TASK_MODEL_HELP["list"], example="task-model list"
    )

    targets_parser = _add_command_parser(
        task_model_subparsers,
        "targets",
        TASK_MODEL_HELP["targets"],
        example="task-model target list speech_to_text",
    )
    targets_parser.add_argument(
        "task_type",
        metavar="<task-type>",
        choices=TASK_TYPES,
        help="Task type from task-model list",
    )

    status_parser = _add_command_parser(
        task_model_subparsers,
        "status",
        TASK_MODEL_HELP["status"],
        example="task-model status text_to_speech",
    )
    status_parser.add_argument(
        "task_type",
        metavar="<task-type>",
        choices=TASK_TYPES,
        help="Task type from task-model list",
    )

    options_parser = _add_command_parser(
        task_model_subparsers,
        "options",
        TASK_MODEL_HELP["options"],
        example="task-model option list text_to_speech openai/gpt-4o-mini-tts::api-key",
    )
    options_parser.add_argument(
        "task_type",
        metavar="<task-type>",
        choices=TASK_TYPES,
        help="Task type from task-model list",
    )
    options_parser.add_argument(
        "target",
        nargs="?",
        metavar="<target-id>",
        help="Target id; omitted uses the currently configured binding",
    )

    set_parser = _add_command_parser(
        task_model_subparsers,
        "set",
        TASK_MODEL_HELP["set"],
        example="task-model set text_embedding openai/text-embedding-3-small::api-key",
    )
    set_parser.add_argument(
        "task_type",
        metavar="<task-type>",
        choices=TASK_TYPES,
        help="Task type from task-model list",
    )
    set_parser.add_argument(
        "target",
        metavar="<target-id>",
        help="Target id as <provider>/<model>::<connection> or local/<id>",
    )
    option_group = set_parser.add_mutually_exclusive_group()
    option_group.add_argument(
        "--options",
        dest="options_json",
        metavar="<json>",
        help='Task options as a JSON object, for example \'{"voice": "alloy"}\'',
    )
    option_group.add_argument(
        "--option",
        dest="option_pairs",
        nargs=2,
        action="append",
        default=[],
        metavar=("<name>", "<value>"),
        help="Set one option, read as the type its field declares; repeat for multiple options",
    )
    option_group.add_argument(
        "--options-stdin",
        action="store_true",
        help="Read the complete UTF-8 JSON option object from stdin",
    )

    set_option_parser = _add_command_parser(
        task_model_subparsers,
        "set-option",
        TASK_MODEL_HELP["set-option"],
        example=("task-model option set text_to_speech voice en-us-harper:mai-voice-2"),
    )
    set_option_parser.add_argument(
        "task_type",
        metavar="<task-type>",
        choices=TASK_TYPES,
        help="Task type from task-model list",
    )
    set_option_parser.add_argument(
        "name", metavar="<name>", help="Option name from task-model option list"
    )
    set_option_parser.add_argument(
        "value", nargs="?", metavar="<value>", help="Option value; with --stdin, read it from stdin"
    )
    set_option_parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read the UTF-8 option value from stdin (useful for JSON objects)",
    )

    unset_option_parser = _add_command_parser(
        task_model_subparsers,
        "unset-option",
        TASK_MODEL_HELP["unset-option"],
        example="task-model option unset text_to_speech speed",
    )
    unset_option_parser.add_argument(
        "task_type",
        metavar="<task-type>",
        choices=TASK_TYPES,
        help="Task type from task-model list",
    )
    unset_option_parser.add_argument(
        "name", metavar="<name>", help="Option name from task-model option list"
    )

    clear_parser = _add_command_parser(
        task_model_subparsers,
        "clear",
        TASK_MODEL_HELP["clear"],
        example="task-model clear image_generation",
    )
    clear_parser.add_argument(
        "task_type",
        metavar="<task-type>",
        choices=TASK_TYPES,
        help="Task type from task-model list",
    )

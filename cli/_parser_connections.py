"""CLI grammar for Providers, Models, and task-model bindings."""

from __future__ import annotations

import argparse

from cli._parser_common import (
    AREA_HELP,
    MODEL_HELP,
    MODEL_TASK_TYPES,
    PROVIDER_HELP,
    TASK_MODEL_HELP,
    TASK_TYPES,
    _add_command_parser,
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


def _add_task_type(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "task_type",
        metavar="<task-type>",
        choices=TASK_TYPES,
        help="One of %(choices)s",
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
    _add_task_type(targets_parser)

    status_parser = _add_command_parser(
        task_model_subparsers,
        "status",
        TASK_MODEL_HELP["status"],
        example="task-model status text_to_speech",
    )
    _add_task_type(status_parser)

    options_parser = _add_command_parser(
        task_model_subparsers,
        "options",
        TASK_MODEL_HELP["options"],
        example="task-model option list text_to_speech openai/gpt-4o-mini-tts::api-key",
    )
    _add_task_type(options_parser)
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
    _add_task_type(set_parser)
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
    _add_task_type(set_option_parser)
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
    _add_task_type(unset_option_parser)
    unset_option_parser.add_argument(
        "name", metavar="<name>", help="Option name from task-model option list"
    )

    clear_parser = _add_command_parser(
        task_model_subparsers,
        "clear",
        TASK_MODEL_HELP["clear"],
        example="task-model clear image_generation",
    )
    _add_task_type(clear_parser)

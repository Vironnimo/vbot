"""CLI argument translation for Channels, Providers, Models, and Extensions."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from typing import Any

from cli._input import (
    _read_stdin_utf8,
    _read_text_file,
)
from cli.channel_management import channel_set_app_token, channel_set_member_tools, channel_whatsapp
from cli.extensions_management import extensions_operation
from cli.model_management import model_favorites, model_forget_wire_facts
from cli.provider_management import (
    provider_connect,
    provider_connect_status,
    provider_custom_delete,
    provider_custom_list,
    provider_custom_save,
    provider_custom_show,
    provider_disconnect,
    provider_routes,
    provider_set_enabled,
    provider_unset_key,
    provider_usage_history,
    provider_usage_history_clear,
)
from cli.server_management import CommandResult, ServerInstance
from cli.task_model_management import (
    task_model_clear,
    task_model_list,
    task_model_local_memory,
    task_model_local_setup,
    task_model_options,
    task_model_set,
    task_model_set_option,
    task_model_status,
    task_model_targets,
    task_model_unset_option,
)


def dispatch_channel_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    add_channel: Callable[..., CommandResult],
    list_channels: Callable[[ServerInstance], CommandResult],
    remove_channel: Callable[[ServerInstance, str], CommandResult],
    update_channel: Callable[[ServerInstance, str, dict[str, Any]], CommandResult],
    enable_channel: Callable[[ServerInstance, str, bool, str | None], CommandResult],
    disable_channel: Callable[[ServerInstance, str], CommandResult],
    channel_status_fn: Callable[[ServerInstance, str], CommandResult],
    set_channel_token: Callable[[ServerInstance, str, str], CommandResult],
    channel_identity_fn: Callable[[ServerInstance, str, str | None], CommandResult],
    channel_access_fn: Callable[[ServerInstance, str, str | None], CommandResult],
    grant_channel_admin_fn: Callable[[ServerInstance, str, str, str], CommandResult],
    revoke_channel_admin_fn: Callable[[ServerInstance, str, str, str], CommandResult],
) -> CommandResult:
    """Dispatch one parsed channel command against the server RPC client."""

    if args.command.startswith("telegram-"):
        from cli.telegram_management import dispatch_telegram

        return dispatch_telegram(args, instance)

    settings: dict[str, Any] | None = None
    if args.command in {"add", "update"} and args.settings_file is not None:
        try:
            settings = json.loads(_read_text_file(args.settings_file))
            if not isinstance(settings, dict):
                raise ValueError("expected a JSON object")
        except (OSError, UnicodeError, ValueError) as exc:
            return CommandResult(
                ok=False,
                message=f"cannot read --settings-file: {exc}",
                instance=instance,
                refused=True,
            )

    if args.command == "add":
        token: str | None = None
        if args.token_stdin:
            try:
                token = _read_stdin_utf8()
            except (OSError, UnicodeError) as exc:
                return CommandResult(
                    ok=False,
                    message=f"cannot read --token-stdin value as UTF-8: {exc}",
                    instance=instance,
                    refused=True,
                )
        connection_options: dict[str, Any] = {}
        if settings is not None:
            connection_options["settings"] = settings
        if args.disabled:
            connection_options["disabled"] = True
        if args.app_token_env:
            connection_options["app_token_env"] = args.app_token_env
        if args.server_url:
            connection_options["server_url"] = args.server_url
        email = _email_from_args(args)
        if email:
            connection_options["email"] = email
        return add_channel(
            instance,
            args.id,
            args.platform,
            args.agent,
            args.token_env,
            args.dm_scope,
            args.allow,
            args.response_mode,
            args.mention_patterns,
            args.observe_unaddressed == "true",
            token,
            **connection_options,
        )
    if args.command.startswith("whatsapp-"):
        return channel_whatsapp(
            instance,
            args.id,
            args.command.removeprefix("whatsapp-"),
            reset=getattr(args, "reset", False),
            choice=getattr(args, "choice", None),
            confirmation=getattr(args, "confirmation", None),
        )
    if args.command == "list":
        return list_channels(instance)
    if args.command == "remove":
        return remove_channel(instance, args.id)
    if args.command == "update":
        changes = _channel_changes_from_args(args)
        if basis := getattr(args, "_access_review_basis", None):
            changes["access_review_basis"] = basis
        if settings is not None:
            changes["settings"] = settings
        if getattr(args, "_require_no_mailbox_access", False):
            changes["require_no_mailbox_access"] = True
        return update_channel(instance, args.id, changes)
    if args.command == "enable":
        return enable_channel(
            instance,
            args.id,
            getattr(args, "_require_no_mailbox_access", False),
            getattr(args, "_access_review_basis", None),
        )
    if args.command == "disable":
        return disable_channel(instance, args.id)
    if args.command == "status":
        return channel_status_fn(instance, args.id)
    if args.command == "set-token":
        try:
            token = _read_stdin_utf8()
        except (OSError, UnicodeError) as exc:
            return CommandResult(
                ok=False,
                message=f"cannot read --stdin token as UTF-8: {exc}",
                instance=instance,
                refused=True,
            )
        if args.slot == "app":
            return channel_set_app_token(instance, args.id, token)
        return set_channel_token(instance, args.id, token)
    if args.command == "identity":
        return channel_identity_fn(instance, args.id, args.user)
    if args.command == "access":
        return channel_access_fn(instance, args.id, args.access_scope_id)
    if args.command == "set-member-tools":
        return channel_set_member_tools(
            instance, args.id, args.access_scope_id, args.mode, args.tools
        )
    if args.command == "grant-admin":
        return grant_channel_admin_fn(
            instance,
            args.id,
            args.access_scope_id,
            args.user_id,
        )
    if args.command == "revoke-admin":
        return revoke_channel_admin_fn(
            instance,
            args.id,
            args.access_scope_id,
            args.user_id,
        )
    raise ValueError(f"Unsupported channel command: {args.command}")


def _email_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """The email account fields the command names."""
    email: dict[str, Any] = {}
    for key, value in (
        ("address", args.email_address),
        ("username", args.email_username),
        ("imap_host", args.imap_host),
        ("imap_port", args.imap_port),
        ("smtp_host", args.smtp_host),
        ("smtp_port", args.smtp_port),
        ("smtp_security", args.smtp_security),
        ("folders", args.email_folders),
        ("trusted_authserv_ids", args.trusted_authserv_ids),
        ("mailbox_access", args.mailbox_access),
    ):
        if value is not None:
            email[key] = value
    if args.require_sender_authentication is not None:
        email["require_sender_authentication"] = args.require_sender_authentication == "true"
    return email


def _channel_changes_from_args(args: argparse.Namespace) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if args.app_token_env is not None:
        changes["app_token_env_var"] = args.app_token_env
    if args.server_url is not None:
        changes["server_url"] = args.server_url
    email = _email_from_args(args)
    if email:
        changes["email"] = email
    if args.platform is not None:
        changes["platform"] = args.platform
    if args.agent is not None:
        changes["agent_id"] = args.agent
    if args.token_env is not None:
        changes["token_env_var"] = args.token_env
    if args.dm_scope is not None:
        changes["dm_scope"] = args.dm_scope
    if args.allow is not None:
        changes["allowed_chat_ids"] = list(args.allow)
    if args.enabled is not None:
        changes["enabled"] = args.enabled == "true"
    if args.response_mode is not None:
        changes["response_mode"] = args.response_mode
    if args.mention_patterns is not None:
        changes["mention_patterns"] = list(args.mention_patterns)
    if args.observe_unaddressed is not None:
        changes["observe_unaddressed"] = args.observe_unaddressed == "true"
    return changes


def dispatch_provider_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_providers: Callable[..., CommandResult],
    provider_status_fn: Callable[[ServerInstance, str, str | None], CommandResult],
    provider_usage_fn: Callable[[ServerInstance, Sequence[str] | None], CommandResult],
    set_provider_key: Callable[
        [ServerInstance, str, str, str | None, bool, str | None], CommandResult
    ],
    unset_provider_key_fn: Callable[
        [ServerInstance, str, str | None, str | None], CommandResult
    ] = provider_unset_key,
    connect_provider_fn: Callable[
        [ServerInstance, str, str | None, str | None], CommandResult
    ] = provider_connect,
    disconnect_provider_fn: Callable[
        [ServerInstance, str, str | None, str | None], CommandResult
    ] = provider_disconnect,
    connect_status_fn: Callable[
        [ServerInstance, str, str | None, str | None], CommandResult
    ] = provider_connect_status,
    set_enabled_fn: Callable[
        [ServerInstance, str, bool, str | None], CommandResult
    ] = provider_set_enabled,
    custom_list_fn: Callable[[ServerInstance], CommandResult] = provider_custom_list,
    custom_save_fn: Callable[..., CommandResult] = provider_custom_save,
    custom_delete_fn: Callable[[ServerInstance, str], CommandResult] = provider_custom_delete,
    usage_history_fn: Callable[
        [ServerInstance, str | None, str | None], CommandResult
    ] = provider_usage_history,
    usage_history_clear_fn: Callable[
        [ServerInstance, bool], CommandResult
    ] = provider_usage_history_clear,
) -> CommandResult:
    """Dispatch one parsed provider command against the server RPC client."""

    target_error = _accept_connection_target(args, instance)
    if target_error is not None:
        return target_error
    if args.command == "list":
        if args.details:
            return list_providers(instance, details=True)
        return list_providers(instance)
    if args.command == "custom-list":
        return custom_list_fn(instance)
    if args.command == "custom-show":
        return provider_custom_show(instance, args.provider)
    if args.command == "custom-save":
        try:
            api_key = _read_stdin_utf8() if args.api_key_stdin else args.api_key
        except OSError, UnicodeError:
            return CommandResult(
                ok=False,
                message="cannot read API key from UTF-8 stdin",
                instance=instance,
                refused=True,
            )
        definitions: dict[str, Any] = {}
        for field in ("wire", "models", "defaults"):
            path = getattr(args, field + "_file")
            if path is None:
                continue
            try:
                value = json.loads(_read_text_file(path))
            except (OSError, UnicodeError, ValueError) as exc:
                return CommandResult(
                    ok=False,
                    message=f"cannot read --{field}-file: {exc}",
                    instance=instance,
                    refused=True,
                )
            if not isinstance(value, dict):
                return CommandResult(
                    ok=False,
                    message=f"--{field}-file must hold a JSON object",
                    instance=instance,
                    refused=True,
                )
            definitions[field] = value
        return custom_save_fn(
            instance,
            args.provider,
            name=args.name,
            adapter=args.adapter,
            base_url=args.base_url,
            auth=args.auth,
            api_key=api_key,
            models_endpoint=args.models_endpoint,
            model_ids=args.model,
            revision=args.revision,
            **definitions,
            clear_wire=args.clear_wire,
        )
    if args.command == "custom-delete":
        return custom_delete_fn(instance, args.provider)
    if args.command == "status":
        return provider_status_fn(instance, args.provider, args.connection)
    if args.command == "routes":
        return provider_routes(instance, args.provider, args.model)
    if args.command == "usage":
        return provider_usage_fn(instance, args.connection)
    if args.command == "usage-history":
        return usage_history_fn(instance, args.since, args.until)
    if args.command == "usage-history-clear":
        return usage_history_clear_fn(instance, args.yes)
    if args.command in ("enable", "disable"):
        return set_enabled_fn(instance, args.provider, args.command == "enable", args.connection)
    if args.command == "set-key":
        try:
            value = _read_stdin_utf8() if args.stdin else args.value
        except OSError, UnicodeError:
            return CommandResult(
                ok=False,
                message="cannot read API key from UTF-8 stdin",
                instance=instance,
                refused=True,
            )
        return set_provider_key(
            instance,
            args.provider,
            value,
            args.connection,
            args.refresh_models,
            args.account,
        )
    if args.command == "unset-key":
        return unset_provider_key_fn(instance, args.provider, args.connection, args.account)
    if args.command == "connect":
        return connect_provider_fn(instance, args.provider, args.connection, args.account)
    if args.command == "disconnect":
        return disconnect_provider_fn(instance, args.provider, args.connection, args.account)
    if args.command == "connect-status":
        return connect_status_fn(instance, args.provider, args.connection, args.account)
    raise ValueError(f"Unsupported provider command: {args.command}")


def _accept_connection_target(
    args: argparse.Namespace, instance: ServerInstance
) -> CommandResult | None:
    """Let a Connection id such as ``ollama:local`` stand where a provider id goes.

    ``provider list`` names Connections ``<provider>:<connection>``; every
    command that also takes ``--connection`` accepts that id as its target.
    """

    target = getattr(args, "provider", None)
    if not isinstance(target, str) or ":" not in target or not hasattr(args, "connection"):
        return None
    if args.connection is not None and args.connection != target:
        return CommandResult(
            ok=False,
            message=f"conflicting targets: {target} and --connection {args.connection}",
            instance=instance,
            refused=True,
        )
    args.provider = target.split(":", 1)[0]
    args.connection = target
    return None


def dispatch_model_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_models_fn: Callable[[ServerInstance, dict[str, Any]], CommandResult],
    show_model_fn: Callable[[ServerInstance, str], CommandResult],
    refresh_models_fn: Callable[[ServerInstance, str | None], CommandResult],
    forget_wire_facts_fn: Callable[..., CommandResult] = model_forget_wire_facts,
) -> CommandResult:
    """Dispatch one parsed model command against the server RPC client."""

    if args.command == "list":
        return list_models_fn(instance, _model_filters_from_args(args))
    if args.command == "show":
        return show_model_fn(instance, args.model)
    if args.command == "refresh":
        return refresh_models_fn(instance, args.provider)
    if args.command == "forget-wire-facts":
        return forget_wire_facts_fn(instance, args.model, args.connection)
    if args.command == "favorite-list":
        return model_favorites(instance)
    if args.command in {"favorite-add", "favorite-remove"}:
        return model_favorites(instance, args.model, favorite=args.command == "favorite-add")
    raise ValueError(f"Unsupported model command: {args.command}")


def _model_filters_from_args(args: argparse.Namespace) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    for argument, rpc_field in (
        ("provider_id", "provider_id"),
        ("capability", "capabilities"),
        ("task", "tasks"),
        ("input_modality", "input_modalities"),
        ("output_modality", "output_modalities"),
        ("min_context_window", "min_context_window"),
        ("query", "query"),
        ("sort", "sort"),
    ):
        value = getattr(args, argument, None)
        if value is not None:
            filters[rpc_field] = value
    return filters


def dispatch_task_model_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_bindings_fn: Callable[[ServerInstance], CommandResult] = task_model_list,
    list_targets_fn: Callable[[ServerInstance, str], CommandResult] = task_model_targets,
    show_options_fn: Callable[
        [ServerInstance, str, str | None], CommandResult
    ] = task_model_options,
    set_binding_fn: Callable[
        [ServerInstance, str, str, str | None, Sequence[Sequence[str]]], CommandResult
    ] = task_model_set,
    set_option_fn: Callable[[ServerInstance, str, str, str], CommandResult] = task_model_set_option,
    unset_option_fn: Callable[[ServerInstance, str, str], CommandResult] = task_model_unset_option,
    clear_binding_fn: Callable[[ServerInstance, str], CommandResult] = task_model_clear,
    status_fn: Callable[[ServerInstance, str], CommandResult] = task_model_status,
) -> CommandResult:
    """Dispatch one parsed task-model command against the server RPC client."""

    if args.command == "list":
        return list_bindings_fn(instance)
    if args.command == "status":
        return status_fn(instance, args.task_type)
    if args.command == "targets":
        return list_targets_fn(instance, args.task_type)
    if args.command == "options":
        return show_options_fn(instance, args.task_type, args.target)
    if args.command == "set":
        options_json = args.options_json
        if args.options_stdin:
            try:
                options_json = _read_stdin_utf8()
            except UnicodeError as exc:
                return CommandResult(
                    ok=False,
                    message=f"cannot read --options-stdin value as UTF-8: {exc}",
                    instance=instance,
                    refused=True,
                )
        return set_binding_fn(
            instance,
            args.task_type,
            args.target,
            options_json,
            args.option_pairs,
        )
    if args.command == "set-option":
        if args.stdin and args.value is not None:
            return CommandResult(
                ok=False,
                message="task-model option set accepts either <value> or --stdin, not both",
                instance=instance,
                refused=True,
            )
        if args.stdin:
            try:
                value = _read_stdin_utf8()
            except UnicodeError as exc:
                return CommandResult(
                    ok=False,
                    message=f"cannot read --stdin value as UTF-8: {exc}",
                    instance=instance,
                    refused=True,
                )
        else:
            value = args.value
        if value is None:
            return CommandResult(
                ok=False,
                message="task-model option set requires <value> or --stdin",
                instance=instance,
                refused=True,
            )
        return set_option_fn(instance, args.task_type, args.name, value)
    if args.command == "unset-option":
        return unset_option_fn(instance, args.task_type, args.name)
    if args.command == "clear":
        return clear_binding_fn(instance, args.task_type)
    if args.command == "local-memory":
        return task_model_local_memory(instance)
    if args.command == "local-unload":
        return task_model_local_memory(instance, unload=args.target)
    if args.command in {"local-status", "local-install", "local-cancel"}:
        return task_model_local_setup(instance, args.command.removeprefix("local-"), args.target)
    raise ValueError(f"Unsupported task-model command: {args.command}")


def dispatch_extensions_command(
    args: argparse.Namespace,
    instance: ServerInstance,
    *,
    list_extensions_fn: Callable[[ServerInstance], CommandResult],
    reload_extensions_fn: Callable[[ServerInstance], CommandResult],
    enable_extension_fn: Callable[[ServerInstance, str], CommandResult],
    disable_extension_fn: Callable[[ServerInstance, str], CommandResult],
    show_extension_fn: Callable[[ServerInstance, str], CommandResult],
    set_extension_fn: Callable[[ServerInstance, str, str, str], CommandResult],
) -> CommandResult:
    """Dispatch the parsed action, including when an Extension's name is also a verb."""

    selector = args.selector
    rest = list(args.rest)

    if args.command == "list":
        if rest:
            return _extensions_usage(instance, "extensions list takes no arguments")
        return list_extensions_fn(instance)

    if args.command == "reload":
        if rest:
            return _extensions_usage(instance, "extensions reload takes no arguments")
        return reload_extensions_fn(instance)

    if args.command in ("enable", "disable"):
        if len(rest) != 1:
            return _extensions_usage(instance, f"usage: extensions {selector} <name>")
        toggle = enable_extension_fn if selector == "enable" else disable_extension_fn
        return toggle(instance, rest[0])

    # Otherwise the selector is an extension name: inspect or configure it.
    name = selector
    if args.command == "show":
        return show_extension_fn(instance, name)
    if args.command == "set":
        return _dispatch_extensions_set(args, instance, name, rest, set_extension_fn)
    return extensions_operation(instance, name, rest)


def _dispatch_extensions_set(
    args: argparse.Namespace,
    instance: ServerInstance,
    name: str,
    rest: list[str],
    set_extension_fn: Callable[[ServerInstance, str, str, str], CommandResult],
) -> CommandResult:
    """Parse ``<name> set <field> <value>`` (or ``--stdin``) and delegate."""

    if args.stdin:
        if len(rest) != 2:
            return _extensions_usage(instance, f"usage: extensions set {name} <field> --stdin")
        field = rest[1]
        try:
            value = _read_stdin_utf8()
        except (OSError, UnicodeError) as exc:
            return CommandResult(
                ok=False,
                message=f"cannot read --stdin value as UTF-8: {exc}",
                instance=instance,
                refused=True,
            )
    else:
        if len(rest) != 3:
            return _extensions_usage(
                instance, f"usage: extensions set {name} <field> <value>  (or --stdin)"
            )
        field = rest[1]
        value = rest[2]
    return set_extension_fn(instance, name, field, value)


def _extensions_usage(instance: ServerInstance, message: str) -> CommandResult:
    return CommandResult(ok=False, message=message, instance=instance, refused=True)

"""Channel management RPC commands for the vBot CLI."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from cli._pagination import list_result
from cli._recovery import format_command, target_options
from cli.formatting import bool_text as _bool_text
from cli.formatting import inline_text, record_fields
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance
from core.channels._choices import ALLOWED_CHANNEL_PLATFORMS

CHANNEL_UPDATE_FLAGS = (
    "--platform",
    "--settings-file",
    "--agent",
    "--token-env",
    "--dm-scope",
    "--allow",
    "--enabled",
    "--response-mode",
    "--mention-pattern",
    "--observe-unaddressed",
    "--app-token-env",
    "--server-url",
    "--email-address",
    "--email-username",
    "--imap-host",
    "--imap-port",
    "--smtp-host",
    "--smtp-port",
    "--smtp-security",
    "--email-folder",
    "--require-sender-authentication",
    "--trusted-authserv-id",
    "--mailbox-access",
    "--no-mailbox-access",
)


def _public_channel(row: object) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    result = public_fields(
        row,
        "id",
        "platform",
        "agent_id",
        "dm_scope",
        "enabled",
        "allowed_chat_ids",
        "token_env_var",
        "app_token_env_var",
        "response_mode",
        "mention_patterns",
        "observe_unaddressed",
        "server_url",
        "running",
        "failed",
        "connected",
        "failure_reason",
        "adapter_restart_requested",
        "mailbox_access",
    )
    if isinstance(email := row.get("email"), Mapping):
        result["email"] = public_fields(
            email,
            "address",
            "imap_host",
            "imap_port",
            "smtp_host",
            "smtp_port",
            "smtp_security",
            "folders",
            "trusted_authserv_ids",
            "require_sender_authentication",
            "mailbox_access",
        )
    if isinstance(credential := row.get("credential"), Mapping):
        result["credential"] = public_fields(credential, "key", "effective_source", "applied")
    if isinstance(denied := row.get("denied_chats"), list):
        result["denied_chats"] = [
            public_fields(entry, "chat_id", "kind", "display_name", "last_seen_at", "count")
            for entry in denied
            if isinstance(entry, Mapping)
        ]
    return result


def channel_add(
    instance: ServerInstance,
    channel_id: str,
    platform: str,
    agent_id: str,
    token_env: str | None,
    dm_scope: str,
    allowed_chat_ids: Sequence[str],
    response_mode: str = "mention",
    mention_patterns: Sequence[str] = (),
    observe_unaddressed: bool = False,
    token: str | None = None,
    app_token_env: str | None = None,
    server_url: str | None = None,
    disabled: bool = False,
    email: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> CommandResult:
    """Create a channel configuration via `channel.create` RPC."""

    params: dict[str, object] = {
        "id": channel_id,
        "platform": platform,
        "agent_id": agent_id,
        "dm_scope": dm_scope,
        "allowed_chat_ids": list(allowed_chat_ids),
    }
    if app_token_env:
        params["app_token_env_var"] = app_token_env
    if server_url:
        params["server_url"] = server_url
    if email:
        params["email"] = dict(email)
    if settings is not None:
        params["settings"] = dict(settings)
    if platform == "whatsapp" or disabled:
        params["enabled"] = False
    if token is not None:
        if not token:
            return CommandResult(
                ok=False,
                message="token from stdin must not be empty",
                instance=instance,
                refused=True,
            )
        params["token"] = token
    elif token_env:
        params["token_env_var"] = token_env
    elif platform in ALLOWED_CHANNEL_PLATFORMS - {"whatsapp"}:
        return CommandResult(
            ok=False,
            message="channel add requires --token-stdin or --token-env",
            instance=instance,
            refused=True,
        )
    if response_mode != "mention":
        params["response_mode"] = response_mode
    if mention_patterns:
        params["mention_patterns"] = list(mention_patterns)
    if observe_unaddressed:
        params["observe_unaddressed"] = True
    payload = _rpc_call(instance, "channel.create", params)
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"id": channel_id, **_public_channel(payload.data)},
        ok=True,
        message=_format_channel_operation("created", payload.data, channel_id),
        instance=instance,
        attention=_channel_attention(payload.data),
    )


def channel_whatsapp(
    instance: ServerInstance,
    channel_id: str,
    action: str,
    *,
    reset: bool = False,
    choice: str | None = None,
    confirmation: str | None = None,
) -> CommandResult:
    params: dict[str, object] = {"id": channel_id}
    if action == "pair":
        params["reset"] = reset
    elif action == "account":
        params.update(choice=choice, confirmation=confirmation)
    payload = _rpc_call(instance, f"channel.whatsapp.{action}", params)
    if not payload.ok:
        return payload.to_command_result()
    fields = {
        key: payload.data.get(key)
        for key in ("id", "installed", "setup", "state", "error")
        if payload.data.get(key) is not None
    }
    pending = payload.data.get("confirmation")
    if fields.get("state") == "account_choice" and isinstance(pending, str):
        fields["confirmation"] = pending
        fields["legacy"] = payload.data.get("legacy") is True
    message = "\n".join(f"{key}: {value}" for key, value in fields.items())
    if fields.get("state") == "account_choice":
        source = (
            "unassigned Channel history" if fields.get("legacy") else "previous account's history"
        )
        message += f"\nThe {source} is on hold."
        if isinstance(pending, str):
            command = ("vbot", "channel", "whatsapp", "account", channel_id)
            options = ("--confirmation", pending, *target_options(instance))
            message += (
                "\nTo start a separate conversation: "
                + format_command((*command, "separate", *options))
                + "\nTo transfer the held Session and deliver its pending replies to this account: "
                + format_command((*command, "transfer", *options))
            )
    elif action == "account":
        message += (
            "\nThe linked account has a separate conversation."
            if choice == "separate"
            else "\nThe linked account takes over the held conversation and its pending replies."
        )
    elif fields.get("state") == "pairing":
        message += "\nOpen Settings > Channels for the private pairing QR code."
    return CommandResult(
        data=fields,
        ok=True,
        message=message,
        instance=instance,
        attention=("WhatsApp needs attention; inspect setup error or link the account again",)
        if payload.data.get("setup") == "failed" or payload.data.get("state") == "logged_out"
        else (),
    )


def channel_set_app_token(instance: ServerInstance, channel_id: str, token: str) -> CommandResult:
    if not token:
        return CommandResult(
            ok=False, message="token from stdin must not be empty", instance=instance, refused=True
        )
    payload = _rpc_call(
        instance, "channel.set_token", {"id": channel_id, "token": token, "slot": "app"}
    )
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"id": channel_id, **_public_channel(payload.data)},
        ok=True,
        message=_format_channel_token_result(payload.data, channel_id),
        instance=instance,
        attention=_channel_attention(payload.data),
    )


def channel_list(instance: ServerInstance) -> CommandResult:
    """Return formatted channel list output from `channel.list` RPC."""

    payload = _rpc_call(instance, "channel.list", {})
    if not payload.ok:
        return payload.to_command_result()
    channels = payload.data.get("channels")
    if not isinstance(channels, list):
        return CommandResult(
            ok=False, message="RPC result missing channels list", instance=instance
        )
    platforms = payload.data.get("platforms")
    return list_result(
        instance,
        channels,
        lambda page: _format_channels_and_platforms(page, platforms),
        project=lambda page: {
            "channels": [_public_channel(row) for row in page],
            "platforms": [
                public_fields(row, "id", "label", "settings_schema")
                for row in platforms
                if isinstance(row, Mapping)
            ]
            if isinstance(platforms, list)
            else [],
        },
    )


def channel_settings(
    instance: ServerInstance, channel_id: str, fields: Sequence[str]
) -> CommandResult:
    """Read selected flat settings and their live declarations in one snapshot."""
    payload = _rpc_call(instance, "channel.list", {})
    if not payload.ok:
        return payload.to_command_result()
    channels = payload.data.get("channels")
    platforms = payload.data.get("platforms")
    if not isinstance(channels, list) or not isinstance(platforms, list):
        return CommandResult(
            ok=False, message="Missing Channel or platform catalog", instance=instance
        )
    channel = next(
        (row for row in channels if isinstance(row, dict) and row.get("id") == channel_id), None
    )
    if channel is None:
        return CommandResult(
            ok=False, message=f"Channel not found: {inline_text(channel_id)}", instance=instance
        )
    saved = channel.get("settings", {})
    if not isinstance(saved, dict):
        return CommandResult(ok=False, message="Invalid Channel settings", instance=instance)
    schema = next(
        (
            row.get("settings_schema")
            for row in platforms
            if isinstance(row, dict) and row.get("id") == channel.get("platform")
        ),
        None,
    )
    properties = _simple_properties(schema)
    visible = {
        name: saved[name]
        for name in fields
        if name in saved and _displayable_setting(name, properties.get(name), saved[name])
    }
    omitted = len(saved) - len(visible)
    message = f"settings={json.dumps(visible)}"
    if omitted:
        message += (
            f"\nOmitted {omitted} saved fields. "
            "Do not use this partial result with --settings-file."
        )
    return CommandResult(
        ok=True,
        instance=instance,
        data={"id": channel_id, "settings": visible, "omitted": omitted},
        message=message,
    )


def _simple_properties(schema: object) -> dict[str, Any]:
    # A second declaration in patternProperties, allOf, etc. can mark a
    # seemingly readable field as writeOnly. Require a flat object schema.
    if (
        not isinstance(schema, dict)
        or schema.get("type") != "object"
        or schema.keys()
        - {
            "$schema",
            "type",
            "title",
            "description",
            "properties",
            "required",
            "additionalProperties",
            "minProperties",
            "maxProperties",
        }
        or not isinstance(schema.get("additionalProperties", True), bool)
    ):
        return {}
    properties = schema.get("properties")
    return properties if isinstance(properties, dict) else {}


def _displayable_setting(name: str, declaration: object, value: object) -> bool:
    # Credentials belong in the Secret Store. Stay conservative for custom
    # platforms, schema changes and declarations we cannot interpret locally.
    if not isinstance(declaration, dict):
        return False
    kind = declaration.get("type")
    if not (
        (kind == "string" and isinstance(value, str))
        or (kind == "boolean" and isinstance(value, bool))
        or (kind == "integer" and type(value) is int)
        or (kind == "number" and type(value) in (int, float))
    ):
        return False
    if declaration.keys() - {
        "type",
        "title",
        "description",
        "enum",
        "const",
        "default",
        "examples",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "pattern",
        "readOnly",
    }:
        return False
    return not any(
        word in name.casefold()
        for word in ("secret", "password", "passwd", "token", "key", "credential", "auth", "cookie")
    )


def _format_channels_and_platforms(channels: list[Any], platforms: object) -> str:
    message = _format_channel_rows(channels)
    if isinstance(platforms, list):
        message += "\n\navailable platforms:"
        for platform in platforms:
            if isinstance(platform, dict) and isinstance(platform.get("id"), str):
                schema = json.dumps(platform.get("settings_schema", {}), ensure_ascii=False)
                message += "\n" + record_fields(
                    [
                        f"id={platform['id']}",
                        f"label={platform.get('label', platform['id'])}",
                        f"settings_schema={schema}",
                    ]
                )
    return message


def channel_remove(instance: ServerInstance, channel_id: str) -> CommandResult:
    """Delete a channel configuration via `channel.delete` RPC."""

    payload = _rpc_call(instance, "channel.delete", {"id": channel_id})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"id": channel_id, "removed": True},
        ok=True,
        message=f"removed {channel_id}",
        instance=instance,
    )


def channel_update(
    instance: ServerInstance,
    channel_id: str,
    changes: Mapping[str, Any],
) -> CommandResult:
    """Update a channel configuration via `channel.update` RPC."""

    if not changes:
        return CommandResult(
            ok=False,
            message=f"no channel fields provided; use one of: {', '.join(CHANNEL_UPDATE_FLAGS)}",
            instance=instance,
            refused=True,
        )

    payload = _rpc_call(instance, "channel.update", {"id": channel_id, **dict(changes)})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"id": channel_id, **_public_channel(payload.data)},
        ok=True,
        message=_format_channel_operation("updated", payload.data, channel_id),
        instance=instance,
        attention=_channel_attention(payload.data),
    )


def channel_enable(
    instance: ServerInstance,
    channel_id: str,
    require_no_mailbox_access: bool = False,
    access_review_basis: str | None = None,
) -> CommandResult:
    """Enable a channel listener via `channel.enable` RPC."""

    params: dict[str, Any] = {"id": channel_id}
    if require_no_mailbox_access:
        params["require_no_mailbox_access"] = True
    if access_review_basis is not None:
        params["access_review_basis"] = access_review_basis
    payload = _rpc_call(instance, "channel.enable", params)
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"id": channel_id, **_public_channel(payload.data)},
        ok=True,
        message=_format_channel_operation("enabled", payload.data, channel_id),
        instance=instance,
        attention=_channel_attention(payload.data),
    )


def channel_disable(instance: ServerInstance, channel_id: str) -> CommandResult:
    """Disable a channel listener via `channel.disable` RPC."""

    payload = _rpc_call(instance, "channel.disable", {"id": channel_id})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"id": channel_id, **_public_channel(payload.data)},
        ok=True,
        message=_format_channel_operation("disabled", payload.data, channel_id),
        instance=instance,
        attention=_channel_attention(payload.data),
    )


def channel_status(instance: ServerInstance, channel_id: str) -> CommandResult:
    """Fetch channel runtime status via `channel.status` RPC."""

    payload = _rpc_call(instance, "channel.status", {"id": channel_id})
    if not payload.ok:
        return payload.to_command_result()
    resolved_id = _string_or_default(payload.data.get("id"), channel_id)
    enabled_text = _bool_text(payload.data.get("enabled"))
    running_text = _bool_text(payload.data.get("running"))
    failed_text = _bool_text(payload.data.get("failed"))
    failure_reason = payload.data.get("failure_reason")
    failure_suffix = (
        f" failure_reason={failure_reason}"
        if isinstance(failure_reason, str) and failure_reason
        else ""
    )
    lines = [
        f"{resolved_id}: enabled={enabled_text} running={running_text} "
        f"failed={failed_text}{failure_suffix}"
    ]
    if isinstance(payload.data.get("connected"), bool):
        lines.append(f"connected={_bool_text(payload.data['connected'])}")
    if isinstance(payload.data.get("mailbox_access"), bool):
        lines.append(f"mailbox_access={_bool_text(payload.data['mailbox_access'])}")
    lines.extend(_format_denied_chats(resolved_id, payload.data.get("denied_chats")))
    return CommandResult(
        data={"id": channel_id, **_public_channel(payload.data)},
        ok=True,
        message="\n".join(lines),
        instance=instance,
        attention=_channel_attention(payload.data),
    )


def channel_set_token(
    instance: ServerInstance,
    channel_id: str,
    token: str,
) -> CommandResult:
    """Persist a channel token through RPC and report its live application state."""
    if not token:
        return CommandResult(
            ok=False, message="token from stdin must not be empty", instance=instance, refused=True
        )

    payload = _rpc_call(
        instance,
        "channel.set_token",
        {"id": channel_id, "token": token},
    )
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"id": channel_id, **_public_channel(payload.data)},
        ok=True,
        message=_format_channel_token_result(payload.data, channel_id),
        instance=instance,
        attention=_channel_attention(payload.data),
    )


def channel_identity(
    instance: ServerInstance,
    channel_id: str,
    user_id: str | None = None,
) -> CommandResult:
    """Show or set the Channel account's own stable platform user id."""
    method = "channel.identity.set" if user_id is not None else "channel.access.get"
    params: dict[str, object] = {"id": channel_id}
    if user_id is not None:
        params["user_id"] = user_id
    payload = _rpc_call(instance, method, params)
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"channel_id": channel_id, **public_fields(payload.data, "self_user_id")},
        ok=True,
        message=_format_channel_identity(payload.data, channel_id),
        instance=instance,
    )


def channel_access(
    instance: ServerInstance,
    channel_id: str,
    access_scope_id: str | None = None,
) -> CommandResult:
    """List saved groups, or show the participants and roles of one group."""
    payload = _rpc_call(instance, "channel.access.get", {"id": channel_id})
    if not payload.ok:
        return payload.to_command_result()
    groups = payload.data.get("groups")
    if not isinstance(groups, list):
        return CommandResult(
            ok=False, message="The server did not return the Channel's groups.", instance=instance
        )
    ids = [
        g["access_scope_id"]
        for g in groups
        if isinstance(g, Mapping) and isinstance(g.get("access_scope_id"), str)
    ]
    if access_scope_id is None:
        default = payload.data.get("member_tools")
        heading = f"{len(ids)} saved groups for Channel {inline_text(channel_id)}"
        if isinstance(default, Mapping):
            heading += f"\ndefault member Tools: {_member_tool_names(default)}"
        return list_result(
            instance,
            ids,
            lambda page: "\n".join([heading, *(f"- {inline_text(g)}" for g in page)]),
            project=lambda page: {
                "channel_id": channel_id,
                "groups": page,
                "member_tools": public_fields(default, "mode", "allowed")
                if isinstance(default, Mapping)
                else None,
            },
        )
    if access_scope_id not in ids:
        available = ", ".join(inline_text(group_id) for group_id in ids) or "none"
        return CommandResult(
            ok=False,
            message=(
                f"Channel {inline_text(channel_id)} has no saved group "
                f"{inline_text(access_scope_id)}. Saved group ids: {available}"
            ),
            instance=instance,
        )
    group = next(
        g for g in groups if isinstance(g, Mapping) and g.get("access_scope_id") == access_scope_id
    )
    public = _public_group(group)
    participants = public.get("participants", [])
    return list_result(
        instance,
        participants,
        lambda page: _format_group_access(
            {"groups": [{**public, "participants": page}]}, channel_id, access_scope_id
        ),
        project=lambda page: {"channel_id": channel_id, "group": {**public, "participants": page}},
    )


def channel_set_member_tools(
    instance: ServerInstance,
    channel_id: str,
    access_scope_id: str | None,
    mode: str,
    tools: list[str] | None,
) -> CommandResult:
    if (mode == "selected") != bool(tools):
        return CommandResult(
            ok=False,
            refused=True,
            message="Use --tool only with selected mode. Supply one or more Tool names.",
            instance=instance,
        )
    policy: dict[str, Any] | None = None if mode == "inherit" else {"mode": mode}
    if policy is not None and tools:
        policy["allowed"] = tools
    params: dict[str, Any] = {"id": channel_id, "policy": policy}
    if access_scope_id is not None:
        params["access_scope_id"] = access_scope_id
    payload = _rpc_call(instance, "channel.member_tools.set", params)
    if not payload.ok:
        return payload.to_command_result()
    if access_scope_id is not None:
        group = next(
            (
                g
                for g in payload.data.get("groups", [])
                if isinstance(g, Mapping) and g.get("access_scope_id") == access_scope_id
            ),
            None,
        )
        # Removing the only saved property of a group can remove its row entirely.
        effective = (
            group.get("effective_member_tools")
            if group is not None
            else payload.data.get("member_tools")
            if policy is None
            else None
        )
        scope = f"{inline_text(channel_id)} group {inline_text(access_scope_id)}"
    else:
        effective = payload.data.get("member_tools")
        scope = f"{inline_text(channel_id)} default"
    if not isinstance(effective, Mapping):
        return CommandResult(
            ok=False,
            message=f"The server did not report the saved member Tools for {scope}.",
            instance=instance,
        )
    return CommandResult(
        data={
            "channel_id": channel_id,
            "access_scope_id": access_scope_id,
            "inherited": mode == "inherit",
            "member_tools": public_fields(effective, "mode", "allowed"),
        },
        ok=True,
        message=f"{scope}: member Tools {_member_tool_names(effective)}"
        + (" (inherited)" if mode == "inherit" else ""),
        instance=instance,
    )


def _member_tool_names(policy: Mapping[str, Any]) -> str:
    if policy.get("mode") == "selected":
        return "selected: " + ", ".join(inline_text(name) for name in policy.get("allowed", []))
    return inline_text(policy.get("mode"))


def _public_group(row: object) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    group = public_fields(row, "access_scope_id", "admin_user_ids")
    for key in ("member_tools", "effective_member_tools"):
        policy = row.get(key)
        if isinstance(policy, Mapping):
            group[key] = public_fields(policy, "mode", "allowed")
        elif key in row:
            group[key] = None
    if isinstance(participants := row.get("participants"), list):
        group["participants"] = [
            public_fields(person, "user_id", "display_name", "role")
            for person in participants
            if isinstance(person, Mapping)
        ]
    return group


def _group_by_scope(value: Mapping[str, Any], access_scope_id: str) -> dict[str, Any]:
    groups = value.get("groups")
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, Mapping) and group.get("access_scope_id") == access_scope_id:
                return _public_group(group)
    return {"access_scope_id": access_scope_id, "admin_user_ids": [], "participants": []}


def channel_grant_admin(
    instance: ServerInstance,
    channel_id: str,
    access_scope_id: str,
    user_id: str,
) -> CommandResult:
    """Add one group admin and print the resulting saved group state."""
    return _mutate_channel_admin(
        instance,
        "channel.admin.grant",
        channel_id,
        access_scope_id,
        user_id,
    )


def channel_revoke_admin(
    instance: ServerInstance,
    channel_id: str,
    access_scope_id: str,
    user_id: str,
) -> CommandResult:
    """Remove one additional group admin and print the resulting saved group state."""
    return _mutate_channel_admin(
        instance,
        "channel.admin.revoke",
        channel_id,
        access_scope_id,
        user_id,
    )


def _mutate_channel_admin(
    instance: ServerInstance,
    method: str,
    channel_id: str,
    access_scope_id: str,
    user_id: str,
) -> CommandResult:
    payload = _rpc_call(
        instance,
        method,
        {
            "id": channel_id,
            "access_scope_id": access_scope_id,
            "user_id": user_id,
        },
    )
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        data={"channel_id": channel_id, "group": _group_by_scope(payload.data, access_scope_id)},
        ok=True,
        message=_format_group_access(payload.data, channel_id, access_scope_id),
        instance=instance,
    )


def _format_channel_identity(value: Mapping[str, Any], fallback_id: str) -> str:
    channel_id = _string_or_default(value.get("channel_id"), fallback_id)
    self_user_id = value.get("self_user_id")
    rendered_identity = (
        self_user_id if isinstance(self_user_id, str) and self_user_id else "not set"
    )
    return f"channel={inline_text(channel_id)} self_user_id={inline_text(rendered_identity)}"


def _format_group_access(
    value: Mapping[str, Any],
    fallback_id: str,
    access_scope_id: str,
) -> str:
    channel_id = _string_or_default(value.get("channel_id"), fallback_id)
    group = _group_by_scope(value, access_scope_id)
    header = f"channel={inline_text(channel_id)} group={inline_text(access_scope_id)}"
    admin_ids = _format_allowed_chat_ids(group.get("admin_user_ids"))
    lines = [
        header,
        f"admins={admin_ids}",
    ]
    if isinstance((effective := group.get("effective_member_tools")), Mapping):
        inherited = " (inherited)" if group.get("member_tools") is None else ""
        lines.append(f"member Tools: {_member_tool_names(effective)}{inherited}")
    lines.append("participants:")
    participants = group.get("participants")
    if not isinstance(participants, list) or not participants:
        lines[-1] = "participants: none"
        return "\n".join(lines)
    for participant in participants:
        if not isinstance(participant, Mapping):
            continue
        user_id = _string_or_default(participant.get("user_id"), "?")
        display_name = _string_or_default(participant.get("display_name"), user_id)
        role = _string_or_default(participant.get("role"), "member")
        lines.append(
            f"- user_id={inline_text(user_id)} name={inline_text(display_name)} "
            f"role={inline_text(role)}"
        )
    return "\n".join(lines)


def _format_denied_chats(channel_id: str, value: object) -> list[str]:
    if not isinstance(value, list) or not value:
        return []

    lines = ["denied inbound chats (messaged the bot but are not in the allowlist):"]
    for entry in value:
        if not isinstance(entry, dict):
            continue
        chat_id = _string_or_default(entry.get("chat_id"), "?")
        kind = _string_or_default(entry.get("kind"), "?")
        display_name = entry.get("display_name")
        name_part = (
            f" name={display_name}" if isinstance(display_name, str) and display_name else ""
        )
        last_seen = _string_or_default(entry.get("last_seen_at"), "?")
        count = entry.get("count")
        count_part = f" messages={count}" if isinstance(count, int) else ""
        lines.append(
            f"- chat_id={chat_id} kind={kind}{name_part} last_seen={last_seen}{count_part}"
        )
    lines.append(
        f"to allow a chat: vbot channel update {channel_id} --allow <all allowed chat ids> "
        "(--allow replaces the full list; include existing ids)"
    )
    return lines


def _format_channel_rows(channels: Sequence[object]) -> str:
    if not channels:
        return "no channels configured"

    lines = ["channels:"]
    for channel in channels:
        lines.append(_format_channel_row(channel))
    return "\n".join(lines)


def _format_channel_row(channel: object) -> str:
    if not isinstance(channel, dict):
        return "- invalid channel entry"

    channel_id = _string_or_default(channel.get("id"), "?")
    platform = _string_or_default(channel.get("platform"), "?")
    agent_id = _string_or_default(channel.get("agent_id"), "?")
    dm_scope = _string_or_default(channel.get("dm_scope"), "?")
    token_env_var = _string_or_default(channel.get("token_env_var"), "?")
    allowed_chat_ids = _format_allowed_chat_ids(channel.get("allowed_chat_ids"))
    enabled_text = _bool_text(channel.get("enabled"))
    fields = [
        f"- id={channel_id}",
        f" platform={platform}",
        f" agent={agent_id}",
        f" dm_scope={dm_scope}",
        f" enabled={enabled_text}",
        f" allowed_chat_ids={allowed_chat_ids}",
        f" token_env_var={token_env_var}",
    ]
    if "response_mode" in channel:
        fields.append(
            f" response_mode={_string_or_default(channel.get('response_mode'), 'mention')}"
        )
    if "mention_patterns" in channel:
        fields.append(
            f" mention_patterns={_format_allowed_chat_ids(channel.get('mention_patterns'))}"
        )
    if "observe_unaddressed" in channel:
        fields.append(f" observe_unaddressed={_bool_text(channel.get('observe_unaddressed'))}")
    for key in ("app_token_env_var", "server_url"):
        if channel.get(key):
            fields.append(f" {key}={channel[key]}")
    email = channel.get("email")
    if isinstance(email, Mapping):
        fields.append(
            f" email={email.get('address')}"
            f" imap={email.get('imap_host')}:{email.get('imap_port')}"
            f" smtp={email.get('smtp_host')}:{email.get('smtp_port')}/{email.get('smtp_security')}"
            f" folders={_format_allowed_chat_ids(email.get('folders'))}"
            f" trusted_authserv_ids={_format_allowed_chat_ids(email.get('trusted_authserv_ids'))}"
            f" mailbox_access={_bool_text(email.get('mailbox_access', False))}"
        )
    return record_fields(fields, separator="")


def _format_allowed_chat_ids(value: object) -> str:
    if not isinstance(value, list) or not value:
        return "-"
    rendered = [inline_text(item) for item in value]
    return ",".join(rendered)


def _format_channel_operation(action: str, channel: Mapping[str, Any], fallback_id: str) -> str:
    channel_id = _string_or_default(channel.get("id"), fallback_id)
    if set(channel) <= {"id", "ok"}:
        return f"{action} {channel_id}"
    lines = [f"{action} channel {channel_id}", _format_channel_row(channel)]
    credential = channel.get("credential")
    lines.extend(_format_credential_lines(credential))
    if isinstance(credential, Mapping):
        lines.extend(_format_channel_health_lines(channel))
        lines.extend(_format_credential_warning_lines(credential))
        lines.append(f"verify: vbot channel status {channel_id}")
    return "\n".join(lines)


def _format_channel_token_result(result: Mapping[str, Any], fallback_id: str) -> str:
    channel_id = _string_or_default(result.get("id"), fallback_id)
    lines = [f"saved token for channel {channel_id}"]
    lines.extend(_format_credential_lines(result.get("credential")))
    lines.append(f"adapter_restart_requested={_bool_text(result.get('adapter_restart_requested'))}")
    lines.extend(_format_channel_health_lines(result))
    credential = result.get("credential")
    lines.extend(_format_credential_warning_lines(credential))
    lines.append(f"verify: vbot channel status {channel_id}")
    return "\n".join(lines)


def _format_credential_lines(value: object) -> list[str]:
    if not isinstance(value, Mapping):
        return []
    credential_key = _string_or_default(value.get("key"), "?")
    effective_source = _string_or_default(value.get("effective_source"), "none")
    return [
        f"credential_key={credential_key}",
        f"effective_source={effective_source} applied={_bool_text(value.get('applied'))}",
    ]


def _format_channel_health_lines(value: Mapping[str, Any]) -> list[str]:
    lines = [
        f"enabled={_bool_text(value.get('enabled'))} "
        f"running={_bool_text(value.get('running'))} "
        f"failed={_bool_text(value.get('failed'))}"
    ]
    failure_reason = value.get("failure_reason")
    if isinstance(failure_reason, str) and failure_reason:
        lines.append(f"failure_reason={failure_reason}")
    return lines


def _format_credential_warning_lines(value: object) -> list[str]:
    if not isinstance(value, Mapping):
        return []
    if value.get("effective_source") != "process_environment":
        return []
    return ["warning: the process environment still overrides the saved data-dir token"]


def _channel_attention(channel: Mapping[str, Any]) -> tuple[str, ...]:
    notes: list[str] = []
    if channel.get("failed") is True:
        notes.append("Channel listener failed; inspect the failure details")
    elif channel.get("enabled") is True and channel.get("running") is False:
        notes.append("Channel is enabled but its listener is not running")
    credential = channel.get("credential")
    if (
        isinstance(credential, Mapping)
        and credential.get("effective_source") == "process_environment"
    ):
        notes.append("Process environment overrides the saved token")
    return tuple(notes)

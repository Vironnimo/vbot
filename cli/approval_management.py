"""Permission profiles and operator decisions over the WebUI's RPC contract."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from typing import Any

from cli._input import _read_stdin_utf8, _read_text_file
from cli._profile_review import profile_write_condition
from cli._recovery import format_command, target_options
from cli.device_management import run_refusal
from cli.formatting import inline_text, record_fields
from cli.rpc_client import RpcPayload, rpc_call
from cli.server_management import CommandResult, ServerInstance


def dispatch_permission_profiles(
    args: argparse.Namespace, instance: ServerInstance
) -> CommandResult:
    """Show profile names and edit a shared rule set through the operator RPCs."""
    command = args.command
    params: dict[str, Any] = {}
    method = "permissions.profiles"
    if command == "list" and (not 1 <= args.limit <= 200 or args.offset < 0):
        return _failure(
            instance,
            args.json,
            "invalid_arguments",
            "--limit needs 1-200 and --offset needs 0 or more.",
            refused=True,
        )
    if command in {"save", "delete"}:
        method = f"permissions.{command}_profile"
        params["name"] = args.name
        params.update(profile_write_condition())
    if command == "save":
        try:
            rules = profile_input(args)
        except (OSError, ValueError) as error:
            source = "stdin" if args.stdin else inline_text(args.file)
            return _failure(
                instance,
                args.json,
                "invalid_rules_input" if args.stdin else "invalid_rules_file",
                f"Cannot read {source}: {inline_text(error)}. No profile was saved.",
                refused=True,
            )
        params["permission_rules"] = rules
    response = rpc_call(instance, method, params)
    if not response.ok:
        return _rpc_failure(response, args.json)
    try:
        profiles = profile_rows(response.data)
    except ValueError as error:
        return _failure(instance, args.json, "invalid_response", str(error))
    if command == "list":
        end = None if getattr(args, "all", False) else args.offset + args.limit
        page = profiles[args.offset : end]
        data = {"profiles": page, "total": len(profiles)}
        lines = [f"Permission profiles: showing {len(page)} of {len(profiles)}."]
        lines.extend(
            f"  {inline_text(p['name'])} ({'built-in' if p['builtin'] else 'custom'})" for p in page
        )
        if args.offset + len(page) < len(profiles):
            lines.append(
                f"Next: vbot permission-profiles list --offset {args.offset + len(page)} "
                f"--limit {args.limit} {format_command(target_options(instance))}"
            )
    else:
        name = inline_text(args.name)
        profile = next((p for p in profiles if p["name"] == args.name), None)
        if command == "delete" and profile is None:
            data = {"name": args.name, "deleted": True}
            lines = [f"Deleted permission profile {name}."]
        elif command in {"save", "show"} and profile is not None:
            data = profile
            label = "Saved permission profile" if command == "save" else "Permission profile"
            lines = [
                f"{label}: {name}",
                f"Origin: {'built-in' if profile['builtin'] else 'custom'}",
                f"Rules: {json.dumps(profile['rules'], sort_keys=True, ensure_ascii=True)}",
            ]
        elif command == "show":
            return _failure(
                instance,
                args.json,
                "profile_not_found",
                f"Unknown permission profile {name}. Available profiles: "
                + ", ".join(inline_text(p["name"]) for p in profiles),
            )
        else:
            return _failure(
                instance,
                args.json,
                "invalid_response",
                f"The server catalog does not confirm the requested change to {name}.",
            )
    return CommandResult(
        ok=True,
        message=json.dumps(data, ensure_ascii=True) if args.json else "\n".join(lines),
        instance=instance,
        data=data,
    )


def profile_input(args: argparse.Namespace) -> dict[str, Any]:
    if isinstance(reviewed := getattr(args, "_profile_input", None), dict):
        return reviewed
    rules = json.loads(_read_stdin_utf8() if args.stdin else _read_text_file(args.file))
    if not isinstance(rules, dict):
        raise ValueError("expected a JSON object of Permission Rules")
    # An approval can wait while the input file changes. Write the reviewed rules.
    args._profile_input = rules
    return rules


def profile_rows(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    profiles = data.get("profiles")
    if not isinstance(profiles, list) or not all(
        isinstance(profile, dict)
        and isinstance(profile.get("name"), str)
        and isinstance(profile.get("builtin"), bool)
        and isinstance(profile.get("rules"), dict)
        for profile in profiles
    ):
        raise ValueError("The server returned no valid profile catalog.")
    return profiles


def dispatch_session_permissions(
    args: argparse.Namespace, instance: ServerInstance
) -> CommandResult:
    """Use the same operator-only Session decisions as the Permissions editor."""
    command = args.command
    params: dict[str, Any] = {"agent_id": args.agent, "session_id": args.session}
    method = "permissions.session"
    if command != "permissions-show":
        refusal = run_refusal(
            "session permissions " + command.removeprefix("permissions-"),
            "the user can change Session permissions in their terminal or in the WebUI",
        )
        if refusal:
            return _failure(instance, args.json, "user_decision_required", refusal, refused=True)
    if command == "permissions-set":
        method = "permissions.set_session_rules"
        if args.inherit:
            if args.ceiling_revision is not None:
                return _failure(
                    instance,
                    args.json,
                    "invalid_arguments",
                    "--ceiling-revision applies to a profile selection.",
                    refused=True,
                )
            params["permission_rules"] = None
        else:
            params["profile"] = args.profile
            # Full Access removes a stored ceiling. Apply it only to the ceiling the
            # operator saw, or when the Session has no ceiling.
            params["expected_ceiling"] = args.ceiling_revision or ""
    elif command == "permissions-revoke":
        method = "permissions.remove_session_grants"
        if args.rule is not None:
            if args.computer is not None:
                return _failure(
                    instance,
                    args.json,
                    "invalid_arguments",
                    "--computer identifies the Computer of a --read-folder grant.",
                    refused=True,
                )
            params["rules"] = args.rule
        else:
            params["read_folder"] = args.read_folder
            if args.computer is not None:
                params["computer_id"] = args.computer
    result = rpc_call(instance, method, params)
    if not result.ok:
        return _rpc_failure(result, args.json)
    data = result.data
    if not isinstance(data.get("session_grants"), list):
        return _failure(
            instance,
            args.json,
            "invalid_response",
            "The server returned no Session grant list. Inspect the Session "
            "before repeating a change.",
        )
    if args.json:
        return CommandResult(True, json.dumps(data, ensure_ascii=True), instance, data=data)
    verb = "Permissions for" if command == "permissions-show" else "Updated permissions for"
    lines = [f"{verb} Session {inline_text(args.session)} of {inline_text(args.agent)}."]
    if "restricted" in data:
        lines.append(f"Restricted: {'yes' if data['restricted'] else 'no'}")
    if "session_profile" in data:
        choice = data["session_profile"] or (
            "individual rules" if data.get("session_rules") is not None else "inherited"
        )
        lines.append("Session profile: " + inline_text(choice))
    if command == "permissions-show":
        default = _approval_setting(data.get("refuse_approvals_default"))
        choice = data.get("session_refuse_approvals")
        if isinstance(choice, bool):
            setting = f"{_approval_setting(choice)} (explicit)"
        elif choice is None and "session_refuse_approvals" in data:
            setting = f"{default} (inherited)"
        else:
            setting = "unknown"
        lines.append(f"Session approval setting: {setting}, default: {default}")
    if revision := data.get("ceiling_revision"):
        lines.append("ceiling_revision: " + inline_text(revision))
    if data.get("ceiling_cleared"):
        lines.append("Removed the inherited limit.")
    if error := data.get("session_profile_error"):
        lines.append("Profile unavailable: " + inline_text(error))
    for label, key in (
        ("Layer", "layers"),
        ("Saved rule", "session_grants"),
        ("Saved read folder", "session_read_folders"),
    ):
        for row in data.get(key, []):
            lines.append(
                f"{label}: "
                + (inline_text(row) if isinstance(row, str) else json.dumps(row, ensure_ascii=True))
            )
    if not data["session_grants"] and not data.get("session_read_folders"):
        lines.append("No saved Session grants.")
    return CommandResult(True, "\n".join(lines), instance, data=data)


def _approval_setting(refuse: object) -> str:
    if not isinstance(refuse, bool):
        return "unknown"
    return "refuse without asking" if refuse else "ask"


def dispatch_approval_command(args: argparse.Namespace, instance: ServerInstance) -> CommandResult:
    """List, inspect or answer a pending server-owned approval."""
    if args.command in {"allow", "reject"}:
        refusal = run_refusal(
            "approvals " + args.command,
            "the user can answer in the WebUI or run this command in their own terminal",
        )
        if refusal:
            return _failure(instance, args.json, "user_decision_required", refusal, refused=True)
        params = {"id": args.id, "decision": args.command}
        if rules := getattr(args, "remember", None):
            params["remember"] = rules
        elif (folder := getattr(args, "read_folder", None)) is not None:
            params["read_folder"] = folder
        result = rpc_call(instance, "permissions.resolve", params)
        if not result.ok:
            return _rpc_failure(result, args.json)
        if result.data.get("resolved") is not True:
            return _failure(
                instance, args.json, "invalid_response", "The server did not confirm the decision."
            )
        data = {**params, "resolved": True}
        message = (
            json.dumps(data, ensure_ascii=True)
            if args.json
            else (
                f"{'Allowed once' if args.command == 'allow' else 'Rejected'} "
                f"{inline_text(args.id)}."
            )
        )
        if (
            args.command == "allow"
            and not args.json
            and ("remember" in params or "read_folder" in params)
        ):
            grant = params.get("remember", [params.get("read_folder")])
            message = f"Allowed {inline_text(args.id)} and saved this Session access: " + ", ".join(
                inline_text(item) for item in grant
            )
        return CommandResult(ok=True, message=message, instance=instance, data=data)
    if args.command == "list" and (not 1 <= args.limit <= 200 or args.offset < 0):
        return _failure(
            instance,
            args.json,
            "invalid_arguments",
            "--limit needs 1-200 and --offset needs 0 or more. No request was answered.",
            refused=True,
        )
    result = rpc_call(instance, "permissions.pending", {})
    if not result.ok:
        return _rpc_failure(result, args.json)
    requests = result.data.get("requests")
    if not isinstance(requests, list) or not all(isinstance(item, dict) for item in requests):
        return _failure(
            instance,
            args.json,
            "invalid_response",
            "The server response has no valid pending requests list.",
        )
    if args.command == "show":
        request = next((item for item in requests if item.get("id") == args.id), None)
        if request is None:
            return _failure(
                instance,
                args.json,
                "approval_not_found",
                f"Request {inline_text(args.id)} is no longer pending. No request was answered.",
            )
        return CommandResult(
            ok=True,
            message=json.dumps(request, ensure_ascii=True) if args.json else _details(request),
            instance=instance,
            data=request,
        )
    end = None if getattr(args, "all", False) else args.offset + args.limit
    selected = requests[args.offset : end]
    data = {"revision": result.data.get("revision"), "requests": selected, "total": len(requests)}
    if args.json:
        message = json.dumps(data, ensure_ascii=True)
    else:
        lines = [f"Pending approvals: showing {len(selected)} of {len(requests)}; server order."]
        lines.extend(_row(item) for item in selected)
        if args.offset + len(selected) < len(requests):
            lines.append(
                f"Next: vbot approvals list --offset {args.offset + len(selected)} "
                f"--limit {args.limit} {format_command(target_options(instance))}"
            )
        message = "\n".join(lines)
    return CommandResult(ok=True, message=message, instance=instance, data=data)


def _row(request: Mapping[str, Any]) -> str:
    reason = inline_text(request.get("reason"))
    if len(reason) > 160:
        reason = reason[:160] + "..."
    return record_fields(
        [
            inline_text(request.get("id")),
            f"agent={inline_text(request.get('agent_id'))}",
            f"session={inline_text(request.get('session_id'))}",
            f"tool={inline_text(request.get('tool_name'))}",
            reason,
        ]
    )


def _details(request: Mapping[str, Any]) -> str:
    computer = request.get("computer_id")
    if computer is None and isinstance(execution := request.get("execution"), dict):
        computer = execution.get("computer_id")
    lines = [
        f"Pending approval: {inline_text(request.get('id'))}",
        f"Agent: {inline_text(request.get('agent_id'))}",
        f"Session: {inline_text(request.get('session_id'))}",
        f"Run: {inline_text(request.get('run_id'))}",
        f"Tool: {inline_text(request.get('tool_name'))}",
        f"Computer: {inline_text(computer)}",
        f"Working directory: {inline_text(request.get('cwd'))}",
        f"Reason: {inline_text(request.get('reason'))}",
        "Requested extra access:",
    ]
    if request.get("display_redacted"):
        lines.append("Some values are hidden; the decision applies to the original prepared call.")
    for requirement in request.get("requirements", []):
        lines.append("  " + inline_text(json.dumps(requirement, ensure_ascii=True)))
    suggestion = request.get("session_grant")
    if isinstance(suggestion, dict):
        for key, label in (
            ("rules", "Suggested Session rules"),
            ("exact", "Exact Session rules"),
            ("folders", "Offered read folders"),
        ):
            if suggestion.get(key):
                lines.append(f"{label}: " + json.dumps(suggestion[key], ensure_ascii=True))
    arguments = json.dumps(request.get("arguments", {}), ensure_ascii=True)
    if len(arguments) > 7000:
        arguments = arguments[:7000] + "... [preview; --json prints the complete prepared call]"
    lines.extend(["Prepared arguments:", "  " + arguments])
    return "\n".join(lines)


def _rpc_failure(payload: RpcPayload, as_json: bool) -> CommandResult:
    if not as_json:
        return payload.to_command_result()
    return CommandResult(
        ok=False,
        message=json.dumps(
            {
                "ok": False,
                "error": {
                    "code": payload.failure.code if payload.failure else "rpc_error",
                    "message": payload.message,
                },
            },
            ensure_ascii=True,
        ),
        instance=payload.instance,
        failure=payload.failure,
    )


def _failure(
    instance: ServerInstance, as_json: bool, code: str, message: str, *, refused: bool = False
) -> CommandResult:
    return CommandResult(
        ok=False,
        message=json.dumps(
            {"ok": False, "error": {"code": code, "message": message}}, ensure_ascii=True
        )
        if as_json
        else message,
        instance=instance,
        refused=refused,
    )

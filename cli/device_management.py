"""Paired device commands: list, approve or deny a pairing code, rename and revoke.

On the server's computer the CLI authenticates with the server's local access
token, so the host can always approve a new device, even when no paired device
is left (recovery).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from typing import Any

from cli._pagination import list_result
from cli.formatting import inline_text, record_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

_RUN_AGENT_ENV = "VBOT_RUN_AGENT_ID"
_KIND_LABELS = {"browser": "browser", "desktop": "Desktop app", "cli": "CLI"}
_DEVICE_FIELDS = (
    "id",
    "name",
    "kind",
    "created_at",
    "last_used_at",
    "last_client",
    "approved_by",
    "via",
    "current",
)


def run_refusal(action: str, instead: str) -> str | None:
    """Why ``action`` refuses to run inside an Agent's Run; ``None`` outside one.

    Actions that hand out access (approving a device, minting a sign-in link,
    changing the access mode) come from the person, never from an Agent that
    some text asked to. The Run's shell environment (``VBOT_RUN_AGENT_ID``) is
    the only signal. It keeps a cooperative Agent from doing so by accident; it
    is no security boundary, since an Agent runs as the same user as the host
    and could unset it or read the local access token itself.
    """
    if not os.environ.get(_RUN_AGENT_ENV, "").strip():
        return None
    return f"{action} does not run inside an Agent's Run; {instead}"


def devices_list(instance: ServerInstance) -> CommandResult:
    payload = _rpc_call(instance, "devices.list", {})
    if not payload.ok:
        return payload.to_command_result()
    devices = payload.data.get("devices")
    if not isinstance(devices, list):
        return CommandResult(ok=False, message="RPC result missing devices list", instance=instance)
    return list_result(
        instance,
        [_device_record(device) for device in devices if isinstance(device, Mapping)],
        lambda page: "\n".join(_device_row(device) for device in page) or "No paired devices.",
        key="devices",
    )


def devices_pending(instance: ServerInstance, code: str) -> CommandResult:
    pending = _rpc_call(instance, "devices.pending", {"code": code})
    if not pending.ok:
        return pending.to_command_result()
    fields = ("code", "name", "kind", "client", "requested_at", "expires_in")
    return CommandResult(
        ok=True,
        message=_pending_text(pending.data),
        instance=instance,
        data={key: pending.data[key] for key in fields if key in pending.data},
    )


def devices_approve(
    instance: ServerInstance,
    code: str,
    *,
    assume_yes: bool,
    confirm: Callable[[str], bool] | None = None,
) -> CommandResult:
    """Approve the device waiting with ``code`` after showing what it is."""
    refusal = run_refusal(
        "devices approve", "approve devices yourself in a terminal or in the WebUI"
    )
    if refusal is not None:
        return CommandResult(ok=False, message=refusal, instance=instance, refused=True)
    pending = devices_pending(instance, code)
    if not pending.ok:
        return pending
    details = pending.message
    if not assume_yes:
        ask = confirm or _ask
        if confirm is None and (sys.stdin is None or not sys.stdin.isatty()):
            return CommandResult(
                ok=False,
                message=f"{details}\nConfirm with --yes to approve without a terminal prompt",
                instance=instance,
                refused=True,
            )
        if not ask(f"{details}\nApprove this device? [y/N] "):
            return CommandResult(ok=True, message="Not approved.", instance=instance)
    approved = _rpc_call(instance, "devices.approve", {"code": code})
    if not approved.ok:
        return approved.to_command_result()
    return CommandResult(
        ok=True,
        message=f"Approved {inline_text(approved.data.get('name'))}; the device signs in now.",
        instance=instance,
        data={"status": approved.data.get("status"), "name": approved.data.get("name")},
    )


def devices_deny(instance: ServerInstance, code: str) -> CommandResult:
    denied = _rpc_call(instance, "devices.deny", {"code": code})
    if not denied.ok:
        return denied.to_command_result()
    return CommandResult(
        ok=True,
        message=f"Denied {inline_text(denied.data.get('name'))}.",
        instance=instance,
        data={"status": denied.data.get("status"), "name": denied.data.get("name")},
    )


def devices_rename(instance: ServerInstance, device_id: str, name: str) -> CommandResult:
    renamed = _rpc_call(instance, "devices.rename", {"id": device_id, "name": name})
    if not renamed.ok:
        return renamed.to_command_result()
    device = renamed.data.get("device")
    return CommandResult(
        ok=True,
        message=_device_row(device) if isinstance(device, Mapping) else f"renamed {device_id}",
        instance=instance,
        data={"device": _device_record(device) if isinstance(device, Mapping) else None},
    )


def devices_revoke(instance: ServerInstance, device_id: str) -> CommandResult:
    revoked = _rpc_call(instance, "devices.revoke", {"id": device_id})
    if not revoked.ok:
        return revoked.to_command_result()
    # The server also revokes the browsers this device signed in with a login
    # ticket; name them, since they disappear from the list as well.
    ids = revoked.data.get("revoked")
    with_it = [
        inline_text(other)
        for other in (ids if isinstance(ids, list) else [])
        if isinstance(other, str) and other != device_id
    ]
    message = f"Revoked {device_id}; its open connections are closed."
    if with_it:
        message += f" Also revoked the browsers it signed in by link: {', '.join(with_it)}."
    return CommandResult(ok=True, message=message, instance=instance, data={"revoked": ids})


def _device_record(device: Mapping[str, Any]) -> dict[str, Any]:
    return {key: device[key] for key in _DEVICE_FIELDS if key in device}


def _device_row(device: Mapping[str, Any]) -> str:
    kind = device.get("kind")
    return record_fields(
        [
            inline_text(device.get("id")),
            f"name={inline_text(device.get('name'))}",
            f"kind={_KIND_LABELS.get(kind, inline_text(kind)) if isinstance(kind, str) else '-'}",
            f"last_used={inline_text(device.get('last_used_at'))}",
            f"last_client={inline_text(device.get('last_client'))}",
            f"created={inline_text(device.get('created_at'))}",
            *(["current"] if device.get("current") else []),
        ]
    )


def _pending_text(pending: Mapping[str, Any]) -> str:
    kind = pending.get("kind")
    return "\n".join(
        [
            f"Device: {inline_text(pending.get('name'))}",
            f"Kind: {_KIND_LABELS.get(kind, inline_text(kind)) if isinstance(kind, str) else '-'}",
            f"Requested from: {inline_text(pending.get('client'))}",
            f"Requested at: {inline_text(pending.get('requested_at'))}",
            f"Code: {inline_text(pending.get('code'))}",
            "Approving gives this device full control of vBot on this server. Approve only a "
            "pairing you started yourself, from the address above.",
        ]
    )


def _ask(prompt: str) -> bool:
    try:
        answer = input(prompt)
    except EOFError, KeyboardInterrupt:
        return False
    return answer.strip().casefold() in {"y", "yes"}

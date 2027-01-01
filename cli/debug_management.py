"""Debug-mode management RPC commands for the vBot CLI."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from cli._pagination import encode_cursor, list_result
from cli._recovery import format_command, target_options
from cli.formatting import inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.formatting import value_text as _value_text
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance

_PROBE_PREVIEW_LIMIT = 10


def debug_status(instance: ServerInstance) -> CommandResult:
    """Return debug-mode state from `debug.status` RPC."""

    payload = _rpc_call(instance, "debug.status", {})
    if not payload.ok:
        return payload.to_command_result()
    enabled = "yes" if payload.data.get("enabled") else "no"
    trace_limit = _value_text(payload.data.get("trace_limit"))
    trace_count = _value_text(payload.data.get("trace_count"))
    data_directory = _string_or_default(payload.data.get("data_directory"), "-")
    return CommandResult(
        ok=True,
        message=(
            f"enabled={enabled} trace_limit={trace_limit} trace_count={trace_count} "
            f"data_directory={data_directory}"
        ),
        data=public_fields(payload.data, "enabled", "trace_limit", "trace_count", "data_directory"),
        instance=instance,
    )


def debug_trace_list(instance: ServerInstance) -> CommandResult:
    """Return formatted trace metadata rows from `debug.trace_list` RPC."""

    payload = _rpc_call(instance, "debug.trace_list", {})
    if not payload.ok:
        return payload.to_command_result()
    traces = payload.data.get("traces")
    if not isinstance(traces, list):
        return CommandResult(ok=False, message="RPC result missing traces list", instance=instance)
    return list_result(instance, traces, _format_trace_rows, key="traces")


def debug_trace_show(instance: ServerInstance, trace_id: str) -> CommandResult:
    """Return one full trace as JSON from `debug.trace_get` RPC."""

    payload = _rpc_call(instance, "debug.trace_get", {"trace_id": trace_id})
    if not payload.ok:
        return payload.to_command_result()
    trace = payload.data.get("trace")
    if trace is None:
        return CommandResult(ok=False, message="RPC result missing trace", instance=instance)
    return CommandResult(
        ok=True,
        message=json.dumps(trace, indent=2, ensure_ascii=False, sort_keys=True),
        data=trace,
        instance=instance,
    )


def debug_trace_clear(instance: ServerInstance) -> CommandResult:
    """Delete all stored traces via `debug.trace_clear` RPC."""

    payload = _rpc_call(instance, "debug.trace_clear", {})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True, message="cleared all debug traces", instance=instance, data={"cleared": True}
    )


def debug_speech_recordings(
    instance: ServerInstance,
    *,
    limit: int = 20,
    offset: int = 0,
    cursor: Mapping[str, object] | None = None,
    recording_id: str | None = None,
    all_rows: bool = False,
) -> CommandResult:
    if all_rows and (offset or cursor is not None):
        return CommandResult(
            False,
            "--all starts at the beginning. Omit --offset and --cursor.",
            instance,
            refused=True,
        )
    if not 1 <= limit <= 100 or offset < 0:
        return CommandResult(
            ok=False,
            refused=True,
            instance=instance,
            message="Use --limit between 1 and 100 and --offset of 0 or more.",
        )
    payload = _rpc_call(instance, "debug.speech_list", {})
    if not payload.ok:
        return payload.to_command_result()
    rows = payload.data.get("recordings")
    unreadable = payload.data.get("unreadable_count", 0)
    if (
        type(unreadable) is not int
        or unreadable < 0
        or not isinstance(rows, list)
        or any(
            not isinstance(row, dict) or not isinstance(row.get("recording_id"), str)
            for row in rows
        )
    ):
        return CommandResult(
            ok=False, message="RPC result missing speech recordings", instance=instance
        )
    list_command = ("vbot", "debug", "speech", "list")
    warning = f"Incomplete recording list. Unreadable metadata files: {unreadable}. Retry later."
    if recording_id is not None:
        row = next((row for row in rows if row["recording_id"] == recording_id), None)
        if row is None and unreadable:
            retry = format_command(
                ("vbot", "debug", "speech", "show", recording_id, *target_options(instance))
            )
            return CommandResult(
                False,
                f"{warning}\nNext: {retry}",
                instance,
                data={"recording_id": recording_id, "unreadable_count": unreadable},
            )
        if row is None:
            return CommandResult(
                ok=False,
                instance=instance,
                message=(
                    f"No retained speech recording has id {inline_text(recording_id)}.\n"
                    "Next: " + format_command((*list_command, *target_options(instance)))
                ),
            )
        return CommandResult(
            ok=True,
            instance=instance,
            message=json.dumps(row, indent=2, ensure_ascii=True),
            data=row,
        )
    target = target_options(instance)
    scope = hashlib.blake2s(json.dumps(target).encode(), digest_size=16).hexdigest()
    if cursor is not None:
        anchor = cursor.get("after")
        index = next((i for i, row in enumerate(rows) if row["recording_id"] == anchor), None)
        if cursor.get("scope") != scope or index is None:
            return CommandResult(
                False,
                "The cursor no longer matches this recording list. Start again without --cursor.",
                instance,
            )
        offset = index + 1
    selected = rows if all_rows else rows[offset : offset + limit]
    next_offset = offset + len(selected) if offset + len(selected) < len(rows) else None
    lines = [
        f"Speech recordings: {len(rows)} readable, newest first. "
        f"Showing {len(selected)} from offset {offset}."
    ]
    if unreadable:
        lines.append(warning)
    for row in selected:
        state = "failed" if row.get("error") is not None else "transcribed"
        lines.append(
            f"- {inline_text(row['recording_id'])} {inline_text(row.get('timestamp'))} "
            f"{state} {inline_text(row.get('duration_ms'))} ms, "
            f"{inline_text(row.get('size_bytes'))} bytes"
        )
    next_cursor = None
    if next_offset is not None:
        next_cursor = encode_cursor({"scope": scope, "after": selected[-1]["recording_id"]})
        lines.append(
            "Next: "
            + format_command(
                (
                    *list_command,
                    "--cursor",
                    next_cursor,
                    "--limit",
                    str(limit),
                    *target,
                )
            )
        )
    return CommandResult(
        ok=True,
        instance=instance,
        message="\n".join(lines),
        attention=(warning,) if unreadable else (),
        data={
            "recordings": [
                public_fields(
                    row, "recording_id", "timestamp", "duration_ms", "size_bytes", "error"
                )
                for row in selected
            ],
            "total": len(rows),
            "unreadable_count": unreadable,
            "offset": offset,
            "next_offset": next_offset,
            "next_cursor": next_cursor,
        },
    )


def debug_speech_clear(instance: ServerInstance, confirm: bool) -> CommandResult:
    if not confirm:
        return CommandResult(
            ok=False,
            refused=True,
            instance=instance,
            message="Add --yes to permanently delete all saved speech recordings and transcripts.",
        )
    payload = _rpc_call(instance, "debug.speech_clear", {})
    if not payload.ok:
        return payload.to_command_result()
    return CommandResult(
        ok=True,
        message="Cleared all retained speech recordings and transcripts.",
        data={"cleared": True},
        instance=instance,
    )


def debug_model_probe(
    instance: ServerInstance,
    provider_id: str,
    connection_id: str,
) -> CommandResult:
    """Probe one provider models endpoint via `debug.model_probe` RPC."""

    params = {"provider_id": provider_id, "connection_id": connection_id}
    payload = _rpc_call(instance, "debug.model_probe", params)
    if not payload.ok:
        return payload.to_command_result()
    preview = payload.data.get("model_preview")
    return CommandResult(
        ok=isinstance(preview, dict) and "error" not in preview,
        message=_format_probe_result(instance, provider_id, payload.data),
        attention=() if payload.data.get("trace_id") else (_TRACE_UNSAVED,),
        data=public_fields(payload.data, "trace_id", "status_code", "duration_ms", "model_preview"),
        instance=instance,
    )


_TRACE_UNSAVED = "Could not confirm that the probe trace was saved."


def _format_probe_result(
    instance: ServerInstance, provider_id: str, data: Mapping[str, Any]
) -> str:
    status_code = _value_text(data.get("status_code"))
    duration_ms = _value_text(data.get("duration_ms"))
    trace_id = _string_or_default(data.get("trace_id"), "-")
    lines = [
        f"probe {provider_id}: status_code={status_code} duration_ms={duration_ms} "
        f"trace_id={trace_id}"
    ]

    if trace_id != "-":
        lines.append(
            "full response: "
            + format_command(("vbot", "debug", "trace", trace_id, *target_options(instance)))
        )
    else:
        lines.append(_TRACE_UNSAVED)
    preview = data.get("model_preview")
    if not isinstance(preview, dict):
        lines.append("The server returned no Model catalog preview.")
        return "\n".join(lines)

    error = preview.get("error")
    if isinstance(error, str) and error:
        lines.append(f"error: {inline_text(error)}")
        return "\n".join(lines)

    lines.append(f"model_count: {_value_text(preview.get('model_count'))}")
    models = preview.get("models")
    if isinstance(models, list) and models:
        lines.append(f"first {min(len(models), _PROBE_PREVIEW_LIMIT)} models:")
        for model in models[:_PROBE_PREVIEW_LIMIT]:
            if isinstance(model, dict):
                model_id = _string_or_default(model.get("id"), "?")
                lines.append(f"- {inline_text(model_id)}")
    return "\n".join(lines)


def _format_trace_rows(traces: Sequence[object]) -> str:
    if not traces:
        return "no debug traces stored"

    lines = ["traces:"]
    for trace in traces:
        lines.append(_format_trace_row(trace))
    return "\n".join(lines)


def _format_trace_row(trace: object) -> str:
    if not isinstance(trace, dict):
        return "- invalid trace entry"

    trace_id = _string_or_default(trace.get("trace_id"), "?")
    trace_type = _string_or_default(trace.get("type"), "?")
    timestamp = _string_or_default(trace.get("timestamp"), "-")
    duration_ms = _value_text(trace.get("duration_ms"))
    provider_id = _string_or_default(trace.get("provider_id"), "-")
    model_id = _string_or_default(trace.get("model_id"), "-")
    slow_ms = trace.get("slow_ms")
    slow = f" slow_first_output_ms={_value_text(slow_ms)}" if slow_ms is not None else ""
    return (
        f"- id={trace_id}"
        f" type={trace_type}"
        f" timestamp={timestamp}"
        f" duration_ms={duration_ms}"
        f" provider={provider_id}"
        f" model={model_id}"
        f"{slow}"
    )

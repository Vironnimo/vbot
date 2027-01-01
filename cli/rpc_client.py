"""Shared RPC transport client for CLI management commands."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

from cli._progress import operation_progress
from cli._server_target import RpcFailure
from cli.formatting import inline_text
from cli.server_management import CommandResult, ServerInstance

if TYPE_CHECKING:
    # httpx loads on the first request, so commands that never reach a server
    # (help, parse errors) skip its import.
    import httpx

RPC_PATH = "/api/rpc"
RPC_TIMEOUT_SECONDS = 10.0
ATTACHMENT_UPLOAD_PATH = "/api/upload"

# Methods that legitimately run far longer than the default cap. Model refreshes
# fan out across Provider endpoints, while data snapshots copy and verify
# databases whose size is user-controlled. Archiving, restoring and permanently
# deleting move or delete every Session and file of an Agent, Project or Session,
# and a purge of the whole archive is one request. These calls leave the read
# phase unbounded after the local server accepts them, while the ordinary
# connect, write, and pool limits still fail fast when the server cannot be reached.
_LONG_RUNNING_METHODS: frozenset[str] = frozenset(
    {
        "model.refresh_db",
        "provider.connect",
        "provider.disconnect",
        "provider.connection_status",
        "connection.set_enabled",
        "performance.recording_stop",
        "performance.allocations_start",
        "performance.allocations_stop",
        "performance.heap",
        "data_store.snapshot_create",
        "skill.install",
        "skill.install_cli",
        "agent.delete",
        "permissions.review_cli",
        "project.rm",
        "session.delete",
        # These resolve a repository from an existing Project, Session or Agent
        # default. The client does not know whether the server will use SFTP.
        "skill.inspect",
        "skill.set_disabled",
        "project.show",
        "project.set",
        "project.set_override",
        "project.clear_override",
        "session.create",
        "session.fork",
        "session.create_side_chat",
        "chat.stream",
        "chat.edit",
        "chat.commands",
        "files.list",
        "prompt.preview",
        "archive.restore",
        "archive.purge",
        "external.list",
        "external.show",
        "external.memories",
        "external.import_session",
    }
)
# A Run's SSE stream sends a heartbeat after 10 quiet seconds; six missed
# heartbeats mean the connection is gone, not that a Tool call is slow.
RUN_EVENTS_READ_TIMEOUT_SECONDS = 60.0

_PROGRESS_PHASES = {
    "skill.install": "Preparing and validating the Skill package",
    "skill.install_cli": "Preparing and validating the Skill package",
    "model.refresh_db": "Refreshing Model catalogs from Providers",
    "data_store.snapshot_create": "Creating and verifying a data snapshot",
    "extensions.reload": "Reloading Extensions and checking their load results",
    "provider.usage": "Checking live Provider usage limits",
    "performance.recording_stop": "Writing the performance trace file",
    "archive.purge": "Deleting archived Sessions and files",
}


class RpcPayload:
    """Normalized server RPC success or failure payload.

    ``error_data`` is the server error's structured ``data`` object, when it sent one.
    """

    def __init__(
        self,
        *,
        ok: bool,
        instance: ServerInstance,
        data: Mapping[str, Any] | None = None,
        message: str = "",
        failure: RpcFailure | None = None,
        error_data: Mapping[str, Any] | None = None,
    ) -> None:
        self.ok = ok
        self.instance = instance
        self.data = data or {}
        self.message = message
        self.failure = failure
        self.error_data = error_data or {}

    def to_command_result(self) -> CommandResult:
        return CommandResult(
            ok=False, message=self.message, instance=self.instance, failure=self.failure
        )


def public_fields(record: Mapping[str, Any], *names: str) -> dict[str, Any]:
    """Select the fields this command publishes from one RPC record."""
    return {name: record[name] for name in names if name in record}


def rpc_timeout(
    method: str, params: Mapping[str, Any], *, read_seconds: float = RPC_TIMEOUT_SECONDS
) -> httpx.Timeout | float:
    """Share long RPC reads across CLI and TUI while retaining bounded connection setup."""
    import httpx

    verify_search = method == "data_store.status" and params.get("verify_search") is True
    if method in _LONG_RUNNING_METHODS or verify_search or "ssh_directory" in params:
        return httpx.Timeout(RPC_TIMEOUT_SECONDS, read=None)
    if read_seconds != RPC_TIMEOUT_SECONDS:
        return httpx.Timeout(RPC_TIMEOUT_SECONDS, read=read_seconds)
    return RPC_TIMEOUT_SECONDS


def rpc_call(instance: ServerInstance, method: str, params: dict[str, Any]) -> RpcPayload:
    """Call one server RPC method and return normalized success/error payload."""

    import httpx

    from cli.server_client import http_options

    request_body = {"method": method, "params": params}
    if method in _PROGRESS_PHASES:
        operation_progress(_PROGRESS_PHASES[method])
    elif method == "data_store.status" and params.get("verify_search") is True:
        operation_progress("Verifying Session search index coverage")
    timeout = rpc_timeout(method, params)
    url = f"{instance.url}{RPC_PATH}"
    try:
        response = httpx.post(
            url,
            json=request_body,
            timeout=timeout,
            # No ambient proxies, TLS for the target, and its credential.
            **http_options(instance),
        )
    except httpx.RequestError as exc:
        not_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
        return _transport_failure(
            instance,
            method,
            f"RPC request failed: {exc.__class__.__name__}",
            request_state="not_sent" if not_sent else "unknown",
        )

    def invalid_response(reason: str) -> RpcPayload:
        return _transport_failure(
            instance, method, reason, http_status=response.status_code, code="invalid_response"
        )

    try:
        payload = response.json()
    except ValueError:
        return invalid_response(f"RPC response was not JSON (HTTP {response.status_code})")

    if not isinstance(payload, dict):
        return invalid_response("RPC response must be an object")

    ok_flag = payload.get("ok")
    error = payload.get("error")
    if (
        ok_flag is False
        and isinstance(error, dict)
        and (isinstance(error.get("code"), str) and isinstance(error.get("message"), str))
    ):
        error_data = error.get("data") if isinstance(error.get("data"), dict) else None
        return RpcPayload(
            ok=False,
            instance=instance,
            message=_rpc_error_message(error, fallback="RPC request failed"),
            failure=RpcFailure(
                method, "responded", error["code"], response.status_code, data=error_data
            ),
            error_data=error_data,
        )
    if response.status_code != httpx.codes.OK:
        return invalid_response(f"No valid RPC error result (HTTP {response.status_code})")
    if ok_flag is True:
        result = payload.get("result")
        if not isinstance(result, dict):
            return invalid_response("RPC result must be an object")
        return RpcPayload(ok=True, instance=instance, data=result)
    if ok_flag is False:
        return invalid_response("RPC response missing a valid error")

    return invalid_response("RPC response missing boolean ok flag")


def _transport_failure(
    instance: ServerInstance,
    method: str,
    reason: str,
    *,
    request_state: Literal["not_sent", "unknown"] = "unknown",
    http_status: int | None = None,
    code: str | None = None,
) -> RpcPayload:
    """Preserve delivery uncertainty without exposing request or response bodies."""
    recovery = (
        "This RPC was not sent; earlier steps in the command may already be applied. "
        "Check connectivity to this target; server lifecycle checks must run on the server machine."
        if request_state == "not_sent"
        else "No valid result was received. The operation may have taken effect. Inspect the "
        "same target's current state before retrying a mutation; do not repeat completed steps."
    )
    return RpcPayload(
        ok=False,
        instance=instance,
        failure=RpcFailure(method, request_state, code=code, http_status=http_status),
        message=(
            f"{reason}\nrpc_method: {method}\nserver: {instance.url}\n"
            f"request_state: {request_state}\n{recovery}"
        ),
    )


def upload_attachment(instance: ServerInstance, filename: str, data: bytes) -> RpcPayload:
    """Store one file as a server attachment, the way the WebUI composer uploads it.

    Success data is the server's record: ``attachment_id``, ``filename``,
    ``media_type`` and ``size_bytes``. A failure message names the file and the
    reason, such as a file that is too large or of a type vBot does not accept.
    An upload changes nothing the user sees until a message names it.
    """
    import httpx

    from cli.server_client import http_options

    name = inline_text(filename)
    try:
        response = httpx.post(
            f"{instance.url}{ATTACHMENT_UPLOAD_PATH}",
            files={"file": (filename, data)},
            # The body can be large; the server answers once it stored the file.
            timeout=httpx.Timeout(RPC_TIMEOUT_SECONDS, write=None, read=None),
            **http_options(instance),
        )
    except httpx.RequestError as exc:
        return RpcPayload(
            ok=False,
            instance=instance,
            message=f"could not upload {name} to {instance.url}: {exc.__class__.__name__}",
        )
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code != httpx.codes.OK:
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if not isinstance(detail, str) or not detail:
            detail = f"HTTP {response.status_code}"
        return RpcPayload(
            ok=False,
            instance=instance,
            message=f"the server refused the attachment {name}: {inline_text(detail)}",
        )
    fields = ("attachment_id", "filename", "media_type")
    if not isinstance(payload, dict) or not all(
        isinstance(payload.get(field), str) and payload.get(field) for field in fields
    ):
        return RpcPayload(
            ok=False,
            instance=instance,
            message=f"the server returned no attachment record for {name}",
        )
    return RpcPayload(ok=True, instance=instance, data=payload)


class RunEventStreamError(Exception):
    """A Run's event stream could not be opened or read; the Run itself may continue."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def stream_run_events(
    instance: ServerInstance,
    sse_path: str,
    *,
    run_id: str,
    after_sequence: int = 0,
    deadline: float | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield one Run's timeline events after ``after_sequence`` from its SSE stream.

    ``sse_path`` is the server-relative ``sse_url`` a ``chat.stream`` result names.
    Plain text deltas can carry only sequence, type and payload.
    Transport heartbeats are skipped. The iteration ends when the server closes the
    stream, normally right after the terminal event; a lagging subscriber can be
    closed earlier and reconnects with the last sequence it received.
    """
    path = re.fullmatch(r"/api/runs/([A-Za-z0-9._~-]+)/events", sse_path)
    if path is None or path[1] != run_id or run_id in {".", ".."}:
        raise RunEventStreamError("The server returned an invalid event stream path for this Run")
    return _read_run_events(instance, f"{instance.url}{sse_path}", after_sequence, deadline)


def _read_run_events(
    instance: ServerInstance, url: str, after_sequence: int, deadline: float | None
) -> Iterator[dict[str, Any]]:
    import httpx

    from cli.server_client import http_options

    remaining = RUN_EVENTS_READ_TIMEOUT_SECONDS if deadline is None else deadline - monotonic()
    if remaining <= 0:
        return
    try:
        with httpx.stream(
            "GET",
            url,
            params={"after_sequence": after_sequence, "compact_deltas": True},
            timeout=httpx.Timeout(
                min(RPC_TIMEOUT_SECONDS, remaining),
                read=min(RUN_EVENTS_READ_TIMEOUT_SECONDS, remaining),
            ),
            **http_options(instance),
        ) as response:
            if response.status_code != httpx.codes.OK:
                raise RunEventStreamError(
                    f"Run event stream unavailable (HTTP {response.status_code})",
                    status_code=response.status_code,
                )
            yield from _server_sent_events(response.iter_lines(), deadline=deadline)
    except httpx.RequestError as exc:
        raise RunEventStreamError(f"Run event stream failed: {exc.__class__.__name__}") from exc


def _server_sent_events(
    lines: Iterable[str], *, deadline: float | None = None
) -> Iterator[dict[str, Any]]:
    """Decode SSE frames whose data is one JSON object; skip heartbeats and comments."""
    name = ""
    data: list[str] = []
    for line in lines:
        if deadline is not None and monotonic() >= deadline:
            return
        if not line:
            if data and name != "heartbeat":
                try:
                    event = json.loads("\n".join(data))
                except ValueError as exc:
                    raise RunEventStreamError("Run event stream sent malformed JSON") from exc
                if not isinstance(event, dict):
                    raise RunEventStreamError("Run event stream sent a non-object event")
                yield event
            name, data = "", []
            continue
        if line.startswith(":"):
            continue
        field, _separator, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            name = value
        elif field == "data":
            data.append(value)


def _rpc_error_message(error: object, *, fallback: str) -> str:
    """Format a stable error message from server RPC error payload."""

    if isinstance(error, dict):
        message = error.get("message")
        code = error.get("code")
        if isinstance(code, str) and isinstance(message, str):
            # Keep multi-line server guidance readable without letting payload
            # text forge CLI markers or send control sequences to the terminal.
            detail = "\n  ".join(inline_text(line) for line in message.split("\n"))
            return f"{inline_text(code)}: {detail}"
        if isinstance(message, str):
            return "\n  ".join(inline_text(line) for line in message.split("\n"))
    return fallback

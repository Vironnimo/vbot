"""Lightweight identity and wire limits shared by native clients and the server."""

from __future__ import annotations

import base64
import json
import re
from typing import Any
from urllib.parse import quote, unquote

MAX_CAPABILITY_IDS_BYTES = 256 * 1024
MAX_CAPABILITY_CATALOG_BYTES = 4 * 1024 * 1024
MAX_FRAME_BYTES = 16 * 1024 * 1024
_MAX_BINARY_HEADER_BYTES = 64 * 1024
_HEADER_LENGTH_BYTES = 4
_LOCAL_ID = re.compile(r"[a-z][a-z0-9_]{0,63}")


def qualified_capability_id(owner: str, name: str) -> str:
    return f"extension:{quote(owner, safe='')}:{name}"


def valid_capability_id(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 2400:
        return False
    if _LOCAL_ID.fullmatch(value):
        return value != "name"
    parts = value.split(":")
    if len(parts) != 3 or parts[0] != "extension" or not _LOCAL_ID.fullmatch(parts[2]):
        return False
    owner = unquote(parts[1])
    return (
        bool(owner)
        and owner not in {".", ".."}
        and owner.isprintable()
        and not any(char in owner for char in "/\\:")
        and quote(owner, safe="") == parts[1]
    )


def validate_capability_ids(value: Any) -> None:
    if not isinstance(value, list) or any(not valid_capability_id(item) for item in value):
        raise ValueError("Computer capabilities contain an invalid identifier")
    if len(set(value)) != len(value):
        raise ValueError("Computer capabilities contain a duplicate identifier")
    if len(json.dumps(value).encode()) > MAX_CAPABILITY_IDS_BYTES:
        raise ValueError("Computer capability identifiers exceed the 256 KiB transport budget")


def encode_native_frame(message: dict[str, Any], *, binary_results: bool = False) -> str | bytes:
    """Encode a native message, with at most one top-level binary result field."""
    if message.get("type") == "result" and message.get("ok") is True:
        result = message["result"]
        for field, payload in result.items():
            if not isinstance(payload, bytes):
                continue
            if binary_results and payload:
                if not isinstance(field, str) or not field:
                    raise ValueError("A binary result needs a field name")
                fields = dict(result)
                del fields[field]
                header = json.dumps(
                    {**message, "result": fields, "binary_field": field}, separators=(",", ":")
                ).encode("ascii")
                if (
                    len(header) > _MAX_BINARY_HEADER_BYTES
                    or _HEADER_LENGTH_BYTES + len(header) + len(payload) > MAX_FRAME_BYTES
                ):
                    raise ValueError("Computer response exceeds transport limit")
                return b"".join(
                    (len(header).to_bytes(_HEADER_LENGTH_BYTES, "big"), header, payload)
                )
            if ((len(payload) + 2) // 3) * 4 > MAX_FRAME_BYTES:
                raise ValueError("Computer response exceeds transport limit")
            message = {
                **message,
                "result": {**result, field: base64.b64encode(payload).decode("ascii")},
            }
            break
    # json.dumps defaults to ASCII, so the length is also the UTF-8 byte count.
    encoded = json.dumps(message, separators=(",", ":"))
    if len(encoded) > MAX_FRAME_BYTES:
        raise ValueError("Computer response exceeds transport limit")
    return encoded


def decode_binary_result(frame: bytes) -> dict[str, Any]:
    """Decode a length-prefixed result header and attach its opaque binary field."""
    if len(frame) > MAX_FRAME_BYTES:
        raise ValueError("Computer frame too large")
    header_size = int.from_bytes(frame[:_HEADER_LENGTH_BYTES], "big")
    payload_start = _HEADER_LENGTH_BYTES + header_size
    if not 0 < header_size <= _MAX_BINARY_HEADER_BYTES or payload_start >= len(frame):
        raise ValueError("Invalid binary result length")
    try:
        message = json.loads(frame[_HEADER_LENGTH_BYTES:payload_start].decode("utf-8"))
    except RecursionError as error:
        raise ValueError("Invalid binary result header") from error
    if (
        not isinstance(message, dict)
        or message.get("type") != "result"
        or message.get("ok") is not True
    ):
        raise ValueError("Expected a successful result in a binary frame")
    request_id, result, field = (
        message.get("id"),
        message.get("result"),
        message.pop("binary_field", None),
    )
    if (
        not isinstance(request_id, str)
        or not 1 <= len(request_id) <= 128
        or not isinstance(result, dict)
        or not isinstance(field, str)
        or not field
        or field in result
    ):
        raise ValueError("Invalid binary result header")
    result[field] = frame[payload_start:]
    return message

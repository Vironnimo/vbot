"""Wire format and size limit for Tool results consumed by Python.

The bridge checks the final envelope after hooks and masking. A Tool building
a large result can stop earlier, before recording a successful read or
collecting more data than the program can receive.
"""

from __future__ import annotations

import json

from core.tools._tool_results import tool_failure
from core.tools.contracts import JsonObject

MAX_RESPONSE_BYTES = 32 * 1024 * 1024


def encode_message(message: JsonObject) -> bytes:
    text = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return text.encode("utf-8") + b"\n"


def fits_response(result: JsonObject) -> bool:
    """Include the envelope, JSON escaping, UTF-8 and the framing newline."""
    return len(encode_message(result)) <= MAX_RESPONSE_BYTES


def result_too_large() -> JsonObject:
    return tool_failure(
        "code_result_too_large",
        "The Tool ran, but its result exceeds the Python bridge's 32 MiB limit. "
        "Request a smaller page or range. Check the current state before "
        "repeating a call that changes anything.",
    )

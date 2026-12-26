"""Encode a Responses frame and negotiate permessage-deflate for off-loop compression."""

from __future__ import annotations

import json
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, override

from websockets.exceptions import ProtocolError
from websockets.extensions.base import Extension
from websockets.extensions.permessage_deflate import (
    ClientPerMessageDeflateFactory,
    PerMessageDeflate,
)
from websockets.frames import CONT, CTRL_OPCODES, Frame
from websockets.typing import ExtensionParameter

from core.providers._codex_turn_state import TURN_STATE_HEADER
from core.providers._responses_continuation import (
    _PER_RESPONSE_FIELDS,
    ResponsesRequestDigest,
    _continued_request,
    _ResponsesContinuation,
)
from core.providers.http import ImageUploadCheck

DEFLATE_LEVEL = 2
"""permessage-deflate level. Base64 screenshots, the bulk of a large Session,
compress as well as at zlib's default level 6 in about 60 % of the time
(53 MB: 0.58 s against 0.99 s, both to 75 %); text compresses to 22 % instead
of 16 %."""

_EMPTY_UNCOMPRESSED_BLOCK = b"\x00\x00\xff\xff"


class _DeflatedText(bytes):
    """A text message's UTF-8 payload, already deflated for the negotiated window."""


class _PrecompressedDeflate(PerMessageDeflate):
    """permessage-deflate whose outgoing messages arrive compressed.

    The request-body worker uses the negotiated encoder while the socket is
    checked out exclusively. The Event Loop only sets RSV1 on precompressed
    messages. The inbound decoder keeps its own state.
    """

    def compress_message(self, data: bytes) -> _DeflatedText:
        compressor = (
            zlib.compressobj(DEFLATE_LEVEL, zlib.DEFLATED, -self.local_max_window_bits)
            if self.local_no_context_takeover
            else self.encoder
        )
        compressed = compressor.compress(data) + compressor.flush(zlib.Z_SYNC_FLUSH)
        return _DeflatedText(compressed.removesuffix(_EMPTY_UNCOMPRESSED_BLOCK))

    @override
    def encode(self, frame: Frame) -> Frame:
        if frame.opcode in CTRL_OPCODES:
            return frame
        if frame.opcode is CONT or not frame.fin:
            raise ProtocolError("Responses WebSocket messages are never fragmented")
        if not isinstance(frame.data, _DeflatedText):
            return frame
        return Frame(frame.opcode, frame.data, frame.fin, True, frame.rsv2, frame.rsv3)


class _PrecompressingDeflateFactory(ClientPerMessageDeflateFactory):
    """Offers permessage-deflate like websockets' default.

    The negotiated extension is a :class:`_PrecompressedDeflate`.
    """

    @override
    def process_response_params(
        self,
        params: Sequence[ExtensionParameter],
        accepted_extensions: Sequence[Extension],
    ) -> PerMessageDeflate:
        negotiated = super().process_response_params(params, accepted_extensions)
        return _PrecompressedDeflate(
            negotiated.remote_no_context_takeover,
            negotiated.local_no_context_takeover,
            negotiated.remote_max_window_bits,
            negotiated.local_max_window_bits,
            compress_settings={"level": DEFLATE_LEVEL},
        )


def _negotiated_deflate(websocket: Any) -> _PrecompressedDeflate | None:
    extensions = getattr(getattr(websocket, "protocol", None), "extensions", None) or ()
    for extension in extensions:
        if isinstance(extension, _PrecompressedDeflate):
            return extension
    return None


@dataclass(frozen=True, slots=True)
class _ResponsesMessage:
    """One rendered ``response.create``: the request, its UTF-8 text and the bytes to send.

    ``data`` is ``None`` when the text reaches the size the backend refused.
    """

    request: dict[str, Any]
    text: bytes
    data: bytes | None


def _render_websocket_message(
    payload: dict[str, Any],
    digest: ResponsesRequestDigest,
    continuation: _ResponsesContinuation | None,
    deflate: _PrecompressedDeflate | None,
    size_limit: int | None,
    turn_token: str | None,
    opencode_go: bool,
    upload_check: ImageUploadCheck | None = None,
) -> _ResponsesMessage:
    """Chain ``payload`` to ``continuation``, encode it and deflate it if negotiated.

    The request is ``payload`` itself unless it extends ``continuation``'s
    request and output unchanged; then it carries only the new input items
    after ``previous_response_id``. A text of ``size_limit`` bytes or more is
    not deflated: it will not be sent. The encoding and the compression grow
    with the Session, so this runs on the request-body worker.
    """

    request = _continued_request(payload, digest, continuation)
    if opencode_go and request is not payload:
        # Go inherits every unchanged setting, including tools, on this socket.
        # client_metadata is per turn. The budget can change on each request.
        request = {
            key: value
            for key, value in request.items()
            if key in _PER_RESPONSE_FIELDS or key == "client_metadata"
        }
    if turn_token is not None:
        # Routing belongs to this frame, outside the canonical request digest.
        metadata = request.get("client_metadata")
        request = {
            **request,
            "client_metadata": {
                **(metadata if isinstance(metadata, Mapping) else {}),
                TURN_STATE_HEADER: turn_token,
            },
        }
    text = json.dumps(
        {"type": "response.create", **request}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    if upload_check is not None and "previous_response_id" not in request:
        upload_check.check(len(text), request)
    if size_limit is not None and len(text) >= size_limit:
        return _ResponsesMessage(request, text, None)
    data = text if deflate is None else deflate.compress_message(text)
    return _ResponsesMessage(request, text, data)

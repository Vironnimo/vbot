"""Bounded HTTP ingress and request-lifetime helpers shared by routes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable
from io import SEEK_END, BytesIO
from json import loads
from math import isfinite
from typing import Any, override

from core.utils.workers import BoundedWorkerPool, finish_despite_cancel, settle_before_cancelling
from server._http_dependencies import (
    HTTPException,
    MultiPartException,
    MultipartParseError,
    MultiPartParser,
    Request,
    StarletteUploadFile,
    UploadFile,
)

UPLOAD_READ_CHUNK_SIZE_BYTES = 1_048_576

MULTIPART_BODY_OVERHEAD_ALLOWANCE_BYTES = 65_536

MULTIPART_MAX_FORM_FIELDS = 16

JSON_MEDIA_TYPE = "application/json"

JSON_REQUEST_BODY_MAX_BYTES = 1_048_576


class _UploadTooLargeMultipartError(MultiPartException):  # type: ignore[misc]
    """Abort multipart parsing before an oversized file part is spooled."""


class _TransferUploadFile(UploadFile):
    """Keep a rolled multipart spool's disk I/O on the receiving transfer."""

    def __init__(self, original: StarletteUploadFile) -> None:
        super().__init__(
            original.file, size=original.size, filename=original.filename, headers=original.headers
        )
        self._worker = BoundedWorkerPool(name="upload-spool", max_workers=1, daemon=True)

    @override
    async def write(self, data: bytes) -> None:
        if self._will_roll(len(data)):
            await self._worker.run(self.file.write, data)
            if self.size is not None:
                self.size += len(data)
        else:
            await super().write(data)

    @override
    async def read(self, size: int = -1) -> bytes:
        if self._in_memory:
            return await super().read(size)
        return await self._worker.run(self.file.read, size)

    @override
    async def seek(self, offset: int) -> None:
        if self._in_memory:
            await super().seek(offset)
        else:
            await self._worker.run(self.file.seek, offset)

    async def read_into(self, buffer: BytesIO, size: int) -> int:
        """Keep each disk read and the growing upload buffer on the transfer worker."""

        def copy_chunk() -> int:
            return buffer.write(self.file.read(size))

        if self._in_memory:
            return copy_chunk()
        return await self._worker.run(copy_chunk)

    async def finish_reads(self, buffer: BytesIO) -> bytes:
        if self._in_memory:
            return buffer.getvalue()
        return await self._worker.run(buffer.getvalue)

    @override
    async def close(self) -> None:
        if self.file.closed:
            return
        try:
            if self._in_memory:
                await super().close()
            else:
                await settle_before_cancelling(self._worker.run(self.file.close))
        finally:
            self._worker.shutdown(wait=False)


class _SizeLimitedMultiPartParser(MultiPartParser):  # type: ignore[misc]
    """Starlette multipart parser with an exact per-file byte limit."""

    def __init__(
        self,
        *args: Any,
        max_file_size_bytes: int,
        upload_kind: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._max_file_size_bytes = max_file_size_bytes
        self._upload_kind = upload_kind
        self._current_file_size_bytes = 0
        self._upload: _TransferUploadFile | None = None
        self.complete = False

    @override
    def on_part_begin(self) -> None:
        super().on_part_begin()
        self._current_file_size_bytes = 0

    @override
    def on_headers_finished(self) -> None:
        super().on_headers_finished()
        if self._current_part.file is not None:
            self._upload = _TransferUploadFile(self._current_part.file)
            self._current_part.file = self._upload
            # This endpoint accepts one file. Its owner closes it asynchronously even
            # on parse errors, where Starlette would close the raw spool on the loop.
            self._files_to_close_on_error.clear()

    @override
    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        part_size_bytes = end - start
        if self._current_part.file is not None:
            next_size_bytes = self._current_file_size_bytes + part_size_bytes
            if next_size_bytes > self._max_file_size_bytes:
                raise _UploadTooLargeMultipartError(
                    f"{self._upload_kind} size exceeds limit {self._max_file_size_bytes}"
                )
            self._current_file_size_bytes = next_size_bytes
        super().on_part_data(data, start, end)

    @override
    def on_end(self) -> None:
        super().on_end()
        self.complete = True

    async def close_unclaimed_files(self, claimed: UploadFile | None) -> None:
        """Close spools even when cancellation or an incomplete part bypasses FormData."""
        if self._upload is not None and self._upload is not claimed:
            await self._upload.close()


def _require_json_media_type(request: Request) -> None:
    content_type = request.headers.get("content-type")
    media_type = content_type.partition(";")[0].strip().casefold() if content_type else ""
    if media_type != JSON_MEDIA_TYPE:
        raise HTTPException(
            status_code=415,
            detail="Content-Type must be application/json",
        )


async def _read_json_body_with_limit(request: Request) -> bytes:
    """Read a JSON request body incrementally without allowing unbounded buffering."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="Content-Length must be an integer"
            ) from exc
        if declared_size < 0:
            raise HTTPException(status_code=400, detail="Content-Length must not be negative")
        if declared_size > JSON_REQUEST_BODY_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Request body exceeds size limit")

    chunks: list[bytes] = []
    size_bytes = 0
    async for chunk in request.stream():
        size_bytes += len(chunk)
        if size_bytes > JSON_REQUEST_BODY_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Request body exceeds size limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


async def _read_json_payload_with_limit(request: Request) -> object:
    body = await _read_json_body_with_limit(request)
    try:
        return loads(body, parse_float=_finite_json_float, parse_constant=_finite_json_float)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Request body must be valid JSON") from exc


async def until_disconnect[Result](request: Request, operation: Awaitable[Result]) -> Result:
    """Observe an operation after the body, cancelling its waiter when the client leaves."""

    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    task = asyncio.ensure_future(operation)
    disconnect = asyncio.create_task(disconnected(), name="http-disconnect")
    try:
        done, _ = await asyncio.wait({task, disconnect}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return task.result()
        disconnect.result()
        # The response cannot reach the departed client. End the waiter without
        # an unhandled cancellation or an internal-error log.
        raise HTTPException(status_code=499, detail="Client disconnected")
    finally:
        if not task.done():
            task.cancel()
        disconnect.cancel()
        await finish_despite_cancel(asyncio.gather(task, disconnect, return_exceptions=True))


async def _read_upload_file_with_limit(
    file: _TransferUploadFile,
    *,
    max_size_bytes: int,
    upload_kind: str,
) -> bytes:
    # BytesIO can reuse the first bytes object unchanged for a single-chunk file.
    buffer = BytesIO(await file.read(min(UPLOAD_READ_CHUNK_SIZE_BYTES, max_size_bytes + 1)))
    size_bytes = buffer.seek(0, SEEK_END)
    if not size_bytes:
        return b""
    while size_bytes <= max_size_bytes:
        read_size = min(UPLOAD_READ_CHUNK_SIZE_BYTES, max_size_bytes - size_bytes + 1)
        copied = await file.read_into(buffer, read_size)
        if not copied:
            return await file.finish_reads(buffer)
        size_bytes += copied
    raise HTTPException(
        status_code=413,
        detail=f"{upload_kind} size {size_bytes} exceeds limit {max_size_bytes}",
    )


async def _parse_upload_file_with_limit(
    request: Request,
    *,
    max_size_bytes: int,
    upload_kind: str,
) -> _TransferUploadFile:
    content_type = request.headers.get("content-type", "")
    media_type = content_type.partition(";")[0].strip().casefold()
    if media_type != "multipart/form-data":
        raise HTTPException(status_code=422, detail="multipart file field 'file' is required")

    max_body_size_bytes = max_size_bytes + MULTIPART_BODY_OVERHEAD_ALLOWANCE_BYTES
    content_length = _request_content_length(request)
    if content_length is not None and content_length > max_body_size_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"{upload_kind} request body exceeds limit {max_body_size_bytes}",
        )

    parser = _SizeLimitedMultiPartParser(
        request.headers,
        _stream_request_body_with_limit(
            request,
            max_body_size_bytes=max_body_size_bytes,
            upload_kind=upload_kind,
        ),
        max_files=1,
        max_fields=MULTIPART_MAX_FORM_FIELDS,
        max_part_size=MULTIPART_BODY_OVERHEAD_ALLOWANCE_BYTES,
        max_file_size_bytes=max_size_bytes,
        upload_kind=upload_kind,
    )
    claimed: _TransferUploadFile | None = None
    try:
        try:
            form = await parser.parse()
        except _UploadTooLargeMultipartError as exc:
            raise HTTPException(status_code=413, detail=exc.message) from exc
        except MultiPartException as exc:
            raise HTTPException(status_code=400, detail=exc.message) from exc
        except MultipartParseError as exc:
            raise HTTPException(status_code=400, detail="Malformed multipart body") from exc

        file = form.get("file")
        if not isinstance(file, _TransferUploadFile):
            raise HTTPException(status_code=422, detail="multipart file field 'file' is required")
        # The parser can return already completed parts after an incomplete body.
        if not parser.complete:
            raise HTTPException(status_code=400, detail="Malformed multipart body")
        claimed = file
        return claimed
    finally:
        await parser.close_unclaimed_files(claimed)


def _request_content_length(request: Request) -> int | None:
    value = request.headers.get("content-length")
    if value is None:
        return None
    try:
        content_length = int(value)
    except ValueError:
        return None
    return content_length if content_length >= 0 else None


async def _stream_request_body_with_limit(
    request: Request,
    *,
    max_body_size_bytes: int,
    upload_kind: str,
) -> AsyncGenerator[bytes]:
    received_size_bytes = 0
    async for chunk in request.stream():
        received_size_bytes += len(chunk)
        if received_size_bytes > max_body_size_bytes:
            raise _UploadTooLargeMultipartError(
                f"{upload_kind} request body exceeds limit {max_body_size_bytes}"
            )
        yield chunk
